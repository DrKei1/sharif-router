import argparse
import asyncio
import logging
import os
import queue
import sys
import threading
from concurrent.futures import TimeoutError
from contextlib import aclosing, nullcontext
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import uvicorn

import proxy_service
from app_settings import BUNDLE_DIR, DATA_DIR, load_config, update_config
from browser_login import login_browser
from core_engine import EngineError, configured_model, set_console_visibility
from integrations import IntegrationsManager
from usage_stats import clear_usage, get_usage


logger = logging.getLogger(__name__)
CONSOLE_LOG_HANDLER = None


def run_in_server_loop(operation, timeout=120):
    loop = proxy_service.SERVER_LOOP
    if not loop or not loop.is_running():
        raise EngineError("سرویس محلی در دسترس نیست.")
    task = asyncio.run_coroutine_threadsafe(operation(), loop)
    try:
        return task.result(timeout)
    except TimeoutError as error:
        task.cancel()
        raise EngineError("زمان انتظار به پایان رسید. دوباره تلاش کنید.", 504) from error


def bridge_result(operation, success_message=None, timeout=120):
    try:
        value = run_in_server_loop(operation, timeout)
        message = success_message(value) if callable(success_message) else success_message
        return {"success": True, "message": message, "value": value}
    except EngineError as error:
        return {"success": False, "message": str(error), "code": error.code}
    except Exception as error:
        logger.warning("Desktop action failed (%s)", type(error).__name__)
        return {"success": False, "message": "انجام عملیات ممکن نشد. دوباره تلاش کنید."}


class AppApiBridge:
    def __init__(self, server, server_thread):
        self.engine = proxy_service.engine
        self.server = server
        self.server_thread = server_thread
        self.host = server.config.host
        self.port = server.config.port
        self.chat_streams = {}
        self.chat_streams_lock = threading.Lock()

    def get_status(self):
        return {
            "online": self.server.started and self.server_thread.is_alive(),
            "starting": not self.server.started and self.server_thread.is_alive(),
            "active_account": self.engine.active_account,
            "active_account_email": self.engine.get_account_email(self.engine.active_account),
            "restoring_session": self.engine.session_restoring,
            "latency": self.engine.last_latency,
            "port": self.port,
            "host": self.host,
            "metrics": self.engine.get_metrics(),
        }

    def get_config(self):
        return load_config()

    def save_config_key(self, key, value):
        return self.save_all_settings({key: value})

    def save_all_settings(self, changes):
        try:
            if not isinstance(changes, dict) or "active_account" in changes:
                raise ValueError("تنظیمات نامعتبر است.")
            if "model" in changes and changes["model"] not in ("UNSPECIFIED", load_config()["model"]):
                if all(changes["model"] != option["id"] for option in self.engine.get_available_models()):
                    raise ValueError("مدل انتخاب‌شده در حساب‌های متصل پیدا نشد.")
            config = update_config(changes)
            if "show_console" in changes:
                set_console_visibility(config["show_console"])
                set_console_logging(config["show_console"])
            restart = config["port"] != self.port or config["host"] != self.host
            return {
                "success": True,
                "restart_required": restart,
                "message": "تنظیمات ذخیره شد. برای اعمال آدرس جدید API برنامه را دوباره باز کنید."
                if restart else "تنظیمات ذخیره شد.",
            }
        except ValueError as error:
            return {"success": False, "message": str(error)}
        except OSError:
            return {"success": False, "message": "نوشتن فایل تنظیمات ممکن نشد."}

    def toggle_console(self, visible):
        return self.save_config_key("show_console", visible)

    def send_chat(self, prompt, use_history=True):
        result = bridge_result(lambda: self.engine.send_message(prompt, chat=use_history is True))
        if result["success"]:
            reply, latency = result["value"]
            return {"reply": reply, "latency": latency, "success": True}
        return {"reply": result["message"], "latency": None, "success": False, "code": result.get("code")}

    async def _produce_chat_stream(self, state, prompt, use_history, model):
        success = False
        cancelled = False
        try:
            async with aclosing(self.engine.stream_message(prompt, model, chat=use_history is True)) as output:
                async for delta in output:
                    state["events"].put({"type": "delta", "text": delta})
            success = True
        except asyncio.CancelledError:
            cancelled = True
        except EngineError as error:
            state["events"].put({"type": "error", "message": str(error), "code": error.code})
        except Exception as error:
            logger.warning("Chat stream failed (%s)", type(error).__name__)
            state["events"].put({"type": "error", "message": "دریافت پاسخ از Gemini ممکن نشد."})
        finally:
            state["events"].put({"type": "done", "success": success, "cancelled": cancelled})

    def start_chat_stream(self, prompt, use_history=True):
        if not isinstance(prompt, str) or not prompt.strip():
            return {"success": False, "message": "پیام خالی است.", "code": "invalid_request_error"}
        if len(prompt) > 400_000:
            return {"success": False, "message": "متن درخواست از حد مجاز طولانی‌تر است."}

        model = configured_model(load_config())
        stream_id = uuid4().hex
        state = {"events": queue.Queue(), "task": None}
        with self.chat_streams_lock:
            self.chat_streams[stream_id] = state

        async def schedule():
            state["task"] = asyncio.create_task(self._produce_chat_stream(state, prompt, use_history, model))
            await asyncio.sleep(0)

        try:
            run_in_server_loop(schedule, timeout=10)
        except EngineError as error:
            with self.chat_streams_lock:
                self.chat_streams.pop(stream_id, None)
            return {"success": False, "message": str(error), "code": error.code}
        except Exception as error:
            logger.warning("Could not start chat stream (%s)", type(error).__name__)
            with self.chat_streams_lock:
                self.chat_streams.pop(stream_id, None)
            return {"success": False, "message": "شروع پاسخ ممکن نشد."}
        return {"success": True, "stream_id": stream_id}

    def read_chat_stream(self, stream_id):
        with self.chat_streams_lock:
            state = self.chat_streams.get(stream_id)
        if state is None:
            return {"events": [], "missing": True}

        events = []
        for _ in range(64):
            try:
                events.append(state["events"].get_nowait())
            except queue.Empty:
                break
        return {"events": events, "missing": False}

    def cancel_chat_stream(self, stream_id):
        with self.chat_streams_lock:
            state = self.chat_streams.get(stream_id)
        task = state.get("task") if state else None
        loop = proxy_service.SERVER_LOOP
        if task and loop and loop.is_running() and not task.done():
            loop.call_soon_threadsafe(task.cancel)
            return True
        return False

    def finish_chat_stream(self, stream_id):
        with self.chat_streams_lock:
            state = self.chat_streams.pop(stream_id, None)
        task = state.get("task") if state else None
        loop = proxy_service.SERVER_LOOP
        if task and loop and loop.is_running() and not task.done():
            loop.call_soon_threadsafe(task.cancel)
        return state is not None

    def clear_chat_history(self):
        return bridge_result(self.engine.clear_chat, "تاریخچهٔ چت پاک شد.")

    def get_chat_transcript(self):
        return bridge_result(self.engine.get_chat_transcript)

    def clear_chat_transcript(self):
        return bridge_result(self.engine.clear_chat_transcript, "تاریخچهٔ گفتگو پاک شد.")

    def test_account(self, name, prompt):
        return bridge_result(lambda: self.engine.test_account(name, prompt))

    def list_accounts(self):
        return self.engine.list_accounts()

    def create_account(self, name):
        return bridge_result(lambda: self.engine.create_account(name), lambda name: f"پروفایل «{name}» ساخته شد.")

    def delete_account(self, name):
        return bridge_result(lambda: self.engine.delete_account(name), "پروفایل حذف شد.")

    def switch_account(self, name):
        return bridge_result(lambda: self.engine.init_client(name), "پروفایل فعال شد.", timeout=150)

    def launch_browser_login(self, name):
        return bridge_result(
            lambda: self.engine.launch_account_login(name),
            "نشست حساب تأیید شد و Gemini در دسترس است.",
            timeout=365,
        )

    def cancel_browser_login(self, name):
        return bridge_result(lambda: self.engine.cancel_login(name), timeout=70)

    def discard_unconnected_account(self, name):
        return bridge_result(lambda: self.engine.discard_unconnected_account(name), timeout=15)

    def get_available_models(self):
        return self.engine.get_available_models()

    def refresh_available_models(self):
        return bridge_result(self.engine.refresh_available_models, timeout=150)

    def _integration_settings(self):
        config = load_config()
        model = config["model"]
        return {
            "host": self.host,
            "port": self.port,
            "api_key": config["api_key"],
            "model": model if any(model == option["id"] for option in self.engine.get_available_models()) else "gemini-web",
        }

    def install_opencode(self):
        success, message = IntegrationsManager.install_to_opencode(**self._integration_settings())
        return {"success": success, "message": message}

    def uninstall_opencode(self):
        success, message = IntegrationsManager.uninstall_from_opencode()
        return {"success": success, "message": message}

    def open_opencode_config(self):
        success, message = IntegrationsManager.open_opencode_config()
        return {"success": success, "message": message}

    def install_claude_code(self):
        success, message = IntegrationsManager.install_to_claude_code(**self._integration_settings())
        return {"success": success, "message": message}

    def install_chatgpt(self):
        success, message = IntegrationsManager.install_to_chatgpt(**self._integration_settings())
        return {"success": success, "message": message}

    def get_integrations_info(self):
        return IntegrationsManager.get_all_integration_guides(**self._integration_settings())

    def get_usage(self, period):
        return get_usage(period)

    def clear_usage(self):
        return clear_usage()

    def get_logs(self):
        return self.engine.get_recent_logs(60)

    def clear_logs(self):
        return self.engine.clear_logs()


def configure_logging():
    try:
        path = DATA_DIR / "logs" / "proxy_server.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
        logging.basicConfig(
            level=logging.INFO,
            handlers=[handler],
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
    except OSError:
        logging.basicConfig(level=logging.WARNING)


def set_console_logging(visible):
    global CONSOLE_LOG_HANDLER
    root = logging.getLogger()
    if visible and CONSOLE_LOG_HANDLER is None and sys.stderr is not None:
        CONSOLE_LOG_HANDLER = logging.StreamHandler(sys.stderr)
        CONSOLE_LOG_HANDLER.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        root.addHandler(CONSOLE_LOG_HANDLER)
    elif not visible and CONSOLE_LOG_HANDLER is not None:
        root.removeHandler(CONSOLE_LOG_HANDLER)
        CONSOLE_LOG_HANDLER.close()
        CONSOLE_LOG_HANDLER = None


def make_server(config):
    return uvicorn.Server(uvicorn.Config(
        proxy_service.app,
        host=config["host"],
        port=config["port"],
        log_config=None,
        access_log=False,
        timeout_graceful_shutdown=5,
    ))


def run_proxy_server_only():
    configure_logging()
    set_console_logging(True)
    server = make_server(load_config())
    server.run()
    return 0 if server.started else 1


async def check_browser():
    with TemporaryDirectory(prefix="gemini-browser-check-") as profile:
        async with login_browser(Path(profile), headless=True) as session:
            await session.open("data:text/html,<title>GeminiWebPro Browser Check</title>")
            if await session.title() != "GeminiWebPro Browser Check":
                raise RuntimeError("Edge did not load the test page.")
            await session.open("edge://version/")
            command_line = await session.page.locator("#command_line").inner_text(timeout=5_000)
            if "--no-sandbox" in command_line.split():
                raise RuntimeError("Edge started with its sandbox disabled.")
            return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-only", action="store_true")
    parser.add_argument("--check-browser", action="store_true")
    args = parser.parse_args()
    if args.check_browser:
        configure_logging()
        set_console_logging(True)
        try:
            return asyncio.run(check_browser())
        except Exception as error:
            logger.exception("Installed Edge check failed")
            if sys.stderr:
                print(str(error), file=sys.stderr)
            return 1
    if args.server_only:
        return run_proxy_server_only()

    import webview

    config = load_config()
    set_console_visibility(config["show_console"])
    configure_logging()
    set_console_logging(config["show_console"])
    server = make_server(config)

    def serve():
        try:
            server.run()
        except SystemExit as error:
            logger.error("Local API could not bind to port %s (code %s)", config["port"], error.code)

    server_thread = threading.Thread(target=serve, name="local-api", daemon=True)
    server_thread.start()

    window = webview.create_window(
        title="Gemini Web - تیم برنامه‌نویسی شریف",
        url=os.fspath(BUNDLE_DIR / "ui" / "index.html"),
        js_api=AppApiBridge(server, server_thread),
        width=1080,
        height=720,
        min_size=(700, 500),
        background_color="#f8faf9",
    )
    try:
        renderer = "edgechromium"
        bridge = nullcontext()
        if sys.platform.startswith("linux"):
            from linux_webview import qt_csp_bridge

            renderer = "qt"
            bridge = qt_csp_bridge(window)
        with bridge:
            webview.start(gui=renderer, debug=False, icon=os.fspath(BUNDLE_DIR / "ui" / "assets" / "app.ico"))
    finally:
        server.should_exit = True
        server_thread.join(timeout=8)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

