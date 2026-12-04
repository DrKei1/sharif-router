import json
import os
import re
import sys
import tempfile
from pathlib import Path
from threading import RLock


FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(sys.executable if FROZEN else __file__).resolve().parent
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
USER_DATA = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "GeminiWebPro"
DATA_DIR = Path(os.environ.get("GEMINI_WEB_PRO_DATA_DIR", USER_DATA if FROZEN else APP_DIR))
CONFIG_FILE = DATA_DIR / "app_config.json"
CONFIG_LOCK = RLock()
DEFAULT_API_KEY = "local-gemini"

DEFAULT_CONFIG = {
    "language": "fa",
    "theme": "light",
    "show_console": False,
    "active_account": "",
    "port": 8050,
    "host": "127.0.0.1",
    "api_key": DEFAULT_API_KEY,
    "model": "UNSPECIFIED",
    "deep_research": False,
    "temporary_chat": False,
    "history_context_depth": 4,
    "fallback_enabled": False,
    "log_chat_content": False,
}

BOOLEAN_OPTIONS = {key for key, value in DEFAULT_CONFIG.items() if isinstance(value, bool)}


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    file_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as file:
            file_path = Path(file.name)
            json.dump(value, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(file_path, path)
    finally:
        if file_path:
            file_path.unlink(missing_ok=True)


def valid_option(key, value):
    if key in BOOLEAN_OPTIONS:
        return isinstance(value, bool)
    if key == "port":
        return type(value) is int and 1 <= value <= 65535
    if key == "history_context_depth":
        return type(value) is int and 0 <= value <= 10
    if key == "host":
        return value in ("127.0.0.1", "localhost")
    if key == "api_key":
        return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._~-]{1,160}", value) is not None
    if key == "language":
        return value in ("fa", "en")
    if key == "theme":
        return value in ("light", "dark")
    if key == "model":
        return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value) is not None
    return key == "active_account" and isinstance(value, str)


def load_config():
    with CONFIG_LOCK:
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        return DEFAULT_CONFIG | {key: value for key, value in data.items() if valid_option(key, value)}


def update_config(changes):
    with CONFIG_LOCK:
        if not isinstance(changes, dict) or any(
            not valid_option(key, value) for key, value in changes.items()
        ):
            raise ValueError("مقدار یکی از تنظیمات معتبر نیست.")
        config = load_config() | changes
        atomic_json(CONFIG_FILE, config)
        return config

