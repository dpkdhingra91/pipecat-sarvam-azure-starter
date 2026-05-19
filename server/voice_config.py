"""Sarvam STT/TTS language + voice configuration.

Sarvam's `bulbul:v3` model supports 11 Indic languages + Indian English.
The `saaras:v3` STT model is open-vocabulary on the same set. Voices below
are the default speakers per language at time of writing — Sarvam ships
more, swap freely.

For per-deployment overrides, set TTS_VOICE_<LANG_CODE> env vars, e.g.
TTS_VOICE_HI=anushka would override the default Hindi voice.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from pipecat.transcriptions.language import Language


@dataclass(frozen=True)
class VoiceConfig:
    """One language's STT + TTS settings."""
    language_code: str
    language_name: str
    stt_language: Language
    tts_voice: str


# Curated defaults. shubh = friendly male voice that works for most use cases.
# Override per-language via TTS_VOICE_<CODE> env vars.
VOICE_MAP: dict[str, VoiceConfig] = {
    "en": VoiceConfig("en", "English",  Language.EN_IN, "shubh"),
    "hi": VoiceConfig("hi", "Hindi",    Language.HI_IN, "shubh"),
    "ta": VoiceConfig("ta", "Tamil",    Language.TA_IN, "shubh"),
    "te": VoiceConfig("te", "Telugu",   Language.TE_IN, "shubh"),
    "kn": VoiceConfig("kn", "Kannada",  Language.KN_IN, "shubh"),
    "ml": VoiceConfig("ml", "Malayalam", Language.ML_IN, "shubh"),
    "bn": VoiceConfig("bn", "Bengali",  Language.BN_IN, "shubh"),
    "gu": VoiceConfig("gu", "Gujarati", Language.GU_IN, "shubh"),
    "mr": VoiceConfig("mr", "Marathi",  Language.MR_IN, "shubh"),
    "pa": VoiceConfig("pa", "Punjabi",  Language.PA_IN, "shubh"),
    "or": VoiceConfig("or", "Odia",     Language.OR_IN, "shubh"),
}


def get_voice_config(language_code: str) -> VoiceConfig:
    """Return voice config for a language code, falling back to English."""
    cfg = VOICE_MAP.get(language_code, VOICE_MAP["en"])
    # Allow per-deployment voice override.
    env_voice = os.environ.get(f"TTS_VOICE_{cfg.language_code.upper()}")
    if env_voice:
        cfg = VoiceConfig(
            language_code=cfg.language_code,
            language_name=cfg.language_name,
            stt_language=cfg.stt_language,
            tts_voice=env_voice,
        )
    return cfg


def supported_languages() -> list[str]:
    """ISO-639-1 codes this server can run in."""
    return list(VOICE_MAP.keys())
