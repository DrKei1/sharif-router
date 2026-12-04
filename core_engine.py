import asyncio
import ctypes
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import time
from collections import OrderedDict, deque
from contextlib import aclosing
from datetime import datetime
from pathlib import Path
from threading import RLock

from gemini_webapi import GeminiClient
from gemini_webapi.constants import Model
try:
    from gemini_webapi.exceptions import AuthError, UsageLimitExceeded
except ImportError:
    from gemini_webapi.exceptions import AuthError, UsageLimitExceededError as UsageLimitExceeded
from loguru import logger as upstream_logger

from app_settings import DATA_DIR, atomic_json, load_config, update_config, valid_option
from browser_login import BrowserUnavailable, GEMINI_URL, login_browser
from usage_stats import record_usage


upstream_logger.disable("gemini_webapi")
os.environ.setdefault("GEMINI_COOKIE_PATH", str(DATA_DIR / "session_cache"))
PROFILES_DIR = DATA_DIR / "profiles"
LOG_FILE = DATA_DIR / "logs" / "chat_history.jsonl"
CHAT_TRANSCRIPT_FILE = DATA_DIR / "chat_transcript.json"
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_CHAT_TRANSCRIPT_MESSAGES = 100
AUTH_NAMES = ("__Secure-1PSID", "__Secure-1PSIDTS")
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
}
logger = logging.getLogger(__name__)


class EngineError(Exception):
    def __init__(self, message, status=503, code="service_unavailable"):
        super().__init__(message)
        self.status = status
        self.code = code


def configured_model(config):
    selection = config["model"]
    return Model.__members__.get(selection, selection)


def set_console_visibility(visible):
    if os.name != "nt":
        return
    kernel32 = ctypes.windll.kernel32
    kernel32.GetConsoleWindow.restype = ctypes.c_void_p
    hwnd = kernel32.GetConsoleWindow()
    if visible and not hwnd:
        kernel32.AllocConsole()
        hwnd = kernel32.GetConsoleWindow()
    if hwnd:
        if visible and sys.stdout is None:
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
        if visible and sys.stderr is None:
            sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace")
        ctypes.windll.user32.ShowWindow(ctypes.c_void_p(hwnd), 5 if visible else 0)


def session_cookies(raw):
    cookies = {}
    if isinstance(raw, dict):
        return {
            key: value
            for key, value in raw.items()
            if isinstance(key, str) and key and isinstance(value, str) and value
        }
    if not isinstance(raw, (list, tuple)):
        return cookies
    for cookie in raw:
        if not isinstance(cookie, dict):
            continue
        name = cookie.get("name")
        if not isinstance(name, str) or not name:
            continue
        domain = cookie.get("domain")
        if not isinstance(domain, str) or domain.lstrip(".") not in ("google.com", "gemini.google.com"):
            continue
        expires = cookie.get("expires", cookie.get("expiry"))
        if isinstance(expires, (int, float)) and 0 < expires < time.time():
            continue
        value = cookie.get("value")
        if isinstance(value, str) and value:
            cookies[name] = value
    return cookies


def read_profile_session(profile):
    try:
        saved = json.loads((profile / "cookies.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError, AttributeError):
        return {}, ""
    if isinstance(saved, dict) and isinstance(saved.get("cookies"), dict):
        email = saved.get("email")
        return session_cookies(saved["cookies"]), email if isinstance(email, str) else ""
    return session_cookies(saved), ""


def read_session(profile):
    return read_profile_session(profile)[0]


def profile_path(name):
    if not isinstance(name, str) or not re.fullmatch(r"[\w -]{1,60}", name) or not name.strip():
        raise EngineError("نام پروفایل باید ۱ تا ۶۰ حرف، عدد، فاصله، خط تیره یا زیرخط باشد.", 400)
    if name != name.strip() or name.upper() in RESERVED_NAMES:
        raise EngineError("این نام برای پروفایل معتبر نیست.", 400)
    profile = PROFILES_DIR / name
    # Windows junctions and symlinks must never lead account operations elsewhere.
    attrs = getattr(profile.lstat(), "st_file_attributes", 0) if os.path.lexists(profile) else 0
    if profile.is_symlink() or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise EngineError("مسیر پروفایل معتبر نیست.", 400)
    if profile.resolve().parent != PROFILES_DIR.resolve():
        raise EngineError("مسیر پروفایل معتبر نیست.", 400)
    return profile


class GeminiCoreEngine:
    def __init__(self):
        self.active_account = load_config()["active_account"]
        self.client = None
        self.api_chat_sessions = OrderedDict()
        self.conversation_history = deque(maxlen=10)
        self.chat_transcript = deque(self._read_chat_transcript(), maxlen=MAX_CHAT_TRANSCRIPT_MESSAGES)
        self.last_latency = 0.0
        self.total_requests = 0
        self.successful_requests = 0
        self.failed_requests = 0
        self.start_time = time.monotonic()
        self.lock = asyncio.Lock()
        self.login_lock = asyncio.Lock()
        self.login_account = None
        self.login_task = None
        self.session_restoring = False
        self.log_lock = RLock()

    @property
    def is_connected(self):
        return self.client is not None

    def list_accounts(self):
        if not PROFILES_DIR.is_dir():
            return []
        accounts = []
        for entry in sorted(PROFILES_DIR.iterdir(), key=lambda path: path.name.casefold()):
            try:
                profile = profile_path(entry.name)
            except (EngineError, OSError):
                continue
            if profile.is_dir():
                name = profile.name
                cookies, email = read_profile_session(profile)
                if not email and name.casefold() in {"cookies", "default"}:
                    continue
                accounts.append({
                    "name": name,
                    "email": email,
                    "has_auth": AUTH_NAMES[0] in cookies,
                    "is_active": name == self.active_account,
                    "connected": name == self.active_account and self.is_connected,
                    "login_pending": name == self.login_account,
                })
        return accounts

    def get_account_email(self, name):
        try:
            return read_profile_session(profile_path(name))[1]
        except (EngineError, OSError):
            return ""

    @staticmethod
    def _client_models(client):
        list_models = getattr(client, "list_models", None)
        models = list_models() if list_models else None
        models_by_id = {}
        for model in models or []:
            key = getattr(model, "model_id", "") or model.model_name
            if model.is_available and valid_option("model", key):
                models_by_id[key] = model
        return models_by_id

    @classmethod
    def _find_client_model(cls, client, selection):
        models = cls._client_models(client)
        if selection in models:
            return models[selection]
        # Previously saved names stay usable, but never guess between variants.
        matches = [model for model in models.values() if model.model_name == selection]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _saved_models(profile):
        try:
            models = json.loads((profile / "models.json").read_text(encoding="utf-8"))
            if isinstance(models, dict):
                return {key: label for key, label in models.items() if valid_option("model", key) and isinstance(label, str)}
        except (OSError, ValueError):
            pass
        return {}

    @staticmethod
    def _save_models(profile, models):
        try:
            atomic_json(profile / "models.json", {key: model.display_name or key for key, model in models.items()})
        except OSError:
            logger.warning("Account model catalog could not be saved")

    def _models_by_account(self):
        return {
            account["name"]: self._saved_models(PROFILES_DIR / account["name"])
            for account in self.list_accounts() if account["has_auth"]
        }

    def get_available_models(self):
        models = {}
        for account_models in self._models_by_account().values():
            models.update(account_models)
        if self.client:
            models.update({key: model.display_name or key for key, model in self._client_models(self.client).items()})
        return [{"id": key, "label": models[key]} for key in sorted(models)]

    async def refresh_available_models(self):
        for name in self._models_by_account():
            profile = profile_path(name)
            if name == self.active_account and self.client:
                self._save_models(profile, self._client_models(self.client))
                continue
            cookies = read_session(profile)
            if not cookies.get(AUTH_NAMES[0]):
                continue
            client = GeminiClient(cookies[AUTH_NAMES[0]], cookies.get(AUTH_NAMES[1]))
            try:
                await self._initialize_client(client, cookies, auto_refresh=False)
                if read_session(profile) == cookies:
                    self._save_models(profile, self._client_models(client))
            except EngineError as error:
                if error.status == 401 and read_session(profile) == cookies:
                    self._save_models(profile, {})
            finally:
                try:
                    await client.close()
                except Exception:
                    logger.warning("Model discovery client close failed")
        return self.get_available_models()

    async def create_account(self, name):
        try:
            if not isinstance(name, str):
                raise EngineError("نام پروفایل معتبر نیست.", 400)
            name = name.strip().replace(" ", "_")
            if name:
                profile_path(name).mkdir(parents=True, exist_ok=False)
                return name
            base = "Google account" if load_config()["language"] == "en" else "حساب گوگل"
            index = 1
            while True:
                candidate = base if index == 1 else f"{base} {index}"
                try:
                    profile_path(candidate).mkdir(parents=True, exist_ok=False)
                    return candidate
                except FileExistsError:
                    index += 1
        except FileExistsError as error:
            raise EngineError("پروفایلی با این نام وجود دارد.", 409) from error
        except OSError as error:
            raise EngineError("ساخت پوشهٔ پروفایل ممکن نشد.") from error

    async def delete_account(self, name):
        async with self.lock:
            profile = profile_path(name)
            if not profile.is_dir():
                raise EngineError("پروفایل پیدا نشد.", 404)
            actual_name = next(
                (entry.name for entry in PROFILES_DIR.iterdir() if entry.name.casefold() == name.casefold()),
                name,
            )
            if self.login_account == actual_name:
                raise EngineError("پنجرهٔ ورود این پروفایل را ببندید و دوباره تلاش کنید.", 409)
            is_active = actual_name == self.active_account
            try:
                if is_active:
                    await self._close_client()
                session = read_session(profile)
                shutil.rmtree(profile)
                self._forget_session(session)
                if is_active:
                    self.active_account = ""
                    self.conversation_history.clear()
                    update_config({"active_account": ""})
            except OSError as error:
                raise EngineError("حذف کامل پوشهٔ پروفایل ممکن نشد.") from error

    def _forget_session(self, session):
        token = session.get(AUTH_NAMES[0], "")
        if not re.fullmatch(r"[a-zA-Z0-9._-]{1,250}", token):
            return
        cached = Path(os.environ["GEMINI_COOKIE_PATH"]) / f".cached_cookies_{token}.json"
        try:
            cached.unlink(missing_ok=True)
        except OSError:
            logger.warning("Saved Gemini session cache could not be removed")

    async def _close_client(self):
        client, self.client = self.client, None
        self.api_chat_sessions.clear()
        if client:
            try:
                await client.close()
            except Exception:
                logger.warning("Gemini client close failed")

    async def close(self):
        await self.cancel_login()
        async with self.lock:
            await self._close_client()

    async def _activate(self, name, cookies=None, email=""):
        profile = profile_path(name)
        if not profile.is_dir():
            raise EngineError("پروفایل پیدا نشد.", 404)
        save_session = cookies is not None
        if cookies is None:
            cookies = read_session(profile)
        if not cookies.get(AUTH_NAMES[0]):
            raise EngineError("برای این پروفایل ابتدا از پنجرهٔ مرورگر وارد گوگل شوید.", 401, "account_required")

        client = GeminiClient(cookies[AUTH_NAMES[0]], cookies.get(AUTH_NAMES[1]))
        adopted = False
        try:
            await self._initialize_client(client, cookies, auto_refresh=True)
            if save_session:
                atomic_json(profile / "cookies.json", {"cookies": cookies, "email": email})
            self._save_models(profile, self._client_models(client))
            if name != self.active_account:
                update_config({"active_account": name})
                self.conversation_history.clear()
            await self._close_client()
            self.client = client
            self.active_account = name
            adopted = True
        finally:
            if not adopted:
                try:
                    await client.close()
                except Exception:
                    logger.warning("Unadopted Gemini client close failed")

    @staticmethod
    async def _initialize_client(client, cookies, *, auto_refresh):
        os.makedirs(os.environ["GEMINI_COOKIE_PATH"], exist_ok=True)
        for key, value in cookies.items():
            if key not in AUTH_NAMES and isinstance(value, str) and value:
                client._cookies.set(key, value, domain=".google.com", secure=True)
        try:
            await asyncio.wait_for(client.init(timeout=90, auto_refresh=auto_refresh), timeout=30)
        except AuthError as error:
            raise EngineError("نشست گوگل معتبر نیست. دوباره وارد حساب شوید.", 401, "account_required") from error
        except Exception as error:
            logger.info("Gemini initialization failed (%s)", type(error).__name__)
            raise EngineError("اتصال به Gemini برقرار نشد. اینترنت و دسترسی به Gemini را بررسی کنید.", 502) from error

    async def init_client(self, name=None):
        async with self.lock:
            name = self.active_account if name is None else name
            if not name:
                raise EngineError("ابتدا یک حساب گوگل اضافه کنید.", 401, "account_required")
            if self.client and name == self.active_account:
                return
            await self._activate(name)

    async def launch_account_login(self, name):
        if self.login_lock.locked():
            raise EngineError("یک پنجرهٔ ورود از قبل باز است.", 409, "login_in_progress")
        async with self.login_lock:
            profile = profile_path(name)
            if not profile.is_dir():
                raise EngineError("پروفایل پیدا نشد.", 404)
            self.login_account = name
            self.login_task = asyncio.current_task()
            try:
                async with login_browser(profile) as session:
                    await self._wait_for_login(session, name)
            except BrowserUnavailable as error:
                raise EngineError(str(error), 503, "browser_unavailable") from error
            except asyncio.CancelledError as error:
                raise EngineError("ورود لغو شد.", 499, "login_cancelled") from error
            finally:
                self.login_account = None
                self.login_task = None

    async def cancel_login(self, name=None):
        task = self.login_task
        if task and (name is None or name == self.login_account):
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def discard_unconnected_account(self, name):
        profile = profile_path(name)
        if profile.is_dir() and name != self.active_account and not read_session(profile):
            await self.delete_account(name)

    async def _wait_for_login(self, session, name):
        await session.open(GEMINI_URL)
        deadline = time.monotonic() + 240
        rejected = None
        while time.monotonic() < deadline:
            state = await session.snapshot()
            if state.blocked:
                raise EngineError(
                    "گوگل ورود از پنجرهٔ برنامه را مسدود کرد. برای چت در نسخهٔ وب، Gemini را در مرورگر عادی باز کن.",
                    403,
                    "google_sign_in_blocked",
                )
            if not state.open:
                break
            cookies = session_cookies(state.cookies)
            if state.on_gemini and cookies != rejected and AUTH_NAMES[0] in cookies:
                try:
                    email = await session.account_email()
                    async with self.lock:
                        await self._activate(name, cookies, email)
                except EngineError as error:
                    if error.status != 401:
                        raise
                    rejected = cookies
                else:
                    return
            await asyncio.sleep(0.75)
        raise EngineError("ورود کامل نشد. دوباره تلاش کنید.", 401, "login_incomplete")

    async def clear_chat(self):
        async with self.lock:
            self.conversation_history.clear()

    def _read_chat_transcript(self):
        try:
            records = json.loads(CHAT_TRANSCRIPT_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            logger.warning("Saved chat transcript could not be read")
            return []
        if not isinstance(records, list):
            logger.warning("Saved chat transcript has an invalid format")
            return []
        messages = []
        for record in records:
            if (
                isinstance(record, dict)
                and record.get("role") in ("user", "assistant")
                and isinstance(record.get("content"), str)
            ):
                messages.append({
                    "role": record["role"],
                    "content": record["content"],
                    "timestamp": record.get("timestamp", ""),
                    "source": record.get("source") if record.get("source") in ("in_app", "api") else "in_app",
                    "endpoint": record.get("endpoint", "") if isinstance(record.get("endpoint", ""), str) else "",
                })
        return messages[-MAX_CHAT_TRANSCRIPT_MESSAGES:]

    def _append_chat_transcript(self, prompt, reply, *, source="in_app", endpoint=""):
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        self.chat_transcript.extend((
            {"role": "user", "content": prompt, "timestamp": timestamp, "source": source, "endpoint": endpoint},
            {"role": "assistant", "content": reply, "timestamp": timestamp, "source": source, "endpoint": endpoint},
        ))
        try:
            atomic_json(CHAT_TRANSCRIPT_FILE, list(self.chat_transcript))
        except (OSError, ValueError):
            logger.warning("Chat transcript could not be saved")

    async def get_chat_transcript(self):
        async with self.lock:
            return [dict(message) for message in self.chat_transcript]

    async def clear_chat_transcript(self):
        async with self.lock:
            try:
                atomic_json(CHAT_TRANSCRIPT_FILE, [])
            except (OSError, ValueError) as error:
                raise EngineError("پاک‌کردن تاریخچهٔ گفتگو ممکن نشد.", 500, "history_clear_failed") from error
            self.chat_transcript.clear()

    def _chat_prompt(self, prompt, config):
        depth = config["history_context_depth"]
        if not self.conversation_history or not depth or config["temporary_chat"]:
            return prompt
        history = list(self.conversation_history)[-depth:]
        context = "\n".join(f"{role}: {content}" for role, content in history)
        return f"تاریخچه گفتگوی اخیر:\n{context}\n\nپیام جدید کاربر:\n{prompt}"

    def _attempt_accounts(self, config):
        name = self.active_account
        if not name:
            raise EngineError("ابتدا یک حساب گوگل اضافه کنید.", 401, "account_required")
        yield name
        if config["fallback_enabled"]:
            for account in self.list_accounts():
                if account["name"] != name and account["has_auth"]:
                    yield account["name"]

    def _generation_options(self, config, model):
        selected = configured_model(config) if model is None else model
        return {
            "model": selected,
            "temporary": config["temporary_chat"],
            "deep_research": config["deep_research"],
        }

    def _model_accounts(self, config, selected):
        if not isinstance(selected, str):
            yield from self._attempt_accounts(config)
            return
        if not self.active_account:
            raise EngineError("ابتدا یک حساب گوگل اضافه کنید.", 401, "account_required")
        active = self.active_account
        # Always check the live active client before relying on its disk catalog.
        yield active
        for name, models in self._models_by_account().items():
            if name != active and (selected in models or config["fallback_enabled"]):
                yield name

    @staticmethod
    def _missing_model():
        return EngineError("مدل انتخاب‌شده در حساب‌های متصل در دسترس نیست؛ فهرست مدل‌ها را تازه کنید.", 404, "model_not_found")

    async def generate_image(self, prompt, model=None):
        """Generate an image through Gemini Web and return its bytes and MIME type."""
        async with self.lock:
            config = load_config()
            options = self._generation_options(config, model)
            selected = options["model"]
            options["temporary"] = True
            options["deep_research"] = False
            started = time.monotonic()
            self.total_requests += 1
            reply = ""
            completed = False
            last_error = None
            images = []
            try:
                for name in self._model_accounts(config, selected):
                    try:
                        if name != self.active_account or not self.client:
                            await self._activate(name)
                        if isinstance(selected, str):
                            available = self._find_client_model(self.client, selected)
                            if available is None:
                                last_error = self._missing_model()
                                continue
                            options["model"] = available
                        output = await self.client.generate_content(prompt, **options)
                        candidate = output.candidates[output.chosen]
                        generated = candidate.generated_images
                        if not generated:
                            raise EngineError(
                                "مدل Gemini تصویری تولید نکرد. یک مدل یا درخواست تولید تصویر را انتخاب کنید.",
                                502,
                                "image_not_generated",
                            )
                        with tempfile.TemporaryDirectory(prefix="gemini-web-image-") as directory:
                            for index, image in enumerate(generated, start=1):
                                saved_path = await image.save(
                                    path=directory,
                                    filename=f"generated-{index}",
                                )
                                path = Path(saved_path)
                                mime = {
                                    ".png": "image/png",
                                    ".jpg": "image/jpeg",
                                    ".jpeg": "image/jpeg",
                                    ".webp": "image/webp",
                                    ".gif": "image/gif",
                                }.get(path.suffix.lower(), "application/octet-stream")
                                images.append({"bytes": path.read_bytes(), "mime_type": mime})
                        reply = output.text or f"Generated {len(images)} image(s)."
                        completed = True
                        break
                    except UsageLimitExceeded:
                        last_error = EngineError("سهمیهٔ Gemini برای این حساب تمام شده است.", 429, "rate_limit_error")
                    except AuthError:
                        await self._close_client()
                        last_error = EngineError("نشست گوگل منقضی شده است. دوباره وارد شوید.", 401, "account_required")
                    except EngineError as error:
                        if error.status != 401:
                            raise
                        last_error = error
                    except Exception as error:
                        logger.info("Gemini image generation failed (%s)", type(error).__name__)
                        raise EngineError("تولید تصویر از Gemini ممکن نشد.", 502, "upstream_error") from error
                    if images:
                        raise last_error
                if not completed:
                    raise last_error or EngineError("تولید تصویر از Gemini ممکن نشد.", 502, "upstream_error")
                if not images:
                    raise EngineError("Gemini تصویر قابل دریافت برنگرداند.", 502, "image_download_failed")
                return reply, images
            finally:
                latency = time.monotonic() - started
                if completed and not config["temporary_chat"]:
                    self._append_chat_transcript(
                        prompt,
                        f"{reply}\n[Generated {len(images)} image(s)]",
                        source="api",
                        endpoint="/v1/images/generations",
                    )
                self._record_interaction(prompt, reply, latency, completed, config, usage_prompt=prompt if completed else None)

    def has_api_chat_session(self, session_key):
        return session_key in self.api_chat_sessions

    def _api_chat_session(self, session_key, model):
        model_key = getattr(model, "model_id", None) or getattr(model, "model_name", None) or str(model)
        cached = self.api_chat_sessions.get(session_key)
        if cached and cached[0] == model_key:
            self.api_chat_sessions.move_to_end(session_key)
            return cached[1]
        session = self.client.start_chat(model=model)
        self.api_chat_sessions[session_key] = (model_key, session)
        self.api_chat_sessions.move_to_end(session_key)
        while len(self.api_chat_sessions) > 64:
            self.api_chat_sessions.popitem(last=False)
        return session

    async def _generate(self, prompt, chat, model, stream, *, transcript_user=None, transcript_endpoint="", api_session_key=None, files=None):
        async with self.lock:
            config = load_config()
            options = self._generation_options(config, model)
            selected = options["model"]
            started = time.monotonic()
            self.total_requests += 1
            reply = ""
            completed = False
            last_error = None
            try:
                for name in self._model_accounts(config, selected):
                    try:
                        if name != self.active_account or not self.client:
                            await self._activate(name)
                        if isinstance(selected, str):
                            available = self._find_client_model(self.client, selected)
                            if available is None:
                                last_error = self._missing_model()
                                continue
                            options["model"] = available
                        if api_session_key:
                            options["chat"] = self._api_chat_session(api_session_key, options["model"])
                        full_prompt = self._chat_prompt(prompt, config) if chat else prompt
                        for image_file in files or ():
                            if hasattr(image_file, "seek"):
                                image_file.seek(0)
                        if stream:
                            async with aclosing(self.client.generate_content_stream(
                                full_prompt, files=files or None, **options,
                            )) as outputs:
                                async for output in outputs:
                                    if output.text_delta:
                                        reply += output.text_delta
                                        yield output.text_delta
                        else:
                            output = await self.client.generate_content(full_prompt, files=files or None, **options)
                            reply = output.text
                        if not reply.strip():
                            raise EngineError("Gemini پاسخ متنی برنگرداند.", 502, "empty_response")
                        completed = True
                        break
                    except UsageLimitExceeded:
                        last_error = EngineError("سهمیهٔ Gemini برای این حساب تمام شده است.", 429, "rate_limit_error")
                    except AuthError:
                        await self._close_client()
                        last_error = EngineError("نشست گوگل منقضی شده است. دوباره وارد شوید.", 401, "account_required")
                    except EngineError as error:
                        if error.status != 401:
                            raise
                        last_error = error
                    except Exception as error:
                        logger.info("Gemini generation failed (%s)", type(error).__name__)
                        raise EngineError("دریافت پاسخ از Gemini ممکن نشد.", 502, "upstream_error") from error
                    if reply:
                        raise last_error
                if not completed:
                    raise last_error
            finally:
                latency = time.monotonic() - started
                if completed and not config["temporary_chat"]:
                    if chat:
                        self.conversation_history.extend((("User", prompt), ("Assistant", reply)))
                        self._append_chat_transcript(prompt, reply)
                    elif isinstance(transcript_user, str) and transcript_user.strip():
                        self._append_chat_transcript(
                            transcript_user, reply, source="api", endpoint=transcript_endpoint,
                        )
                self._record_interaction(prompt, reply, latency, completed, config, usage_prompt=full_prompt if completed else None)
            if not stream:
                yield reply

    async def send_message(self, prompt, *, chat=False, model=None, transcript_user=None, transcript_endpoint="", api_session_key=None, files=None):
        if not isinstance(prompt, str) or not prompt.strip():
            raise EngineError("پیام خالی است.", 400, "invalid_request_error")
        if len(prompt) > 400_000:
            raise EngineError("متن درخواست از حد مجاز طولانی‌تر است.", 413)
        started = time.monotonic()
        async with aclosing(self._generate(
            prompt, chat, model, stream=False,
            transcript_user=transcript_user, transcript_endpoint=transcript_endpoint,
            api_session_key=api_session_key,
            files=files,
        )) as outputs:
            reply = await anext(outputs)
        return reply, time.monotonic() - started

    async def test_account(self, name, prompt):
        if not isinstance(prompt, str) or not prompt.strip():
            raise EngineError("پیام آزمایشی خالی است.", 400, "invalid_request_error")
        if len(prompt) > 400_000:
            raise EngineError("متن درخواست از حد مجاز طولانی‌تر است.", 413)
        async with self.lock:
            profile = profile_path(name)
            if not profile.is_dir():
                raise EngineError("حساب پیدا نشد.", 404)
            config = load_config()
            started = time.monotonic()
            self.total_requests += 1
            client = self.client if name == self.active_account else None
            own_client = client is None
            reply = ""
            try:
                if own_client:
                    cookies = read_session(profile)
                    if not cookies.get(AUTH_NAMES[0]):
                        raise EngineError("ابتدا وارد این حساب شوید.", 401, "account_required")
                    client = GeminiClient(cookies[AUTH_NAMES[0]], cookies.get(AUTH_NAMES[1]))
                    await self._initialize_client(client, cookies, auto_refresh=False)
                output = await asyncio.wait_for(client.generate_content(prompt, temporary=True), timeout=45)
                if not output.text or not output.text.strip():
                    raise EngineError("Gemini پاسخ متنی برنگرداند.", 502, "empty_response")
                reply = output.text
                return reply, time.monotonic() - started
            except AuthError as error:
                raise EngineError("نشست گوگل معتبر نیست. دوباره وارد حساب شوید.", 401, "account_required") from error
            except UsageLimitExceeded as error:
                raise EngineError("سهمیهٔ Gemini برای این حساب تمام شده است.", 429, "rate_limit_error") from error
            except TimeoutError as error:
                raise EngineError("زمان آزمایش اتصال به پایان رسید.", 504, "upstream_timeout") from error
            except EngineError:
                raise
            except Exception as error:
                logger.info("Account connection test failed (%s)", type(error).__name__)
                raise EngineError("آزمایش اتصال به Gemini موفق نبود.", 502, "upstream_error") from error
            finally:
                self._record_interaction(prompt, reply, time.monotonic() - started, bool(reply), config, account=name)
                if own_client and client:
                    try:
                        await client.close()
                    except Exception:
                        logger.warning("Account test client close failed")

    def _record_interaction(self, prompt, reply, latency, completed, config, *, usage_prompt=None, account=None):
        if completed:
            self.last_latency = latency
            self.successful_requests += 1
            record_usage(prompt if usage_prompt is None else usage_prompt, reply)
        else:
            self.failed_requests += 1
        keep_content = config["log_chat_content"] and not config["temporary_chat"]
        self.log_interaction(prompt if keep_content else "", reply if keep_content else "", latency, completed, account=account)

    def stream_message(self, prompt, model, *, chat=False, transcript_user=None, transcript_endpoint="", api_session_key=None, files=None):
        return self._generate(
            prompt, chat, model, stream=True,
            transcript_user=transcript_user, transcript_endpoint=transcript_endpoint,
            api_session_key=api_session_key,
            files=files,
        )

    def get_metrics(self):
        hours, remainder = divmod(int(time.monotonic() - self.start_time), 3600)
        minutes, seconds = divmod(remainder, 60)
        return {
            "uptime": f"{hours:02d}:{minutes:02d}:{seconds:02d}",
            "total_requests": self.total_requests,
            "successful_requests": self.successful_requests,
            "failed_requests": self.failed_requests,
            "success_rate": round(self.successful_requests / self.total_requests * 100, 1)
            if self.total_requests else None,
            "latency": round(self.last_latency, 2),
            "is_connected": self.is_connected,
            "active_account": self.active_account,
        }

    def log_interaction(self, user_msg, bot_msg, latency, success, *, account=None):
        entry = {
            "timestamp": datetime.now().astimezone().isoformat(sep=" ", timespec="seconds"),
            "account": account if account is not None else self.active_account or "",
            "latency": round(latency, 2),
            "success": success,
            "user": user_msg[:300],
            "bot": bot_msg[:500],
        }
        try:
            with self.log_lock:
                LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
                if LOG_FILE.is_file() and LOG_FILE.stat().st_size >= MAX_LOG_BYTES:
                    LOG_FILE.replace(LOG_FILE.with_suffix(".previous.jsonl"))
                with LOG_FILE.open("a", encoding="utf-8") as file:
                    file.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            logger.warning("Request log write failed")

    def get_recent_logs(self, limit=50):
        try:
            with self.log_lock, LOG_FILE.open(encoding="utf-8", errors="replace") as file:
                rows = deque(maxlen=limit)
                for line in file:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
                return list(reversed(rows))
        except OSError:
            return []

    def clear_logs(self):
        try:
            with self.log_lock:
                LOG_FILE.unlink(missing_ok=True)
                LOG_FILE.with_suffix(".previous.jsonl").unlink(missing_ok=True)
            return True
        except OSError:
            return False

