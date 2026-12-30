"""compat_stubs.py — Minimal standalone config & stub helpers.

Replaces optional host-framework imports (config/memory/mode managers) so every
module in this repository stays self-contained and portable.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("JARVIS_DATA_DIR") or (REPO_ROOT / "data"))
CONFIG_PATH = Path(os.getenv("JARVIS_WA_CONFIG") or (REPO_ROOT / "config.json"))


def load_config() -> dict[str, Any]:
    """Load optional local config.json (never committed to git)."""
    if CONFIG_PATH.is_file():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def get_owner_name() -> str:
    return (os.getenv("OWNER_NAME") or load_config().get("owner_name") or "the owner").strip()


def get_assistant_name() -> str:
    return (os.getenv("ASSISTANT_NAME") or load_config().get("assistant_name") or "JARVIS").strip()


def get_voice() -> str:
    return (os.getenv("GEMINI_VOICE") or load_config().get("voice") or "Charon").strip()


def get_env(key: str, default: str = "") -> str:
    return os.getenv(key, default)


def load_memory() -> dict[str, Any]:
    return {}


def format_memory_for_prompt(_mem: dict[str, Any] | None = None) -> str:
    return ""


def search_memory(_query: str) -> str:
    return ""


def save_episodic_event(*_args: Any, **_kwargs: Any) -> None:
    return None


def get_whatsapp_mode() -> str:
    return str(load_config().get("mode") or "screener")


def get_whatsapp_greeting() -> str:
    owner = get_owner_name()
    asst = get_assistant_name()
    return f"Hello, this is {asst}, {owner}'s AI assistant. How may I help you?"


def build_whatsapp_prompt_block() -> str:
    return ""


def lookup_business_service(_service: str = "all") -> str:
    return "No business services configured."


def book_business_appointment(*_args: Any, **_kwargs: Any) -> str:
    return "Appointment booking is not configured in standalone mode."


def fold(text: str) -> str:
    return " ".join(str(text or "").strip().lower().split())
