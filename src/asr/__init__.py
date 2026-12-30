"""本地语音识别（TinyASR）。"""

from src.asr.tinyasr import default_model_dir, is_tinyasr_ready, transcribe_voice_file

__all__ = ["default_model_dir", "is_tinyasr_ready", "transcribe_voice_file"]
