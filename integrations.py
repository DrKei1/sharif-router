import json
import os
import re
import tempfile
from pathlib import Path
from threading import RLock

from app_settings import DEFAULT_API_KEY, atomic_json


OPENCODE_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode"
OPENCODE_LOCK = RLock()
PROVIDER_ID = "gemini-web-pro"
JSONC_COMMENTS = re.compile(r'("(?:\\.|[^"\\])*")|//[^\r\n]*|/\*[\s\S]*?\*/')
JSONC_TRAILING_COMMAS = re.compile(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])')


def parse_jsonc(text):
    text = JSONC_COMMENTS.sub(lambda match: match[1] or " ", text)
    text = JSONC_TRAILING_COMMAS.sub(lambda match: match[1] or "", text)
    content = json.loads(text)
    if not isinstance(content, dict):
        raise ValueError("OpenCode configuration must contain a JSON object")
    return content


def desktop_path():
    fallback = Path.home() / "Desktop"
    if os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                path, _ = winreg.QueryValueEx(key, "Desktop")
                return Path(os.path.expandvars(path))
        except OSError:
            pass
    return fallback


def safe_write_launcher(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    file_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            file_path = Path(file.name)
            file.write(content)
        file_path.replace(path)
    finally:
        if file_path:
            file_path.unlink(missing_ok=True)


class IntegrationsManager:
    @staticmethod
    def get_opencode_path():
        env_path = os.environ.get("OPENCODE_CONFIG")
        if env_path:
            return Path(env_path).expanduser().resolve()
        json_path = OPENCODE_DIR / "opencode.json"
        jsonc_path = OPENCODE_DIR / "opencode.jsonc"
        return json_path if json_path.is_file() and not jsonc_path.is_file() else jsonc_path

    @staticmethod
    def get_opencode_status():
        path = IntegrationsManager.get_opencode_path()
        try:
            with OPENCODE_LOCK:
                if not path.is_file():
                    return {"configured": False, "installed": False}
                config = parse_jsonc(path.read_text(encoding="utf-8-sig"))
            return {
                "configured": any(
                    isinstance(config.get(key), dict) and PROVIDER_ID in config[key]
                    for key in ("provider", "providers")
                ),
                "installed": True,
            }
        except (OSError, ValueError):
            return {"configured": False, "installed": True, "config_error": True}

    @staticmethod
    def _update_opencode(port, host="127.0.0.1", api_key=DEFAULT_API_KEY, model="gemini-web", *, remove=False):
        path = IntegrationsManager.get_opencode_path()
        with OPENCODE_LOCK:
            try:
                original = path.read_bytes() if path.exists() else None
                config = parse_jsonc(original.decode("utf-8-sig")) if original is not None else {}
                if any(key in config and not isinstance(config[key], dict) for key in ("provider", "providers")):
                    raise ValueError("Invalid OpenCode provider settings")

                if remove:
                    keys = [key for key in ("providers", "provider") if PROVIDER_ID in config.get(key, {})]
                    if not keys:
                        return False, "پرووایدر Gemini Web در فایل OpenCode پیدا نشد."
                    for key in keys:
                        del config[key][PROVIDER_ID]
                    if isinstance(config.get("model"), str) and config["model"].startswith(PROVIDER_ID + "/"):
                        del config["model"]
                else:
                    legacy = "provider" in config and "providers" not in config
                    image_model = f"{model}-image"
                    models = {model: {"name": model, "tools": True}}
                    endpoint = {"baseURL": f"http://{host}:{port}/v1", "apiKey": api_key}
                    if legacy:
                        providers = config.setdefault("provider", {})
                        providers[PROVIDER_ID] = {
                            "name": "Gemini Web", "npm": "@ai-sdk/openai-compatible",
                            "options": endpoint, "models": models,
                        }
                    else:
                        models[model] = {
                            "name": model,
                            "capabilities": {"tools": True, "input": ["text", "image"], "output": ["text"]},
                        }
                        models[image_model] = {
                            "name": f"{model} Image Generator",
                            "modelID": "gemini-web-image",
                            "type": "image",
                            "capabilities": {"input": ["text"], "output": ["image"]},
                        }
                        config.setdefault("providers", {})[PROVIDER_ID] = {
                            "name": "Gemini Web", "package": "@opencode/ai/providers/openai-compatible",
                            "settings": endpoint, "models": models,
                        }
                    if not isinstance(config.get("model"), str) or not config["model"].strip():
                        config["model"] = f"{PROVIDER_ID}/{model}"

                if original is not None:
                    backup = path.with_suffix(path.suffix + ".gemini-web-pro.bak")
                    try:
                        with backup.open("xb") as file:
                            file.write(original)
                    except FileExistsError:
                        pass
                atomic_json(path, config)
                action = "حذف شد" if remove else "افزوده شد"
                return True, f"پرووایدر Gemini Web در OpenCode {action}."
            except (ValueError, UnicodeError):
                return False, "فایل تنظیمات OpenCode قابل خواندن نیست. فایل دست‌نخورده باقی ماند."
            except OSError:
                return False, "خواندن یا ذخیرهٔ فایل تنظیمات OpenCode ممکن نشد."

    @staticmethod
    def install_to_opencode(port=8050, host="127.0.0.1", api_key=DEFAULT_API_KEY, model="gemini-web"):
        return IntegrationsManager._update_opencode(port, host, api_key, model)

    @staticmethod
    def uninstall_from_opencode():
        return IntegrationsManager._update_opencode(8050, remove=True)

    @staticmethod
    def open_opencode_config():
        path = IntegrationsManager.get_opencode_path()
        if path.suffix.casefold() not in (".json", ".jsonc"):
            return False, "مسیر فایل پیکربندی OpenCode معتبر نیست."
        if not path.is_file():
            return False, "ابتدا پیکربندی خودکار OpenCode را اجرا کنید تا فایل ساخته شود."
        try:
            if os.name != "nt" or not hasattr(os, "startfile"):
                return False, "بازکردن فایل پیکربندی از این سیستم‌عامل پشتیبانی نمی‌شود."
            os.startfile(str(path))
            return True, "فایل پیکربندی OpenCode باز شد."
        except OSError:
            return False, "بازکردن فایل پیکربندی OpenCode ممکن نشد."

    @staticmethod
    def install_to_claude_code(port=8050, host="127.0.0.1", api_key=DEFAULT_API_KEY, model="gemini-web"):
        base = f"http://{host}:{port}"
        try:
            safe_write_launcher(
                desktop_path() / "Run_Claude_Code_Gemini.bat",
                '@echo off\nsetlocal\n'
                f'set "ANTHROPIC_BASE_URL={base}"\n'
                f'set "ANTHROPIC_API_KEY={api_key}"\n'
                f'set "ANTHROPIC_MODEL={model}"\n'
                'claude %*\n',
            )
            return True, "فایل اجرای Claude Code روی دسکتاپ ساخته شد. پراکسی از پیام متنی پشتیبانی می‌کند."
        except OSError:
            return False, "ساخت فایل اجرای Claude Code ممکن نشد."

    @staticmethod
    def install_to_chatgpt(port=8050, host="127.0.0.1", api_key=DEFAULT_API_KEY, model="gemini-web"):
        try:
            atomic_json(desktop_path() / "NextChat_Settings_Gemini_Web.json", {
                "serverUrl": f"http://{host}:{port}/v1",
                "apiKey": api_key,
                "customModels": f"{model},auto",
                "model": model,
            })
            return True, "فایل تنظیمات کلاینت سازگار با OpenAI روی دسکتاپ ساخته شد."
        except OSError:
            return False, "ساخت فایل تنظیمات کلاینت ممکن نشد."

    @staticmethod
    def get_all_integration_guides(host="127.0.0.1", port=8050, api_key=DEFAULT_API_KEY, model="gemini-web"):
        base = f"http://{host}:{port}"
        command = (
            f'$env:ANTHROPIC_BASE_URL="{base}"; '
            f'$env:ANTHROPIC_API_KEY="{api_key}"; '
            f'$env:ANTHROPIC_MODEL="{model}"; claude'
        )
        return {
            "opencode": {
                "path": str(IntegrationsManager.get_opencode_path()),
                "status": IntegrationsManager.get_opencode_status(),
            },
            "claude_code": {"env_powershell": command},
            "openai_compatible": {"base_url": f"{base}/v1", "api_key": api_key, "model": model},
            "anthropic_compatible": {"messages_endpoint": f"{base}/v1/messages"},
        }

