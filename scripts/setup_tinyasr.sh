#!/usr/bin/env bash
# 准备 TinyASR 本地语音转写所需的模型与 CLI（全部落在 gitignored 的 data/ 下）。
#
#   bash scripts/setup_tinyasr.sh            # 缺什么补什么（幂等）
#   bash scripts/setup_tinyasr.sh --check    # 只检查就绪状态，不联网/不编译
#   bash scripts/setup_tinyasr.sh --force    # 强制重新下载模型与编译 CLI
#
# 上游：https://github.com/dkaraush/tinyasr （Apache-2.0）
# 模型：https://huggingface.co/TelegramMessenger/TinyASR （zh.tzf.gz + silero_vad.onnx.gz + tinypar.tpar.gz）
# 注意：上游仓库附带全部语言模型（>1 GiB），这里只按固定 commit 拉取 20 个 Rust 源文件。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MODEL_DIR="$ROOT/data/models/tinyasr"
SRC_DIR="$ROOT/data/tinyasr-src"
REV="c2e03f26442ab2e4b9e14c3919a85eede2f86d84"
RAW="${TINYASR_SOURCE_BASE:-https://raw.githubusercontent.com/dkaraush/tinyasr/$REV}"
# 默认走国内可达的 HF 镜像；生产机直连 huggingface.co 会 TCP 超时
HF="${TINYASR_MODEL_BASE:-https://hf-mirror.com/TelegramMessenger/TinyASR/resolve/main/models}"
CURL="curl -fsSL --connect-timeout 15 --max-time 180 --retry 1"

CHECK=0
FORCE=0
for arg in "$@"; do
    case "$arg" in
        --check) CHECK=1 ;;
        --force) FORCE=1 ;;
        *) echo "未知参数: $arg" >&2; exit 2 ;;
    esac
done

log() { printf '[setup-tinyasr] %s\n' "$*"; }

# 20 个 Rust 源文件（与 REV 对应），避免 clone 整仓的模型大文件
SRC_FILES=(
    Cargo.toml
    src/lib.rs src/compat.rs src/context.rs src/fbank.rs src/ffi.rs src/file.rs
    src/kernels.rs src/model.rs src/no_std_runtime.rs src/onnx.rs src/par.rs
    src/pool.rs src/session.rs src/text.rs src/tinypar.rs src/vad.rs src/zapformer.rs
    src/lid/ffi.rs src/lid/gemm.rs src/lid/mod.rs
)

# 模型：.gz 下载后解压为 .tzf / .onnx / .tpar（tinyasr 只吃未压缩文件）
MODELS=(zh.tzf.gz silero_vad.onnx.gz tinypar.tpar.gz)

if [ "$CHECK" -eq 1 ]; then
    OK=1
    command -v ffmpeg >/dev/null 2>&1 || { log "缺少 ffmpeg"; OK=0; }
    [ -x "$MODEL_DIR/tinyasr-cli" ] || { log "缺少 $MODEL_DIR/tinyasr-cli"; OK=0; }
    for m in "${MODELS[@]}"; do
        out="${m%.gz}"
        [ -s "$MODEL_DIR/$out" ] || { log "缺少 $MODEL_DIR/$out"; OK=0; }
    done
    if [ "$OK" -eq 1 ]; then log "就绪（ffmpeg + tinyasr-cli + 模型齐备）"; exit 0; fi
    exit 1
fi

mkdir -p "$MODEL_DIR" "$SRC_DIR"

# 1) 下载模型
for m in "${MODELS[@]}"; do
    out="${m%.gz}"
    if [ "$FORCE" -eq 0 ] && [ -s "$MODEL_DIR/$out" ]; then
        log "模型已存在: $out"
        continue
    fi
    log "下载模型: $m"
    $CURL "$HF/$m" -o "$MODEL_DIR/$m"
    gzip -dkf "$MODEL_DIR/$m"
    rm -f "$MODEL_DIR/$m"
done

# 2) 拉取固定 commit 的 Rust 源码
NEED_SRC=0
for f in "${SRC_FILES[@]}"; do
    if [ ! -s "$SRC_DIR/$f" ]; then NEED_SRC=1; break; fi
done
if [ "$FORCE" -eq 1 ] || [ "$NEED_SRC" -eq 1 ]; then
    log "拉取 tinyasr 源码（$REV）"
    mkdir -p "$SRC_DIR/src/lid"
    for f in "${SRC_FILES[@]}"; do
        mkdir -p "$SRC_DIR/$(dirname "$f")"
        curl -fsSL --connect-timeout 10 --max-time 30 --retry 0 "$RAW/$f" -o "$SRC_DIR/$f"
    done
fi

# 3) 编译 CLI（构建产物放 data/models/tinyasr/build，不污染仓库）
if [ "$FORCE" -eq 1 ] || [ ! -x "$MODEL_DIR/tinyasr-cli" ]; then
    command -v cargo >/dev/null 2>&1 || { log "缺少 cargo，无法编译 tinyasr-cli（Ubuntu 请安装 cargo 包）"; exit 1; }
    log "编译 tinyasr-cli ..."
    CARGO_TARGET_DIR="$MODEL_DIR/build" cargo build --release \
        --manifest-path "$ROOT/scripts/tinyasr-cli/Cargo.toml"
    cp "$MODEL_DIR/build/release/tinyasr-cli" "$MODEL_DIR/tinyasr-cli"
    chmod +x "$MODEL_DIR/tinyasr-cli"
fi

log "完成：tinyasr-cli + zh.tzf + silero_vad.onnx + tinypar.tpar"
