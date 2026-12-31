"""本地语音合成（TTS）与钉钉音频回复。"""

from src.tts.audio import (
    AudioConversionError,
    AudioToolMissingError,
    check_audio_tools,
    probe_duration_ms,
    wav_to_ogg_opus,
)
from src.tts.service import (
    VOICE_MODES,
    VoiceReplyError,
    send_voice_reply,
    should_use_voice,
)
from src.tts.sherpa_engine import (
    SynthesizedAudio,
    TtsSynthesisError,
    TtsUnavailableError,
    check_environment,
    default_model_dir,
    synthesize_to_wav,
)
from src.tts.text import clean_text_for_tts, split_text_for_tts

__all__ = [
    "AudioConversionError",
    "AudioToolMissingError",
    "SynthesizedAudio",
    "TtsSynthesisError",
    "TtsUnavailableError",
    "VOICE_MODES",
    "VoiceReplyError",
    "check_audio_tools",
    "check_environment",
    "clean_text_for_tts",
    "default_model_dir",
    "probe_duration_ms",
    "send_voice_reply",
    "should_use_voice",
    "split_text_for_tts",
    "synthesize_to_wav",
    "wav_to_ogg_opus",
]
