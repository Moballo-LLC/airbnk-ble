"""Airbnk model profiles and compatibility defaults for existing entries."""

from __future__ import annotations

from pyairbnk import (
    MODEL_PROFILE_BY_KEY,
    MODEL_PROFILE_BY_MODEL,
    MODEL_PROFILES,
    SUPPORTED_MODELS,
    BatteryBreakpoint,
    ModelProfile,
    get_model_profile,
)

# Profiles whose Lock permission changed after pyairbnk 1.2.1. Existing
# entries without a saved choice must retain their original permissions.
LEGACY_REMOTE_LOCK_DEFAULTS = {"m531": False}

__all__ = [
    "LEGACY_REMOTE_LOCK_DEFAULTS",
    "BatteryBreakpoint",
    "MODEL_PROFILE_BY_KEY",
    "MODEL_PROFILE_BY_MODEL",
    "MODEL_PROFILES",
    "ModelProfile",
    "SUPPORTED_MODELS",
    "get_model_profile",
]
