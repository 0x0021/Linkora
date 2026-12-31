#!/usr/bin/env bash
# 准备本地语音合成（TTS）所需的模型文件（全部落在 gitignored 的 data/ 下）。
#
#   bash scripts/setup_tts.sh            # 缺什么补什么（幂等，支持断点续传）
#   bash scripts/setup_tts.sh --check    # 只检查就绪状态，不联网
#   bash scripts/setup_tts.sh --force    # 强制重新下载模型
#   bash scripts/setup_tts.sh --matcha   # 额外/改下旧版 Matcha zh-baker（可选）
#
# 默认选型：sherpa-onnx（Apache-2.0）运行时 + MeloTTS vits-melo-tts-zh_en
#   - https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-melo-tts-zh_en.tar.bz2
#   - 中英双语、44.1 kHz 输出、MIT 许可，约 160 MiB；英文/缩写/数字自然朗读。
# 旧模型 matcha-icefall-zh-baker（纯中文词表、非商业许可，约 123 MiB 含 vocos 声码器）
#   仅作兼容保留：引擎按目录内容自动识别，两个都装时优先 MeloTTS。
# 运行时 Python 包由 pip 安装：sherpa-onnx==2.0.4（已写入 requirements.txt）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MODEL_DIR="$ROOT/data/models/tts"
MELO_DIR="$MODEL_DIR/vits-melo-tts-zh_en"
MATCHA_DIR="$MODEL_DIR/matcha-icefall-zh-baker"
VOCODER="$MODEL_DIR/vocos-22khz-univ.onnx"
BASE_URL="${TTS_MODEL_BASE:-https://github.com/k2-fsa/sherpa-onnx/releases/download}"
MELO_URL="$BASE_URL/tts-models/vits-melo-tts-zh_en.tar.bz2"
MATCHA_URL="$BASE_URL/tts-models/matcha-icefall-zh-baker.tar.bz2"
VOCODER_URL="$BASE_URL/vocoder-models/vocos-22khz-univ.onnx"
CURL="curl -fL --connect-timeout 15 --retry 1 -C -"

CHECK=0
FORCE=0
WANT_MATCHA=0
for arg in "$@"; do
    case "$arg" in
        --check) CHECK=1 ;;
        --force) FORCE=1 ;;
        --matcha) WANT_MATCHA=1 ;;
        *) echo "未知参数: $arg" >&2; exit 2 ;;
    esac
done

log() { printf '[setup-tts] %s\n' "$*"; }

melo_ok() {
    [ -s "$MELO_DIR/model.onnx" ] && [ -s "$MELO_DIR/lexicon.txt" ] \
        && [ -s "$MELO_DIR/tokens.txt" ] && [ -d "$MELO_DIR/dict" ]
}

matcha_ok() {
    [ -s "$MATCHA_DIR/model-steps-3.onnx" ] && [ -s "$MATCHA_DIR/lexicon.txt" ] \
        && [ -s "$MATCHA_DIR/tokens.txt" ] && [ -d "$MATCHA_DIR/dict" ] && [ -s "$VOCODER" ]
}

check_ready() {
    local ok=1
    command -v ffmpeg >/dev/null 2>&1 || { log "缺少 ffmpeg"; ok=0; }
    command -v ffprobe >/dev/null 2>&1 || { log "缺少 ffprobe"; ok=0; }
    if ! "${PYTHON:-$ROOT/.venv/bin/python}" -c "import sherpa_onnx" >/dev/null 2>&1; then
        log "缺少 Python 包 sherpa-onnx（$ROOT/.venv/bin/pip install sherpa-onnx==2.0.4）"
        ok=0
    fi
    if melo_ok; then
        [ "$ok" -eq 1 ] && log "就绪（引擎=MeloTTS vits-melo-tts-zh_en，ffmpeg/ffprobe + sherpa-onnx 齐备）"
    elif matcha_ok; then
        log "提示：未装 MeloTTS，当前将回退使用旧模型 Matcha zh-baker（仅中文、非商业许可）"
        [ "$ok" -eq 1 ] && log "就绪（引擎=Matcha zh-baker）"
    else
        log "缺少 TTS 模型：$MELO_DIR/model.onnx（运行 bash scripts/setup_tts.sh 下载）"
        ok=0
    fi
    [ "$ok" -eq 1 ] && exit 0
    exit 1
}

if [ "$CHECK" -eq 1 ]; then
    check_ready
fi

mkdir -p "$MODEL_DIR"

if [ "$WANT_MATCHA" -eq 0 ]; then
    if [ "$FORCE" -eq 1 ] || ! melo_ok; then
        log "下载 MeloTTS vits-melo-tts-zh_en 模型（约 160 MiB）..."
        $CURL "$MELO_URL" -o "$MODEL_DIR/vits-melo-tts-zh_en.tar.bz2"
        tar xf "$MODEL_DIR/vits-melo-tts-zh_en.tar.bz2" -C "$MODEL_DIR"
        rm -f "$MODEL_DIR/vits-melo-tts-zh_en.tar.bz2"
    else
        log "MeloTTS 模型已存在: $MELO_DIR"
    fi
    log "完成。检查运行环境：bash scripts/setup_tts.sh --check"
    exit 0
fi

# ---- 可选：旧版 Matcha zh-baker + vocos 声码器 ----
if [ "$FORCE" -eq 1 ] || [ ! -s "$MATCHA_DIR/model-steps-3.onnx" ]; then
    log "下载 Matcha zh-baker 模型（约 72 MiB）..."
    $CURL "$MATCHA_URL" -o "$MODEL_DIR/matcha-icefall-zh-baker.tar.bz2"
    tar xf "$MODEL_DIR/matcha-icefall-zh-baker.tar.bz2" -C "$MODEL_DIR"
    rm -f "$MODEL_DIR/matcha-icefall-zh-baker.tar.bz2"
else
    log "Matcha 模型已存在: $MATCHA_DIR"
fi
if [ "$FORCE" -eq 1 ] || [ ! -s "$VOCODER" ]; then
    log "下载 vocos-22khz-univ 声码器（约 51 MiB）..."
    $CURL "$VOCODER_URL" -o "$VOCODER"
else
    log "声码器已存在: $VOCODER"
fi

log "完成。检查运行环境：bash scripts/setup_tts.sh --check"
