#!/usr/bin/env bash
# 准备本地语音合成（TTS）所需的模型文件（全部落在 gitignored 的 data/ 下）。
#
#   bash scripts/setup_tts.sh            # 缺什么补什么（幂等，支持断点续传）
#   bash scripts/setup_tts.sh --check    # 只检查就绪状态，不联网
#   bash scripts/setup_tts.sh --force    # 强制重新下载模型与声码器
#
# 选型：sherpa-onnx（Apache-2.0）运行时 + Matcha zh-baker 中文模型 + vocos 声码器
#   - https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/matcha-icefall-zh-baker.tar.bz2
#   - https://github.com/k2-fsa/sherpa-onnx/releases/download/vocoder-models/vocos-22khz-univ.onnx
# 注意：matcha-icefall-zh-baker 训练数据（Baker 数据集）仅限非商业用途。
# 运行时 Python 包由 pip 安装：sherpa-onnx==2.0.4（已写入 requirements.txt）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MODEL_DIR="$ROOT/data/models/tts"
MATCHA_DIR="$MODEL_DIR/matcha-icefall-zh-baker"
VOCODER="$MODEL_DIR/vocos-22khz-univ.onnx"
BASE_URL="${TTS_MODEL_BASE:-https://github.com/k2-fsa/sherpa-onnx/releases/download}"
MATCHA_URL="$BASE_URL/tts-models/matcha-icefall-zh-baker.tar.bz2"
VOCODER_URL="$BASE_URL/vocoder-models/vocos-22khz-univ.onnx"
CURL="curl -fL --connect-timeout 15 --retry 1 -C -"

CHECK=0
FORCE=0
for arg in "$@"; do
    case "$arg" in
        --check) CHECK=1 ;;
        --force) FORCE=1 ;;
        *) echo "未知参数: $arg" >&2; exit 2 ;;
    esac
done

log() { printf '[setup-tts] %s\n' "$*"; }

check_ready() {
    local ok=1
    command -v ffmpeg >/dev/null 2>&1 || { log "缺少 ffmpeg"; ok=0; }
    command -v ffprobe >/dev/null 2>&1 || { log "缺少 ffprobe"; ok=0; }
    if ! "${PYTHON:-$ROOT/.venv/bin/python}" -c "import sherpa_onnx" >/dev/null 2>&1; then
        log "缺少 Python 包 sherpa-onnx（$ROOT/.venv/bin/pip install sherpa-onnx==2.0.4）"
        ok=0
    fi
    [ -s "$MATCHA_DIR/model-steps-3.onnx" ] || { log "缺少 $MATCHA_DIR/model-steps-3.onnx"; ok=0; }
    [ -s "$MATCHA_DIR/lexicon.txt" ] || { log "缺少 $MATCHA_DIR/lexicon.txt"; ok=0; }
    [ -s "$MATCHA_DIR/tokens.txt" ] || { log "缺少 $MATCHA_DIR/tokens.txt"; ok=0; }
    [ -d "$MATCHA_DIR/dict" ] || { log "缺少 $MATCHA_DIR/dict"; ok=0; }
    [ -s "$VOCODER" ] || { log "缺少 $VOCODER"; ok=0; }
    if [ "$ok" -eq 1 ]; then
        log "就绪（ffmpeg/ffprobe + sherpa-onnx + 模型/声码器齐备）"
        exit 0
    fi
    exit 1
}

if [ "$CHECK" -eq 1 ]; then
    check_ready
fi

mkdir -p "$MODEL_DIR"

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
