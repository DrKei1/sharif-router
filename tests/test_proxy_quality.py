import asyncio
import base64
import json
import os
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
from collections import OrderedDict
from contextlib import aclosing, asynccontextmanager, closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from gemini_webapi.constants import MODEL_HEADER_KEY
from gemini_webapi.types import AvailableModel

import app_settings
import core_engine
import desktop_app
import integrations
import proxy_service
import usage_stats
from browser_login import BrowserState, BrowserUnavailable, EdgeSession, login_browser
from playwright.async_api import Error as PlaywrightError


class FakeGemini:
    def __init__(self):
        self.calls = []
        self.failure = None
        self.closed = False

    async def close(self):
        self.closed = True

    async def generate_content(self, prompt, **options):
        self.calls.append((prompt, options))
        if self.failure:
            raise self.failure
        return SimpleNamespace(text="پاسخ آزمایشی")

    async def generate_content_stream(self, prompt, **options):
        self.calls.append((prompt, options))
        try:
            if self.failure:
                raise self.failure
            yield SimpleNamespace(text_delta="پاسخ ")
            yield SimpleNamespace(text_delta="آزمایشی")
        finally:
            self.stream_closed = True


def model_variant(model_id, label):
    return AvailableModel(model_id=model_id, model_name="same-legacy-name",
                          display_name=label, description="", capacity=4)


class UpstreamModelWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_pinned_wrapper_builds_distinct_outbound_model_headers(self):
        class CapturedBeforeNetwork(BaseException):
            pass

        model_ids = []

        class MockTransport:
            def stream(self, method, url, *, headers, **options):
                model_ids.append(json.loads(headers[MODEL_HEADER_KEY])[4])
                raise CapturedBeforeNetwork

        client = core_engine.GeminiClient()
        client._running = True  # Never initialize a real session in this test.
        client.access_token = "offline-test-only"
        client.client = MockTransport()
        for model_id in ("neon-test-id", "carbon-test-id"):
            with self.assertRaises(CapturedBeforeNetwork):
                async for _ in client._generate(prompt="test", model=model_variant(model_id, "Same")):
                    self.fail("Mock transport should stop before a response")
        self.assertEqual(model_ids, ["neon-test-id", "carbon-test-id"])


class BrandingAssetTests(unittest.TestCase):
    def test_logo_and_multiresolution_icon_are_packaged_and_valid(self):
        root = Path(__file__).resolve().parents[1]
        png_path = root / "ui" / "assets" / "sharif-api.png"
        png = png_path.read_bytes()
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(struct.unpack(">II", png[16:24]), (512, 512))
        self.assertIn(png[25], (4, 6), "UI logo PNG should retain an alpha channel")

        icon = (root / "ui" / "assets" / "app.ico").read_bytes()
        reserved, kind, count = struct.unpack_from("<HHH", icon, 0)
        self.assertEqual((reserved, kind), (0, 1))
        sizes = set()
        for index in range(count):
            width, height, _, _, planes, bits, length, offset = struct.unpack_from(
                "<BBBBHHII", icon, 6 + index * 16,
            )
            sizes.add((width or 256, height or 256))
            self.assertEqual((planes, bits), (1, 32))
            self.assertGreater(length, 8)
            self.assertTrue(icon[offset:offset + length].startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue({(16, 16), (32, 32), (48, 48), (256, 256)}.issubset(sizes))

        spec = (root / "GeminiWebPro.spec").read_text(encoding="utf-8")
        self.assertIn('icon="ui/assets/app.ico"', spec)
        self.assertIn('datas = [("ui", "ui")]', spec)


class IsolatedData:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for obj, attr, value in (
            (app_settings, "CONFIG_FILE", self.root / "app_config.json"),
            (core_engine, "PROFILES_DIR", self.root / "profiles"),
            (core_engine, "LOG_FILE", self.root / "logs" / "chat_history.jsonl"),
            (core_engine, "CHAT_TRANSCRIPT_FILE", self.root / "chat_transcript.json"),
            (usage_stats, "USAGE_FILE", self.root / "usage.sqlite3"),
            (integrations, "OPENCODE_DIR", self.root / "opencode"),
        ):
            patcher = patch.object(obj, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        environment = patch.dict(os.environ, {"GEMINI_COOKIE_PATH": str(self.root / "session_cache")})
        environment.start()
        self.addCleanup(environment.stop)
        self.engine = core_engine.GeminiCoreEngine()
        self.fake = FakeGemini()

    def attach_fake(self):
        self.engine.active_account = "test"
        self.engine.client = self.fake


class EngineTests(IsolatedData, unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_and_failed_login_do_not_activate(self):
        path = self.root / "profiles" / await self.engine.create_account("sandbox")
        session = SimpleNamespace(open=AsyncMock(), snapshot=AsyncMock(return_value=BrowserState(False)))
        with self.assertRaises(core_engine.EngineError):
            await self.engine._wait_for_login(session, "sandbox")
        session.open.assert_awaited_once_with(core_engine.GEMINI_URL)
        self.assertFalse((path / "cookies.json").exists())
        self.assertEqual(self.engine.active_account, "")

        client = SimpleNamespace(init=AsyncMock(side_effect=core_engine.AuthError()), close=AsyncMock())
        with patch.object(core_engine, "GeminiClient", return_value=client):
            with self.assertRaises(core_engine.EngineError):
                await self.engine._activate("sandbox", {"__Secure-1PSID": "mock"})
        client.close.assert_awaited_once()
        self.assertFalse((path / "cookies.json").exists())
        self.assertEqual(self.engine.active_account, "")

    async def test_google_sign_in_block_is_reported_without_waiting(self):
        session = SimpleNamespace(
            open=AsyncMock(),
            snapshot=AsyncMock(return_value=BrowserState(True, blocked=True)),
        )
        with self.assertRaises(core_engine.EngineError) as rejected:
            await self.engine._wait_for_login(session, "sandbox")
        self.assertEqual(rejected.exception.code, "google_sign_in_blocked")
        session.snapshot.assert_awaited_once()
        self.assertEqual(self.engine.active_account, "")

    async def test_login_saves_cookies_before_browser_closes(self):
        name = await self.engine.create_account("دو حساب")
        path = self.root / "profiles" / name
        session = SimpleNamespace(open=AsyncMock(), account_email=AsyncMock(return_value="first_last@example.com"), snapshot=AsyncMock(return_value=BrowserState(True, True, (
            {"name": "__Secure-1PSID", "value": "mock", "domain": ".google.com"},
            {"name": "unrelated", "value": "ignore", "domain": ".google.com"},
            {"name": "__Secure-1PSIDTS", "value": "unrelated", "domain": "example.invalid"},
        ))))
        client = SimpleNamespace(init=AsyncMock(), close=AsyncMock(), _cookies=SimpleNamespace(set=lambda *args, **kwargs: None))
        with patch.object(core_engine, "GeminiClient", return_value=client) as factory:
            await self.engine._wait_for_login(session, name)
        factory.assert_called_once_with("mock", None)
        self.assertEqual(app_settings.load_config()["active_account"], name)
        self.assertEqual(core_engine.read_session(path)["__Secure-1PSID"], "mock")
        self.assertEqual(self.engine.get_account_email(name), "first_last@example.com")
        self.assertTrue(self.engine.list_accounts()[0]["connected"])
        self.assertEqual(self.engine.list_accounts()[0]["email"], "first_last@example.com")

    async def test_legacy_cookie_file_has_no_email(self):
        name = await self.engine.create_account("legacy")
        path = self.root / "profiles" / name
        (path / "cookies.json").write_text('{"__Secure-1PSID": "mock"}', encoding="utf-8")
        account, = self.engine.list_accounts()
        self.assertTrue(account["has_auth"])
        self.assertEqual(account["email"], "")

    async def test_invalid_profiles_are_rejected(self):
        for name in ("..", "../outside", "CON", "C:\\outside", "a<script>"):
            with self.subTest(name=name), self.assertRaises(core_engine.EngineError):
                await self.engine.delete_account(name)
        self.assertEqual(await self.engine.create_account("نام حساب"), "نام_حساب")

    async def test_console_is_hidden_by_default(self):
        self.assertFalse(app_settings.load_config()["show_console"])

    async def test_chat_transcript_persists_full_recent_messages_separately(self):
        self.attach_fake()
        for number in range(51):
            await self.engine.send_message(f"user message {number}", chat=True)
        await self.engine.send_message(
            "full API prompt containing caller history", transcript_user="latest API question",
            transcript_endpoint="/v1/chat/completions",
        )

        transcript = await self.engine.get_chat_transcript()
        self.assertEqual(len(transcript), 100)
        self.assertEqual(transcript[0]["role"], "user")
        self.assertEqual(transcript[0]["content"], "user message 2")
        self.assertEqual(transcript[1]["role"], "assistant")
        self.assertEqual(transcript[1]["content"], "پاسخ آزمایشی")
        self.assertEqual(transcript[-2]["content"], "latest API question")
        self.assertEqual(transcript[-1]["role"], "assistant")
        self.assertEqual(transcript[-2]["source"], "api")
        self.assertEqual(transcript[-2]["endpoint"], "/v1/chat/completions")
        self.assertTrue(transcript[-1]["timestamp"])
        self.assertTrue(all(not row["user"] for row in self.engine.get_recent_logs()))
        self.assertEqual(len(self.engine.conversation_history), 10)

        restored = core_engine.GeminiCoreEngine()
        self.assertEqual(await restored.get_chat_transcript(), transcript)
        prompt_context = list(self.engine.conversation_history)
        await self.engine.clear_chat_transcript()
        self.assertEqual(await self.engine.get_chat_transcript(), [])
        self.assertEqual(list(self.engine.conversation_history), prompt_context)
        self.assertEqual(json.loads(core_engine.CHAT_TRANSCRIPT_FILE.read_text(encoding="utf-8")), [])

    async def test_streamed_desktop_chat_is_saved_once_to_transcript(self):
        self.attach_fake()
        async with aclosing(self.engine.stream_message("streamed user", None, chat=True)) as stream:
            self.assertEqual("".join([delta async for delta in stream]), "پاسخ آزمایشی")
        transcript = await self.engine.get_chat_transcript()
        self.assertEqual([message["role"] for message in transcript], ["user", "assistant"])
        self.assertEqual([message["content"] for message in transcript], ["streamed user", "پاسخ آزمایشی"])
        self.assertTrue(all(message["source"] == "in_app" for message in transcript))

    async def test_chat_history_is_only_used_by_desktop_chat(self):
        self.attach_fake()
        await self.engine.send_message("private one", chat=True)
        await self.engine.send_message("separate")
        await self.engine.send_message("private two", chat=True)
        self.assertEqual(self.fake.calls[1][0], "separate")
        self.assertIn("private one", self.fake.calls[2][0])
        self.assertNotIn("separate", self.fake.calls[2][0])
        self.assertEqual(self.engine.get_metrics()["successful_requests"], 3)
        self.assertTrue(all(not row["user"] for row in self.engine.get_recent_logs()))
        app_settings.update_config({"history_context_depth": 0, "log_chat_content": True})
        await self.engine.send_message("no history", chat=True)
        self.assertEqual(self.fake.calls[-1][0], "no history")
        self.assertEqual(self.engine.get_recent_logs()[0]["user"], "no history")

    async def test_usage_counts_successful_chat_and_stream_without_saving_text(self):
        self.attach_fake()
        await self.engine.send_message("دو کلمه", chat=True)
        async with aclosing(self.engine.stream_message("second", None)) as stream:
            reply = "".join([chunk async for chunk in stream])
        texts = ("دو کلمه", "پاسخ آزمایشی", "second", reply)
        expected = {
            "tokens": sum(usage_stats.estimate_tokens(text) for text in texts),
            "input_tokens": sum(usage_stats.estimate_tokens(text) for text in texts[::2]),
            "output_tokens": sum(usage_stats.estimate_tokens(text) for text in texts[1::2]),
            "characters": sum(map(len, texts)),
            "input_characters": sum(map(len, texts[::2])),
            "output_characters": sum(map(len, texts[1::2])),
            "words": 7,
            "input_words": 3,
            "output_words": 4,
        }
        for period, size in (("day", 24), ("week", 7), ("month", 30), ("all", 1)):
            points = usage_stats.get_usage(period)
            self.assertEqual(len(points), size)
            for metric, value in expected.items():
                self.assertEqual(sum(point[metric] for point in points), value)
        self.engine.clear_logs()
        self.assertEqual(usage_stats.get_usage("all")[0]["words"], expected["words"])
        self.assertNotIn(b"second", usage_stats.USAGE_FILE.read_bytes())

    async def test_usage_keeps_legacy_totals_when_adding_the_token_breakdown(self):
        now = datetime.now()
        with closing(sqlite3.connect(usage_stats.USAGE_FILE)) as db, db:
            db.execute("CREATE TABLE usage(day TEXT, hour INTEGER, tokens INTEGER, characters INTEGER, words INTEGER, PRIMARY KEY(day, hour))")
            db.execute("INSERT INTO usage VALUES (?, ?, 10, 40, 5)", (now.date().isoformat(), now.hour))
        with patch.object(usage_stats, "datetime") as clock:
            clock.now.return_value = now
            before, = usage_stats.get_usage("all")
            self.assertEqual((before["tokens"], before["input_tokens"], before["output_tokens"]), (10, 0, 0))
            usage_stats.record_usage("test", "response")
            after, = usage_stats.get_usage("all")
        self.assertEqual((after["tokens"], after["input_tokens"], after["output_tokens"]), (13, 1, 2))
        self.assertEqual((after["characters"], after["input_characters"], after["output_characters"]), (52, 4, 8))

    async def test_clear_usage_removes_all_legacy_and_current_rows(self):
        self.assertTrue(usage_stats.clear_usage())
        self.assertFalse(usage_stats.USAGE_FILE.exists())
        now = datetime.now()
        with closing(sqlite3.connect(usage_stats.USAGE_FILE)) as db, db:
            db.execute("CREATE TABLE usage(day TEXT, hour INTEGER, tokens INTEGER, characters INTEGER, words INTEGER, PRIMARY KEY(day, hour))")
            db.execute("INSERT INTO usage VALUES (?, ?, 10, 40, 5)", (now.date().isoformat(), now.hour))
        with patch.object(usage_stats, "datetime") as clock:
            clock.now.return_value = now
            usage_stats.record_usage("test", "response")
            before, = usage_stats.get_usage("all")
            self.assertGreater(before["tokens"], 0)
            self.assertGreater(before["characters"], 0)
            self.assertGreater(before["words"], 0)
            self.assertTrue(usage_stats.clear_usage())
        with closing(sqlite3.connect(usage_stats.USAGE_FILE)) as db:
            rows, = db.execute("SELECT COUNT(*) FROM usage").fetchone()
        self.assertEqual(rows, 0)

    async def test_legacy_internal_accounts_are_hidden_without_deleting_sessions(self):
        for name in ("Cookies", "Default", "regular"):
            await self.engine.create_account(name)
            profile = core_engine.profile_path(name)
            (profile / "cookies.json").write_text('{"__Secure-1PSID": "mock"}', encoding="utf-8")
        self.assertEqual([account["name"] for account in self.engine.list_accounts()], ["regular"])
        self.assertTrue((core_engine.profile_path("Default") / "cookies.json").is_file())

    async def test_model_catalog_combines_available_models_and_routes_a_selected_model(self):
        self.attach_fake()
        await self.engine.create_account("test")
        await self.engine.create_account("second")
        for name in ("test", "second"):
            profile = core_engine.profile_path(name)
            (profile / "cookies.json").write_text('{"__Secure-1PSID": "mock"}', encoding="utf-8")
        first = SimpleNamespace(model_name="first", display_name="First", is_available=True)
        second = SimpleNamespace(model_name="other", display_name="Other", is_available=True)
        unavailable = SimpleNamespace(model_name="unavailable", display_name="Unavailable", is_available=False)
        self.fake.list_models = lambda: [first, unavailable]
        other_client = SimpleNamespace(
            init=AsyncMock(), close=AsyncMock(), list_models=lambda: [second],
            generate_content=AsyncMock(return_value=SimpleNamespace(text="answer")),
        )
        with patch.object(core_engine, "GeminiClient", return_value=other_client):
            models = await self.engine.refresh_available_models()
            self.assertEqual([model["id"] for model in models], ["first", "other"])
            await self.engine.send_message("question", model="other")
        self.assertIs(other_client.generate_content.call_args.kwargs["model"], second)

    async def test_diagnostics_use_the_selected_account_without_switching_the_active_one(self):
        self.attach_fake()
        name = await self.engine.create_account("second")
        profile = core_engine.profile_path(name)
        (profile / "cookies.json").write_text('{"__Secure-1PSID": "mock"}', encoding="utf-8")
        other = SimpleNamespace(
            init=AsyncMock(), close=AsyncMock(),
            generate_content=AsyncMock(return_value=SimpleNamespace(text="answer")),
        )
        self.engine.conversation_history.append(("User", "existing chat"))
        with patch.object(core_engine, "GeminiClient", return_value=other):
            reply, _ = await self.engine.test_account(name, "hello")
        other.generate_content.assert_awaited_once_with("hello", temporary=True)
        other.close.assert_awaited_once()
        self.assertEqual(reply, "answer")
        self.assertIs(self.engine.client, self.fake)
        self.assertEqual(self.engine.active_account, "test")
        self.assertEqual(list(self.engine.conversation_history), [("User", "existing chat")])
        self.assertEqual(self.engine.get_recent_logs()[0]["account"], name)

    async def test_closing_generator_releases_lock_and_client_stream(self):
        self.attach_fake()
        async with aclosing(self.engine.stream_message("test", None)) as stream:
            self.assertEqual(await anext(stream), "پاسخ ")
        self.assertTrue(self.fake.stream_closed)
        self.assertFalse(self.engine.lock.locked())
        self.assertEqual(self.engine.get_metrics()["failed_requests"], 1)

    async def test_cancel_sign_in_closes_edge_and_removes_new_profile(self):
        name = await self.engine.create_account("")
        started = asyncio.Event()
        closed = asyncio.Event()

        async def snapshot():
            started.set()
            await asyncio.Event().wait()

        @asynccontextmanager
        async def local_browser(profile):
            self.assertEqual(profile.name, name)
            try:
                yield SimpleNamespace(open=AsyncMock(), snapshot=snapshot)
            finally:
                closed.set()

        with patch.object(core_engine, "login_browser", local_browser):
            login = asyncio.create_task(self.engine.launch_account_login(name))
            await asyncio.wait_for(started.wait(), 2)
            await self.engine.cancel_login(name)
            with self.assertRaises(core_engine.EngineError) as caught:
                await login
        self.assertEqual(caught.exception.code, "login_cancelled")
        self.assertTrue(closed.is_set())
        self.assertIsNone(self.engine.login_account)
        await self.engine.discard_unconnected_account(name)
        self.assertEqual(self.engine.list_accounts(), [])

    async def test_generated_profile_names_are_unique(self):
        self.assertEqual(await self.engine.create_account(""), "حساب گوگل")
        self.assertEqual(await self.engine.create_account(" "), "حساب گوگل 2")


class DesktopStreamTests(IsolatedData, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.attach_fake()
        self.loop = asyncio.new_event_loop()
        started = threading.Event()
        self.loop.call_soon(started.set)
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()
        self.assertTrue(started.wait(2), "server event loop did not start")

        loop_patch = patch.object(proxy_service, "SERVER_LOOP", self.loop)
        loop_patch.start()
        self.addCleanup(loop_patch.stop)
        self.addCleanup(self.stop_loop)

        server = SimpleNamespace(config=SimpleNamespace(host="127.0.0.1", port=8050))
        self.bridge = desktop_app.AppApiBridge(server, SimpleNamespace())
        self.bridge.engine = self.engine

    def stop_loop(self):
        if self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.loop_thread.join(timeout=2)
        if not self.loop.is_closed():
            self.loop.close()

    def read_until(self, stream_id, event_type, timeout=3):
        events = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            batch = self.bridge.read_chat_stream(stream_id)
            self.assertFalse(batch["missing"])
            events.extend(batch["events"])
            if any(event["type"] == event_type for event in events):
                return events
            time.sleep(0.005)
        self.fail(f"chat stream did not produce {event_type!r}")

    def test_start_read_deltas_done_and_cleanup(self):
        started = self.bridge.start_chat_stream("hello", True)
        self.assertTrue(started["success"])
        stream_id = started["stream_id"]

        events = self.read_until(stream_id, "done")
        self.assertEqual(
            [event["text"] for event in events if event["type"] == "delta"],
            ["پاسخ ", "آزمایشی"],
        )
        self.assertEqual(events[-1], {"type": "done", "success": True, "cancelled": False})
        self.assertTrue(self.bridge.finish_chat_stream(stream_id))
        self.assertTrue(self.bridge.read_chat_stream(stream_id)["missing"])

    def test_settings_selection_reaches_the_desktop_gemini_stream_by_id(self):
        neon = model_variant("neon-test-id", "Gemini Neon")
        carbon = model_variant("carbon-test-id", "Gemini Carbon")
        self.fake.list_models = lambda: [neon, carbon]
        self.assertEqual({row["id"] for row in self.bridge.get_available_models()},
                         {"neon-test-id", "carbon-test-id"})
        for variant in (neon, carbon):
            with self.subTest(model=variant.model_id):
                self.assertTrue(self.bridge.save_config_key("model", variant.model_id)["success"])
                start = self.bridge.start_chat_stream("Which model?", True)
                events = self.read_until(start["stream_id"], "done")
                self.assertTrue(events[-1]["success"])
                sent = self.fake.calls[-1][1]["model"]
                self.assertIs(sent, variant)
                self.assertEqual(json.loads(sent.model_header[MODEL_HEADER_KEY])[4], variant.model_id)
                self.assertTrue(self.bridge.finish_chat_stream(start["stream_id"]))

    def test_stream_errors_are_reported_and_cleaned_up(self):
        async def failed_stream(prompt, model, *, chat=False):
            raise core_engine.EngineError("simulated stream failure", 502, "upstream_error")
            yield "unreachable"

        self.bridge.engine.stream_message = failed_stream
        started = self.bridge.start_chat_stream("hello", True)
        self.assertTrue(started["success"])
        stream_id = started["stream_id"]

        events = self.read_until(stream_id, "done")
        self.assertEqual(events[0], {
            "type": "error", "message": "simulated stream failure", "code": "upstream_error",
        })
        self.assertEqual(events[-1], {"type": "done", "success": False, "cancelled": False})
        self.assertTrue(self.bridge.finish_chat_stream(stream_id))

    def test_cancel_closes_stream_and_releases_engine_lock(self):
        class HangingGemini(FakeGemini):
            async def generate_content_stream(self, prompt, **options):
                self.calls.append((prompt, options))
                try:
                    yield SimpleNamespace(text_delta="بخشی از پاسخ")
                    await asyncio.Future()
                finally:
                    self.stream_closed = True

        self.fake = HangingGemini()
        self.engine.client = self.fake
        started = self.bridge.start_chat_stream("hello", True)
        self.assertTrue(started["success"])
        stream_id = started["stream_id"]

        events = self.read_until(stream_id, "delta")
        self.assertEqual(events[0], {"type": "delta", "text": "بخشی از پاسخ"})
        self.assertTrue(self.bridge.cancel_chat_stream(stream_id))
        events.extend(self.read_until(stream_id, "done"))
        self.assertEqual(events[-1], {"type": "done", "success": False, "cancelled": True})
        self.assertTrue(self.fake.stream_closed)
        self.assertFalse(self.engine.lock.locked())
        self.assertTrue(self.bridge.finish_chat_stream(stream_id))


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_installed_edge_with_an_isolated_profile(self):
        context = SimpleNamespace(close=AsyncMock(), add_init_script=AsyncMock())
        launch = AsyncMock(return_value=context)

        @asynccontextmanager
        async def playwright():
            yield SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))

        with patch("browser_login.async_playwright", playwright):
            async with login_browser(Path("profile"), headless=True):
                context.close.assert_not_awaited()
        launch.assert_awaited_once_with(
            Path("profile") / "edge",
            channel="msedge", chromium_sandbox=True, headless=True, timeout=15_000,
            ignore_default_args=["--enable-automation"], args=["--disable-blink-features=AutomationControlled"],
        )
        context.close.assert_awaited_once()

    async def test_reads_only_a_single_google_account_email(self):
        controls = SimpleNamespace(first=SimpleNamespace(wait_for=AsyncMock()), evaluate_all=AsyncMock())
        page = SimpleNamespace(url="https://gemini.google.com/app", is_closed=lambda: False, locator=lambda _: controls)
        session = EdgeSession(SimpleNamespace(pages=[page]))
        controls.evaluate_all.return_value = ["Compte Google : Exemple (first_last@example.com)", None]
        self.assertEqual(await session.account_email(), "first_last@example.com")
        controls.evaluate_all.return_value += ["another@example.com"]
        self.assertEqual(await session.account_email(), "")

    async def test_recognizes_security_message_only_on_google_accounts(self):
        visible = AsyncMock(return_value=True)
        page = SimpleNamespace(
            url="https://accounts.google.com/signin",
            is_closed=lambda: False,
            get_by_text=lambda text: SimpleNamespace(first=SimpleNamespace(is_visible=visible)),
        )
        cookie_lookup = AsyncMock()
        session = EdgeSession(SimpleNamespace(pages=[page], cookies=cookie_lookup))
        self.assertTrue((await session.snapshot()).blocked)
        page.url = "https://example.invalid/signin"
        self.assertFalse((await session.snapshot()).blocked)
        visible.assert_awaited_once()
        cookie_lookup.assert_not_awaited()

    async def test_failed_edge_launch_has_a_clear_error(self):
        launch = AsyncMock(side_effect=PlaywrightError("missing Edge"))

        @asynccontextmanager
        async def playwright():
            yield SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))

        with patch("browser_login.async_playwright", playwright):
            with self.assertRaisesRegex(BrowserUnavailable, "Microsoft Edge"):
                async with login_browser(Path("profile")):
                    self.fail("The browser is unavailable")


class ProxyTests(IsolatedData, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.attach_fake()
        patcher = patch.object(proxy_service, "engine", self.engine)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(proxy_service.app, base_url="http://127.0.0.1")

    def test_completion_receives_request_history_and_selected_model(self):
        result = self.client.post("/v1/chat/completions", json={
            "model": "gemini-2.5-flash",
            "messages": [
                {"role": "system", "content": "brief"},
                {"role": "user", "content": "my first question"},
                {"role": "assistant", "content": "first answer"},
                {"role": "user", "content": [{"type": "text", "text": "my reply"}]},
            ],
        })
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["choices"][0]["message"]["content"], "پاسخ آزمایشی")
        prompt, options = self.fake.calls[0]
        self.assertTrue(all(part in prompt for part in ("brief", "first question", "first answer", "my reply")))
        self.assertEqual(options["model"], proxy_service.Model.BASIC_FLASH)
        transcript = list(self.engine.chat_transcript)
        self.assertEqual([message["content"] for message in transcript], ["my reply", "پاسخ آزمایشی"])
        self.assertTrue(all(message["source"] == "api" for message in transcript))
        self.assertTrue(all(message["endpoint"] == "/v1/chat/completions" for message in transcript))
        self.assertEqual(list(self.engine.conversation_history), [])

    def test_image_generation_returns_openai_compatible_base64(self):
        payload = b"\x89PNG\r\n\x1a\nimage-bytes"
        with patch.object(
            self.engine,
            "generate_image",
            new=AsyncMock(return_value=("A small red square", [{"bytes": payload, "mime_type": "image/png"}])),
        ) as generate:
            result = self.client.post("/v1/images/generations", json={
                "model": "gemini-web-image",
                "prompt": "Draw a small red square",
                "n": 1,
                "response_format": "b64_json",
            })
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(base64.b64decode(result.json()["data"][0]["b64_json"]), payload)
        generate.assert_awaited_once_with("Draw a small red square", model=proxy_service.Model.UNSPECIFIED)

    def test_api_default_override_and_explicit_auto_use_the_right_model(self):
        neon = model_variant("neon-test-id", "Gemini Neon")
        carbon = model_variant("carbon-test-id", "Gemini Carbon")
        self.fake.list_models = lambda: [neon, carbon]
        app_settings.update_config({"model": neon.model_id})
        base = {"messages": [{"role": "user", "content": "Hello"}]}
        cases = [
            ("/v1/chat/completions", {}, neon.model_id, neon),
            ("/v1/chat/completions", {"model": carbon.model_id}, carbon.model_id, carbon),
            ("/v1/chat/completions", {"model": "auto"}, "auto", proxy_service.Model.UNSPECIFIED),
            ("/v1/messages", {"model": "claude-compatibility"}, neon.model_id, neon),
        ]
        for path, extra, expected_id, expected_model in cases:
            with self.subTest(path=path, extra=extra):
                response = self.client.post(path, json=base | extra)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["model"], expected_id)
                self.assertIs(self.fake.calls[-1][1]["model"], expected_model)

        previous_count = len(self.fake.calls)
        self.fake.list_models = lambda: [carbon]
        unavailable = self.client.post("/v1/chat/completions", json=base)
        self.assertEqual(unavailable.status_code, 404, unavailable.text)
        self.assertEqual(unavailable.json()["error"]["code"], "model_not_found")
        self.assertEqual(len(self.fake.calls), previous_count)

    def test_openai_real_stream_and_usage(self):
        result = self.client.post("/v1/chat/completions", json={
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True, "stream_options": {"include_usage": True},
        })
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.headers["content-type"].startswith("text/event-stream"))
        events = [line.removeprefix("data: ") for line in result.text.splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        self.assertEqual(json.loads(events[1])["choices"][0]["delta"]["content"], "پاسخ ")
        self.assertEqual(json.loads(events[2])["choices"][0]["delta"]["content"], "آزمایشی")
        usage = json.loads(events[-2])["usage"]
        self.assertGreater(usage["completion_tokens"], 0)
        point, = usage_stats.get_usage("all")
        self.assertEqual(point["tokens"], usage["total_tokens"])
        self.assertEqual(point["input_tokens"], usage["prompt_tokens"])
        self.assertEqual(point["output_tokens"], usage["completion_tokens"])
        self.assertEqual(point["characters"], len("helloپاسخ آزمایشی"))
        self.assertEqual(point["words"], 3)
        transcript = list(self.engine.chat_transcript)
        self.assertEqual([message["content"] for message in transcript], ["hello", "پاسخ آزمایشی"])
        self.assertTrue(all(message["endpoint"] == "/v1/chat/completions" for message in transcript))

    def test_custom_api_key_authenticates_both_api_protocols(self):
        app_settings.update_config({"api_key": "private-local-key", "host": "localhost"})
        self.assertEqual(self.client.get("/v1/models").status_code, 401)
        self.assertEqual(self.client.get("/v1/models", headers={"Authorization": "Bearer wrong"}).status_code, 401)
        self.assertEqual(self.client.get("/v1/models", headers={"Authorization": "Bearer private-local-key"}).status_code, 200)
        self.assertEqual(self.client.post("/v1/messages", json={"messages": [{"role": "user", "content": "hello"}]}, headers={"x-api-key": "private-local-key"}).status_code, 200)

    def test_anthropic_stream_and_count_tokens(self):
        body = {"model": "claude-3-7-sonnet", "system": "brief",
                "messages": [{"role": "user", "content": "hello"}]}
        result = self.client.post("/v1/messages", json=body | {"stream": True})
        self.assertEqual(result.status_code, 200)
        self.assertIn("event: message_stop", result.text)
        self.assertIn("event: content_block_delta", result.text)
        result = self.client.post("/v1/messages/count_tokens", json=body)
        self.assertGreater(result.json()["input_tokens"], 0)
        transcript = list(self.engine.chat_transcript)
        self.assertEqual([message["content"] for message in transcript], ["hello", "پاسخ آزمایشی"])
        self.assertTrue(all(message["endpoint"] == "/v1/messages" for message in transcript))

    def test_rejects_malformed_and_unsupported_input(self):
        path = "/v1/chat/completions"
        for body in ([], {"messages": []}, {"messages": [{"role": "user", "content": []}]}):
            self.assertEqual(self.client.post(path, json=body).status_code, 400)
        self.assertEqual(self.client.post(path, content=b"x" * (2 * 1024 * 1024 + 1)).status_code, 413)
        self.assertEqual(self.client.post(path, headers={"Origin": "https://example.invalid"}, json={}).status_code, 403)
        self.assertEqual(self.client.get("/", headers={"Host": "example.invalid"}).status_code, 400)
        self.assertNotIn("account", self.client.get("/").json())

    @staticmethod
    def opencode_write_tool():
        return {"type": "function", "function": {"name": "write", "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        }}}

    def test_opencode_v2_accepts_one_explicit_fenced_call_and_v1_path_name(self):
        tools, _ = proxy_service.openai_tools({"tools": [self.opencode_write_tool()]})
        raw = "I will write the file.\n" + "```json\n" + json.dumps({
            "tool_calls": [{"name": "write", "arguments": {"filePath": "test.txt", "content": "ok"}}]
        }) + "\n```"
        call, = proxy_service.parse_tool_reply(raw, tools)
        self.assertEqual(json.loads(call["function"]["arguments"]), {"path": "test.txt", "content": "ok"})
        self.assertIsNone(proxy_service.parse_tool_reply(raw + "\n\n" + raw, tools))

    def test_opencode_repairs_an_unknown_tool_once_before_streaming_a_valid_call(self):
        bad = '{"tool_calls":[{"name":"imaginary","arguments":{}}]}'
        good = '{"tool_calls":[{"name":"write","arguments":{"path":"test.txt","content":"ok"}}]}'
        self.fake.generate_content = AsyncMock(side_effect=[SimpleNamespace(text=bad), SimpleNamespace(text=good)])
        result = self.client.post("/v1/chat/completions", json={
            "messages": [{"role": "user", "content": "Write test.txt"}],
            "tools": [self.opencode_write_tool()], "stream": True,
        })
        self.assertEqual(result.status_code, 200, result.text)
        self.assertIn('"finish_reason": "tool_calls"', result.text)
        self.assertNotIn("imaginary", result.text)
        self.assertEqual(self.fake.generate_content.await_count, 2)
        self.assertIn("Reissue one valid call", self.fake.generate_content.await_args.args[0])

    def test_long_opencode_session_sends_only_the_delta_and_enforces_fresh_limits(self):
        self.fake.start_chat = lambda **options: object()
        body = {"model": "gemini-web", "prompt_cache_key": "private-offline-test"}
        first = {"role": "user", "content": "long first plan " + "x" * 620}
        second = {"role": "user", "content": "continuation " + "y" * 520}
        with patch.object(proxy_service, "OPENAI_SESSION_HISTORY", OrderedDict()), patch.object(proxy_service, "MAX_PROMPT_CHARS", 1000):
            result = self.client.post("/v1/chat/completions", json=body | {"messages": [first]})
            self.assertEqual(result.status_code, 200, result.text)
            initial_chat = self.fake.calls[-1][1]["chat"]
            history = [first, {"role": "assistant", "content": "previous answer"}, second]
            result = self.client.post("/v1/chat/completions", json=body | {"messages": history})
            self.assertEqual(result.status_code, 200, result.text)
            prompt, options = self.fake.calls[-1]
            self.assertNotIn("long first plan", prompt)
            self.assertIn("continuation", prompt)
            self.assertIs(options["chat"], initial_chat)
            result = self.client.post("/v1/chat/completions", json=body | {"messages": [second]})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertIsNot(self.fake.calls[-1][1]["chat"], initial_chat)
            result = self.client.post("/v1/chat/completions", json={"messages": history})
            self.assertEqual(result.status_code, 413, result.text)

    def test_openai_request_with_tool_catalog_gets_text_reply(self):
        result = self.client.post("/v1/chat/completions", json={
            "messages": [{"role": "user", "content": "Say hello"}],
            "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
        })
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["choices"][0]["message"]["content"], "پاسخ آزمایشی")

    def test_no_session_returns_protocol_error(self):
        self.engine.client = None
        self.engine.active_account = ""
        result = self.client.post("/v1/messages", json={
            "messages": [{"role": "user", "content": "hello"}]
        })
        self.assertEqual(result.status_code, 401)
        self.assertEqual(result.json()["error"]["type"], "authentication_error")


class IntegrationTests(IsolatedData, unittest.TestCase):
    def test_opencode_opener_uses_default_handler_for_exact_config_file(self):
        path = integrations.IntegrationsManager.get_opencode_path()
        path.parent.mkdir(parents=True)
        path.write_text("{}", encoding="utf-8")
        with patch.object(integrations.os, "startfile", create=True) as open_file:
            success, _ = integrations.IntegrationsManager.open_opencode_config()
        self.assertTrue(success)
        open_file.assert_called_once_with(str(path))

    def test_opencode_opener_requires_an_existing_config_file(self):
        success, message = integrations.IntegrationsManager.open_opencode_config()
        self.assertFalse(success)
        self.assertIn("پیکربندی خودکار", message)

    def test_preserves_other_config_and_original_jsonc(self):
        path = integrations.IntegrationsManager.get_opencode_path()
        path.parent.mkdir(parents=True)
        original = b'{"note":"https://example.invalid/,}",// keep this\n"provider": {"other": {}},}'
        path.write_bytes(original)
        self.assertTrue(integrations.IntegrationsManager.install_to_opencode(9161)[0])
        config = json.loads(path.read_text())
        self.assertEqual(config["note"], "https://example.invalid/,}")
        self.assertIn("other", config["provider"])
        self.assertIn("9161", config["provider"]["gemini-web-pro"]["options"]["baseURL"])
        self.assertEqual(config["model"], "gemini-web-pro/gemini-web")
        image_model = config["providers"]["gemini-web-pro"]["models"]["gemini-web-image"]
        self.assertEqual(image_model["type"], "image")
        self.assertEqual(image_model["modelID"], "gemini-web-image")
        self.assertEqual(path.with_suffix(".jsonc.gemini-web-pro.bak").read_bytes(), original)
        self.assertTrue(integrations.IntegrationsManager.uninstall_from_opencode()[0])
        removed = json.loads(path.read_text())
        self.assertEqual(removed["provider"], {"other": {}})
        self.assertNotIn("model", removed)

    def test_opencode_auto_config_preserves_an_existing_default_model(self):
        path = integrations.IntegrationsManager.get_opencode_path()
        path.parent.mkdir(parents=True)
        path.write_text('{"model":"other/model"}', encoding="utf-8")
        self.assertTrue(integrations.IntegrationsManager.install_to_opencode()[0])
        self.assertEqual(json.loads(path.read_text())["model"], "other/model")

    def test_never_overwrites_invalid_jsonc(self):
        path = integrations.IntegrationsManager.get_opencode_path()
        path.parent.mkdir(parents=True)
        path.write_text("{bad file", encoding="utf-8")
        self.assertFalse(integrations.IntegrationsManager.install_to_opencode()[0])
        self.assertEqual(path.read_text(), "{bad file")


if __name__ == "__main__":
    unittest.main()

