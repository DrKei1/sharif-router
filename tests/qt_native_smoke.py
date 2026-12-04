"""Linux smoke test: run the actual Desktop → Qt → JavaScript → Python bridge."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_webview(endpoint, process):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with urlopen(endpoint + "/json/list", timeout=0.5) as response:
                if any("index.html" in item["url"] for item in json.load(response)):
                    return
        except (OSError, URLError):
            pass
        time.sleep(0.2)
    raise RuntimeError("The native Qt window did not load.")


def main():
    with tempfile.TemporaryDirectory() as data:
        port = free_port()
        api_port = free_port()
        while api_port == port:
            api_port = free_port()
        Path(data, "app_config.json").write_text(
            json.dumps({"port": api_port}), encoding="utf-8"
        )
        endpoint = f"http://127.0.0.1:{port}"
        env = os.environ | {
            "GEMINI_WEB_PRO_DATA_DIR": data,
            "QTWEBENGINE_REMOTE_DEBUGGING": f"127.0.0.1:{port}",
            "QT_QPA_PLATFORM": os.getenv("QT_QPA_PLATFORM", "offscreen"),
        }
        process = subprocess.Popen(
            [sys.executable, "desktop_app.py"], cwd=ROOT, env=env
        )
        try:
            wait_for_webview(endpoint, process)
            with sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(endpoint, no_defaults=True)
                page = next(page for page in browser.contexts[0].pages if "index.html" in page.url)
                expect(page.locator("#dashboard")).to_be_visible()
                expect(page.locator("#connection-message")).to_have_text("هیچ حساب Google وصل نیست.")
                assert page.evaluate("""async () => {
                    const api = window.pywebview.api;
                    const [config, status] = await Promise.all([api.get_config(), api.get_status()]);
                    return config.language === 'fa' && status.online === true;
                }"""), "Distinct bridge methods must both return their values."
                # Test inside a timer, after the debugger evaluation itself ends.
                page.evaluate("""() => setTimeout(() => {
                    try { eval('1'); window.qaCspRejectsEval = false; }
                    catch (error) { window.qaCspRejectsEval = error instanceof EvalError; }
                }, 25)""")
                for _ in range(30):
                    if page.evaluate("() => typeof window.qaCspRejectsEval === 'boolean'"):
                        break
                    time.sleep(0.1)
                assert page.evaluate("window.qaCspRejectsEval"), "CSP must continue to reject eval."
                page.locator("#connection-action").click()
                expect(page.locator("#login-dialog")).to_be_visible()
                browser.close()
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    print("Actual Qt window, Python bridge, and strict CSP verified.")


if __name__ == "__main__":
    main()
