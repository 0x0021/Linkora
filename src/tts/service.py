"""语音回复编排：清洗 → 切段 → 本地 TTS → 转 ogg → 走既有 dws 链路发包。

发送复用当前 Linkora 的 dws 适配器（``chat message send --msg-type audio``），
不额外申请钉钉机器人应用凭证；对方收到的是一条音频文件消息，不是语音气泡。

一个会话一条语音回复可能切成多段，整个「合成-发送」序列按会话加锁，
保证同一会话内多段顺序不乱、不同会话可并发；任一段失败即抛出
``VoiceReplyError``（携带失败步骤），由调用方降级为文字回复。

临时音频统一放在系统临时目录（``tempfile.TemporaryDirectory``），用完即删，
不在仓库目录堆积。
"""
from __future__ import annotations

import logging
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from src.im_adapter.errors import IMAdapterError
from src.tts.audio import (
    AudioConversionError,
    AudioToolMissingError,
    probe_duration_ms,
    wav_to_ogg_opus,
)
from src.tts.sherpa_engine import (
    TtsSynthesisError,
    TtsUnavailableError,
    check_environment,
    engine_kind,
    engine_reads_english,
    synthesize_to_wav,
)
from src.tts.text import clean_text_for_tts, split_text_for_tts

logger = logging.getLogger(__name__)

VOICE_MODES = ("off", "voice_on_voice", "always", "both")
DEFAULT_MODE = "voice_on_voice"
DEFAULT_MAX_CHARS = 250


class VoiceReplyError(RuntimeError):
    """语音回复链路失败；``step`` 标识失败环节（precheck/tts/convert/send/target）。"""

    def __init__(self, step: str, message: str):
        super().__init__(f"[{step}] {message}")
        self.step = step


@dataclass
class VoiceReplyOutcome:
    """语音回复结果统计（供日志 / 测试断言）。"""

    segments: int = 0
    clean_chars: int = 0
    tts_ms: int = 0
    ogg_bytes: int = 0
    duration_ms: int = 0
    task_ids: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 会话级串行锁
_CONV_LOCKS_GUARD = threading.Lock()
_CONV_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def _conversation_lock(platform_id: str, chat_id: str) -> threading.Lock:
    key = (platform_id or "", chat_id or "")
    with _CONV_LOCKS_GUARD:
        lock = _CONV_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CONV_LOCKS[key] = lock
        return lock


def _cfg_get(cfg: Any, name: str, default: Any) -> Any:
    if cfg is None:
        return default
    val = getattr(cfg, name, default)
    return default if val is None else val


def _mode(cfg: Any) -> str:
    mode = str(_cfg_get(cfg, "voice_reply_mode", DEFAULT_MODE) or DEFAULT_MODE).strip().lower()
    return mode if mode in VOICE_MODES else DEFAULT_MODE


def should_use_voice(message: Any, cfg: Any, adapter_type: str) -> bool:
    """是否对这条消息走语音回复（仅触发策略判断，不含可用性检查）。

    - ``voice_tts_enabled=false`` / ``voice_reply_mode=off``：否
    - 仅钉钉平台（``adapter_type == "dingtalk"``），其它平台直接文字
    - ``voice_on_voice``：仅入站消息类型为 voice 时是
    - ``always`` / ``both``：是
    """
    if not _cfg_get(cfg, "voice_tts_enabled", True):
        return False
    if (adapter_type or "").lower() != "dingtalk":
        return False
    mode = _mode(cfg)
    if mode == "off":
        return False
    if mode in ("always", "both"):
        return True
    return str(getattr(message, "msg_type", "") or "").lower() in ("voice", "audio")


def _extract_task_id(resp: Any) -> str:
    """从 dws 发送返回里取 openTaskId（兼容扁平与 data/result 多层包裹）。"""
    if not isinstance(resp, dict):
        return ""
    candidates = [resp]
    for key in ("data", "result"):
        nested = resp.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)
            inner = nested.get("result")
            if isinstance(inner, dict):
                candidates.append(inner)
    for item in candidates:
        if item.get("openTaskId"):
            return str(item["openTaskId"])
    return ""


def send_voice_reply(
    text: str,
    *,
    message: Any,
    dws: Any,
    cfg: Any = None,
    platform_id: str = "dingtalk",
    reply_uuid: str = "",
) -> dict:
    """把回复文本合成为语音并按消息来源会话发出（dws 音频文件消息）。

    Returns:
        ``{"result": {"openTaskId": <最后一层的 taskId>}, "voice": {...统计...}}``，
        可直接交给上层 ``_record_reply_success`` 记账。

    Raises:
        VoiceReplyError: 任一步骤失败（precheck / clean / tts / convert / send /
            target）。调用方应降级为发送文字回复。
    """
    model_dir = str(_cfg_get(cfg, "voice_tts_model_dir", "") or "")
    vocoder_path = str(_cfg_get(cfg, "voice_tts_vocoder_path", "") or "")
    speaker_id = int(_cfg_get(cfg, "voice_tts_speaker_id", 0))
    speed = float(_cfg_get(cfg, "voice_tts_speed", 1.0) or 1.0)
    max_chars = int(_cfg_get(cfg, "voice_tts_max_chars", DEFAULT_MAX_CHARS) or DEFAULT_MAX_CHARS)
    timeout = float(_cfg_get(cfg, "voice_tts_timeout_seconds", 60) or 60)

    # 1) 清洗与切段：清洗后为空 → 不走语音（调用方发文字）
    # 双语模型（MeloTTS）保留英文原样自然拼读；纯中文词表（Matcha）才按字母中文化读
    spell_english = not engine_reads_english(model_dir or None, vocoder_path)
    cleaned = clean_text_for_tts(text or "", spell_english=spell_english)
    if not cleaned:
        raise VoiceReplyError("clean", "清洗后无可朗读内容")
    segments = split_text_for_tts(cleaned, max_chars)
    if not segments:
        raise VoiceReplyError("clean", "切段后无可朗读内容")

    # 2) 预检：TTS 运行环境 + 目标会话（缺任何一项都不做无用合成）
    env = check_environment(model_dir or None, vocoder_path)
    if not env["ready"]:
        raise VoiceReplyError("precheck", f"TTS 环境未就绪（缺少: {', '.join(env['missing'])}）")
    if dws is None or not callable(getattr(dws, "chat_message_send", None)):
        raise VoiceReplyError("precheck", "缺少 dws 发送通道（语音需经既有钉钉适配器发出）")
    chat_id = getattr(message, "chat_id", "") or ""
    if not chat_id:
        raise VoiceReplyError("target", "消息缺少会话 openConversationId，无法发送语音")

    outcome = VoiceReplyOutcome(clean_chars=len(cleaned))
    msg_id = getattr(message, "msg_id", "") or ""
    log_ctx = f"msg={msg_id[:20]} chat={chat_id[:20]}"

    with _conversation_lock(platform_id, chat_id):
        logger.info(
            "[TTS] 开始语音回复: %s 引擎=%s 原文=%d字 清洗后=%d字 段数=%d 模式=%s",
            log_ctx, engine_kind(model_dir or None, vocoder_path),
            len(text or ""), len(cleaned), len(segments), _mode(cfg),
        )
        stamp = datetime.now().strftime("%H%M%S")
        with tempfile.TemporaryDirectory(prefix="linkora-tts-") as tmpdir:
            for idx, seg in enumerate(segments, 1):
                wav_path = Path(tmpdir) / f"seg{idx}.wav"
                ogg_path = Path(tmpdir) / f"seg{idx}.ogg"
                try:
                    t0 = time.perf_counter()
                    audio = synthesize_to_wav(
                        seg, wav_path,
                        model_dir=model_dir or None,
                        vocoder_path=vocoder_path,
                        speaker_id=speaker_id,
                        speed=speed,
                        timeout=timeout,
                    )
                    tts_ms = int((time.perf_counter() - t0) * 1000)
                    outcome.tts_ms += tts_ms
                    logger.info(
                        "[TTS] 合成完成: %s 第%d/%d段 %d字 TTS=%dms 音频=%dms",
                        log_ctx, idx, len(segments), len(seg), tts_ms, audio.duration_ms,
                    )
                except (TtsUnavailableError, TtsSynthesisError, ValueError) as e:
                    raise VoiceReplyError("tts", f"第{idx}段合成失败: {e}") from e

                try:
                    wav_to_ogg_opus(wav_path, ogg_path, timeout=timeout)
                    duration_ms = probe_duration_ms(ogg_path)
                    # 对方收到的是音频文件附件：文件名带时间/时长/段号，比 seg1.ogg 直观
                    seg_suffix = "" if len(segments) == 1 else f"_第{idx}段"
                    display_name = (
                        f"语音回复_{stamp}_{max(1, duration_ms // 1000)}秒{seg_suffix}.ogg"
                    )
                    send_path = Path(tmpdir) / display_name
                    ogg_path.rename(send_path)
                    ogg_bytes = send_path.stat().st_size
                    outcome.ogg_bytes += ogg_bytes
                    outcome.duration_ms += duration_ms
                except (AudioToolMissingError, AudioConversionError, OSError) as e:
                    raise VoiceReplyError("convert", f"第{idx}段转码/测时长失败: {e}") from e

                idem_key = f"{reply_uuid}-v{idx}" if reply_uuid else None
                try:
                    resp = dws.chat_message_send(
                        conversation_id=chat_id,
                        msg_type="audio",
                        file_path=str(send_path),
                        uuid=idem_key,
                    )
                except (IMAdapterError, OSError, ValueError) as e:
                    raise VoiceReplyError("send", f"第{idx}段发送失败: {e}") from e
                qk = _extract_task_id(resp)
                if qk:
                    outcome.task_ids.append(qk)
                outcome.segments += 1
                logger.info(
                    "[TTS] 语音发送成功: %s 第%d/%d段 目标=%s ogg=%dB 时长=%dms taskId=%s",
                    log_ctx, idx, len(segments), chat_id[:20], ogg_bytes, duration_ms,
                    qk[:16] or "-",
                )

    logger.info(
        "[TTS] 语音回复完成: %s 段数=%d 总时长=%dms 总TTS=%dms",
        log_ctx, outcome.segments, outcome.duration_ms, outcome.tts_ms,
    )
    last_key = outcome.task_ids[-1] if outcome.task_ids and outcome.task_ids[-1] else f"voice-{uuid.uuid4()}"
    return {
        "result": {"openTaskId": last_key},
        "voice": {
            "segments": outcome.segments,
            "clean_chars": outcome.clean_chars,
            "tts_ms": outcome.tts_ms,
            "duration_ms": outcome.duration_ms,
            "ogg_bytes": outcome.ogg_bytes,
            "task_ids": outcome.task_ids,
        },
    }
