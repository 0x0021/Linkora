"""Web 端语音转写（TinyASR）接入测试。

覆盖：
- check_environment 体检（缺依赖 / 齐备）；
- collect_asr_status：开关、各平台开关、就绪态；
- /api/models/status 返回 asr 段；
- POST /api/asr/test：上传音频试转写（成功 / 依赖缺失 / 非法扩展名 / 过大 / 空文件）；
- 配置保存：voice_asr_* 同步写入所有平台 poller + 参数校验。
"""
from __future__ import annotations

import asyncio
import io
import json
import types
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.datastructures import Headers, UploadFile

from src.asr import tinyasr
from src.config import PollerConfig
from web.schemas import ConfigUpdate


def _mk_ready_model_dir(tmp_path: Path) -> Path:
    """构造一个依赖齐备的 TinyASR 模型目录（文件内容仅占位）。"""
    d = tmp_path / "tinyasr"
    d.mkdir()
    (d / "zh.tzf").write_bytes(b"asr-model")
    (d / "silero_vad.onnx").write_bytes(b"vad")
    (d / "tinypar.tpar").write_bytes(b"para")
    (d / "tinyasr-cli").write_bytes(b"bin")
    return d


def _fake_poller(enabled=True, model_dir="", cli_path="", lang="zh", timeout=60):
    return types.SimpleNamespace(
        voice_asr_enabled=enabled,
        voice_asr_lang=lang,
        voice_asr_timeout_seconds=timeout,
        voice_asr_model_dir=model_dir,
        voice_asr_cli_path=cli_path,
    )


def _fake_cfg(root_poller, platforms):
    return types.SimpleNamespace(poller=root_poller, platforms=platforms)


def _upload(data: bytes = b"fake-audio", filename: str = "voice.wav") -> UploadFile:
    return UploadFile(
        file=io.BytesIO(data),
        filename=filename,
        headers=Headers({"content-type": "audio/wav"}),
    )


def _fake_request(content_length: int | None = None):
    headers = {}
    if content_length is not None:
        headers["content-length"] = str(content_length)
    return types.SimpleNamespace(headers=headers)


# ---------------- check_environment ----------------

def test_check_environment_missing(tmp_path):
    with patch("src.asr.tinyasr.shutil.which", return_value=None):
        env = tinyasr.check_environment(tmp_path / "absent")
    assert env["ready"] is False
    assert set(env["missing"]) == {"ffmpeg", "cli", "model", "vad"}
    assert tinyasr.is_tinyasr_ready(tmp_path / "absent") is False


def test_check_environment_ready(tmp_path):
    d = _mk_ready_model_dir(tmp_path)
    with patch(
        "src.asr.tinyasr.shutil.which",
        side_effect=lambda x: "/usr/bin/ffmpeg" if x == "ffmpeg" else None,
    ):
        env = tinyasr.check_environment(d)
        assert tinyasr.is_tinyasr_ready(d) is True
    assert env["ready"] is True
    assert env["missing"] == []
    assert env["size_bytes"] > 0
    assert env["checks"] == {"ffmpeg": True, "cli": True, "model": True, "vad": True}


# ---------------- collect_asr_status ----------------

def test_collect_asr_status_ready_with_platform_flags(tmp_path):
    from web.routers.models import collect_asr_status

    d = _mk_ready_model_dir(tmp_path)
    root = _fake_poller(enabled=True, model_dir=str(d))
    cfg = _fake_cfg(root, [
        types.SimpleNamespace(id="dingtalk", poller=root),
        types.SimpleNamespace(id="feishu", poller=_fake_poller(enabled=True)),
        types.SimpleNamespace(id="wecom", poller=_fake_poller(enabled=False)),
        types.SimpleNamespace(id="no_poller", poller=None),
    ])
    with patch(
        "src.asr.tinyasr.shutil.which",
        side_effect=lambda x: "/usr/bin/ffmpeg" if x == "ffmpeg" else None,
    ):
        st = collect_asr_status(cfg)
    assert st["available"] is True
    assert st["state"] == "ready"
    assert st["ready"] is True
    assert st["enabled"] is True
    assert st["platforms"] == {"dingtalk": True, "feishu": True, "wecom": False}
    assert st["lang"] == "zh"
    assert st["max_upload_bytes"] == 10 * 1024 * 1024
    assert st["install_hint"] == "bash scripts/setup_tinyasr.sh"
    assert st["size_bytes"] > 0


def test_collect_asr_status_disabled(tmp_path):
    from web.routers.models import collect_asr_status

    root = _fake_poller(enabled=False)
    cfg = _fake_cfg(root, [
        types.SimpleNamespace(id="dingtalk", poller=root),
        types.SimpleNamespace(id="feishu", poller=_fake_poller(enabled=False)),
    ])
    with patch("src.asr.tinyasr.shutil.which", return_value=None):
        st = collect_asr_status(cfg)
    assert st["state"] == "disabled"
    assert st["enabled"] is False
    assert st["ready"] is False


def test_collect_asr_status_not_ready(tmp_path):
    from web.routers.models import collect_asr_status

    root = _fake_poller(enabled=True, model_dir=str(tmp_path / "absent"))
    cfg = _fake_cfg(root, [types.SimpleNamespace(id="dingtalk", poller=root)])
    with patch("src.asr.tinyasr.shutil.which", return_value="/usr/bin/ffmpeg"):
        st = collect_asr_status(cfg)
    assert st["state"] == "not_ready"
    assert st["ready"] is False
    assert "model" in st["missing"] and "vad" in st["missing"]


def test_models_status_includes_asr():
    from web.routers import models as models_router

    with patch.object(models_router, "_collect_embedding", return_value={"state": "ready"}), \
         patch.object(models_router, "_collect_rerank", return_value={"state": "idle"}), \
         patch.object(models_router, "collect_asr_status", return_value={"state": "ready"}), \
         patch.object(models_router, "_collect_system", return_value={"cpu_percent": 1.0}), \
         patch.object(models_router, "_collect_gpu", return_value={"available": False}):
        out = asyncio.run(models_router.models_status())
    assert out["asr"] == {"state": "ready"}
    assert "embedding" in out and "rerank" in out and "system" in out
    assert isinstance(out["timestamp"], int)


# ---------------- POST /api/asr/test ----------------

def test_asr_test_endpoint_success(tmp_path):
    from web.routers import models as models_router

    d = _mk_ready_model_dir(tmp_path)
    poller = _fake_poller(enabled=True, model_dir=str(d))
    seen: dict = {}

    def fake_transcribe(path, **kw):
        seen["path"] = path
        seen.update(kw)
        assert Path(path).is_file()
        return "明天下午三点开会"

    with patch.object(models_router, "_get_asr_poller_cfg", return_value=(poller, None)), \
         patch(
             "src.asr.tinyasr.shutil.which",
             side_effect=lambda x: "/usr/bin/ffmpeg" if x == "ffmpeg" else None,
         ), \
         patch("src.asr.tinyasr.transcribe_voice_file", side_effect=fake_transcribe):
        res = asyncio.run(models_router.asr_test(_fake_request(), _upload()))
    assert res["success"] is True
    assert res["text"] == "明天下午三点开会"
    assert isinstance(res["elapsed_ms"], int)
    assert res["bytes"] == len(b"fake-audio")
    assert seen["lang"] == "zh"
    assert seen["model_dir"] == str(d)
    # 临时音频文件用完即删
    assert Path(seen["path"]).exists() is False


def test_asr_test_endpoint_not_ready(tmp_path):
    from web.routers import models as models_router

    poller = _fake_poller(enabled=True, model_dir=str(tmp_path / "absent"))
    with patch.object(models_router, "_get_asr_poller_cfg", return_value=(poller, None)), \
         patch("src.asr.tinyasr.shutil.which", return_value=None):
        res = asyncio.run(models_router.asr_test(_fake_request(), _upload()))
    assert res["success"] is False
    assert "setup_tinyasr.sh" in res["error"]


def test_asr_test_endpoint_model_error_degrades(tmp_path):
    from web.routers import models as models_router

    d = _mk_ready_model_dir(tmp_path)
    poller = _fake_poller(enabled=True, model_dir=str(d))
    with patch.object(models_router, "_get_asr_poller_cfg", return_value=(poller, None)), \
         patch(
             "src.asr.tinyasr.shutil.which",
             side_effect=lambda x: "/usr/bin/ffmpeg" if x == "ffmpeg" else None,
         ), \
         patch(
             "src.asr.tinyasr.transcribe_voice_file",
             side_effect=RuntimeError("tinyasr-cli 转写超时（>60s）"),
         ):
        res = asyncio.run(models_router.asr_test(_fake_request(), _upload()))
    assert res["success"] is False
    # 异常原文（含内部 CLI 名称 / 路径等）不得回显给前端，只返回通用失败提示
    assert "转写失败" in res["error"]
    assert "tinyasr-cli" not in res["error"]
    assert "超时" not in res["error"]


def test_asr_test_rejects_unsupported_ext():
    from web.routers import models as models_router

    resp = asyncio.run(models_router.asr_test(_fake_request(), _upload(filename="note.txt")))
    assert resp.status_code == 400
    payload = json.loads(resp.body)
    assert payload["success"] is False
    assert "不支持的音频格式" in payload["error"]


def test_asr_test_rejects_empty_file():
    from web.routers import models as models_router

    resp = asyncio.run(models_router.asr_test(_fake_request(), _upload(b"")))
    assert resp.status_code == 400
    assert json.loads(resp.body)["success"] is False


def test_asr_test_rejects_oversize(monkeypatch):
    from web.routers import models as models_router

    monkeypatch.setattr(models_router, "ASR_MAX_UPLOAD_BYTES", 8)
    resp = asyncio.run(models_router.asr_test(_fake_request(), _upload(b"0123456789")))
    assert resp.status_code == 413
    assert "过大" in json.loads(resp.body)["error"]

    # Content-Length 预检：明显超限时直接 413，不必读入内存
    resp2 = asyncio.run(
        models_router.asr_test(_fake_request(content_length=8 + 64 * 1024 + 1), _upload())
    )
    assert resp2.status_code == 413


# ---------------- 配置保存：同步所有平台 + 校验 ----------------

def test_apply_voice_asr_syncs_all_platforms():
    from web.routers.config import _apply_poller_advanced

    root = PollerConfig()
    feishu = PollerConfig()
    wecom = PollerConfig()
    cfg = types.SimpleNamespace(
        poller=root,
        platforms=[
            types.SimpleNamespace(id="dingtalk", poller=root),  # 根 poller 别名，需去重
            types.SimpleNamespace(id="feishu", poller=feishu),
            types.SimpleNamespace(id="wecom", poller=wecom),
        ],
    )
    upd = ConfigUpdate(
        poller_voice_asr_enabled=False,
        poller_voice_asr_lang=" zh ",
        poller_voice_asr_timeout_seconds=90,
        poller_voice_asr_model_dir=" /data/models/tinyasr ",
        poller_voice_asr_cli_path="",
    )
    _apply_poller_advanced(upd, cfg)
    for poller in (root, feishu, wecom):
        assert poller.voice_asr_enabled is False
        assert poller.voice_asr_lang == "zh"
        assert poller.voice_asr_timeout_seconds == 90
        assert poller.voice_asr_model_dir == "/data/models/tinyasr"
        assert poller.voice_asr_cli_path == ""


def test_apply_voice_asr_partial_update_keeps_others():
    from web.routers.config import _apply_poller_advanced

    root = PollerConfig(voice_asr_enabled=True, voice_asr_lang="zh")
    feishu = PollerConfig(voice_asr_enabled=True, voice_asr_lang="zh")
    cfg = types.SimpleNamespace(
        poller=root,
        platforms=[types.SimpleNamespace(id="feishu", poller=feishu)],
    )
    _apply_poller_advanced(ConfigUpdate(poller_voice_asr_enabled=False), cfg)
    assert root.voice_asr_enabled is False and feishu.voice_asr_enabled is False
    assert root.voice_asr_lang == "zh" and feishu.voice_asr_lang == "zh"
    assert root.voice_asr_timeout_seconds == 60


@pytest.mark.parametrize("kwargs", [
    {"poller_voice_asr_lang": "zh rm -rf"},
    {"poller_voice_asr_lang": ""},
    {"poller_voice_asr_timeout_seconds": 0},
    {"poller_voice_asr_timeout_seconds": 99999},
    {"poller_voice_asr_model_dir": "../etc/passwd"},
    {"poller_voice_asr_cli_path": "a/../b"},
])
def test_validate_rejects_bad_voice_asr(kwargs):
    from web.routers.config import _validate_update_config

    with pytest.raises(Exception) as e:
        _validate_update_config(ConfigUpdate(**kwargs))
    assert e.value.status_code == 400


def test_validate_accepts_good_voice_asr():
    from web.routers.config import _validate_update_config

    _validate_update_config(ConfigUpdate(
        poller_voice_asr_lang="zh",
        poller_voice_asr_timeout_seconds=60,
        poller_voice_asr_model_dir="data/models/tinyasr",
        poller_voice_asr_cli_path="",
    ))
