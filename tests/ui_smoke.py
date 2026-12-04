"""Exercise the desktop UI with a simulated Google session and real browser rendering."""

from pathlib import Path

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "ui" / "index.html"
WINDSCRIBE = "https://github.com/Windscribe/Desktop-App/releases/latest"
TEAM_SITE = "https://sharifteam.ir/"
BRIDGE = r"""
const config = {
  language: "fa", theme: "light", port: 8163, host: "127.0.0.1", api_key: "local",
  model: "UNSPECIFIED", history_context_depth: 4, fallback_enabled: false, show_console: false,
};
window.qa = {
  account: "", email: "first_last@example.com", mode: "wait", attempts: [], names: [], discarded: [],
  restoring: true, offline: false, chatTranscript: [],
};
Object.defineProperty(navigator, "clipboard", {value: {writeText: async text => { qa.clipboard = text; }}});
window.pywebview = {api: {
  get_config: async () => ({...config}),
  get_status: async () => ({
    online: !qa.offline, starting: false, restoring_session: qa.restoring, host: config.host, port: 8163, latency: 0,
    active_account: qa.account, active_account_email: qa.account ? qa.email : "",
    metrics: {uptime: "00:00:10", is_connected: !!qa.account},
  }),
  save_config_key: async (key, value) => (config[key] = value, {success: true}),
  save_all_settings: async settings => (
    Object.assign(config, settings),
    {success: true, message: "Saved", restart_required: config.port !== 8163}
  ),
  get_available_models: async () => [{id: "gemini-one", label: "Gemini One"}],
  refresh_available_models: async () => ({success: true, value: [{id: "gemini-one", label: "Gemini One"}, {id: "gemini-two", label: "Gemini Two"}]}),
  create_account: async name => (
    qa.names.push(name), {success: true, value: name || "حساب گوگل"}
  ),
  launch_browser_login: async name => {
    qa.attempts.push(name);
    if (qa.mode === "wait") return await new Promise(resolve => { qa.finish = resolve; });
    if (qa.mode === "blocked") return {success: false, code: "google_sign_in_blocked", message: "گوگل ورود را مسدود کرد."};
    if (qa.mode === "fail") return {success: false, code: "browser_unavailable", message: "Microsoft Edge did not open"};
    qa.account = name;
    return {success: true};
  },
  cancel_browser_login: async () => {
    qa.finish?.({success: false, code: "login_cancelled"});
    return {success: true};
  },
  discard_unconnected_account: async name => (qa.discarded.push(name), {success: true}),
  list_accounts: async () => [
    {name: qa.account || "<profile>", email: qa.email, connected: true, has_auth: true},
    ...(qa.extraAccount ? [{name: "second", email: "second@example.com", connected: false, has_auth: true}] : []),
  ],
  test_account: async (name, prompt) => (
    (qa.tests ||= []).push([name, prompt]), name === "second"
      ? {success: false, message: "Sign-in required"}
      : {success: true, value: [prompt, 0.21]}
  ),
  clear_chat_history: async () => ({success: true}),
  get_chat_transcript: async () => ({success: true, value: [...qa.chatTranscript]}),
  clear_chat_transcript: async () => (qa.chatTranscript = [], {success: true, message: "History cleared"}),
  get_integrations_info: async () => ({
    opencode: {path: "opencode.jsonc", status: {configured: false}},
    claude_code: {env_powershell: "claude"},
    openai_compatible: {base_url: "http://127.0.0.1:8163/v1", api_key: config.api_key, model: config.model === "UNSPECIFIED" ? "gemini-web" : config.model},
    anthropic_compatible: {messages_endpoint: "http://127.0.0.1:8163/v1/messages"},
  }),
  install_opencode: async () => ({success: true, message: "Configured"}),
  open_opencode_config: async () => (qa.openedConfig = true, {success: true, message: "Opened"}),
  get_usage: async period => {
    const points = period === "day"
      ? [{label: 14, tokens: 19, input_tokens: 7, output_tokens: 12, characters: 54, input_characters: 20, output_characters: 34, words: 8, input_words: 3, output_words: 5}]
      : [{label: "2026-12-01", tokens: 20, input_tokens: 0, output_tokens: 0, characters: 61, words: 9},
         {label: "2026-12-02", tokens: 30, input_tokens: 11, output_tokens: 19, characters: 81, input_characters: 30, output_characters: 51, words: 12, input_words: 5, output_words: 7}];
    if (qa.usageCleared) {
      for (const metric of ["tokens", "characters", "words", "input_tokens", "output_tokens", "input_characters", "output_characters", "input_words", "output_words"]) {
        for (const point of points) point[metric] = 0;
      }
    }
    return points;
  },
  clear_usage: async () => (qa.usageCleared = true),
  start_chat_stream: async prompt => (
    qa.chatTranscript = [
      {role: "user", content: prompt, timestamp: "2026-12-04T10:00:00+03:30"},
      {role: "assistant", content: `partial: ${prompt}`, timestamp: "2026-12-04T10:00:00+03:30"},
    ],
    qa.chatStream = [
      {type: "delta", text: "partial: "},
      {type: "delta", text: prompt},
      {type: "done", success: true, cancelled: false},
    ],
    {success: true, stream_id: "chat-smoke"}
  ),
  read_chat_stream: async () => {
    if (qa.chatStream.length === 2) await new Promise(resolve => setTimeout(resolve, 120));
    return {events: qa.chatStream.splice(0, 1), missing: false};
  },
  cancel_chat_stream: async () => true,
  finish_chat_stream: async () => true,
  get_logs: async () => [{account: "<account>", user: "<hello>", success: true}],
}};
"""


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge")
        page = browser.new_page(viewport={"width": 1080, "height": 720})
        page.set_default_timeout(6000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script(BRIDGE)
        page.goto(UI.as_uri())

        expect(page.locator("#app-logo")).to_be_visible()
        assert page.locator("#app-logo").evaluate("img => img.complete && img.naturalWidth === 512 && img.naturalHeight === 512")
        expect(page.locator("#dashboard")).to_be_visible()
        expect(page.locator(".usage-card")).to_be_visible()
        expect(page.locator("#connection-message")).to_contain_text("در حال بررسی اتصال حساب‌های Google")
        expect(page.locator("#connection-spinner")).to_be_visible()
        expect(page.locator("#chat-view")).to_be_hidden()
        expect(page.locator("#accounts-nav")).to_be_hidden()
        expect(page.locator("#history-nav")).to_have_count(0)
        expect(page.locator("#view-settings")).to_be_hidden()
        expect(page.locator("[data-view=diagnostics]")).to_be_hidden()
        page.evaluate("qa.restoring = false; refreshStatus()")
        expect(page.locator("#connection-message")).to_have_text("هیچ حساب Google وصل نیست.")
        expect(page.locator("#connection-action")).to_have_text("افزودن حساب")
        assert page.locator(".sidebar").bounding_box()["x"] > 800
        assert page.evaluate("""async () => {
          const [font] = await document.fonts.load('24px "Material Symbols Outlined"');
          const canvas = document.createElement('canvas').getContext('2d');
          canvas.font = '24px "Material Symbols Outlined"';
          return font?.status === 'loaded' && canvas.measureText('person_add').width === 24;
        }""")

        page.locator("#connection-action").click()
        expect(page.locator("#login-dialog select")).to_have_count(0)
        expect(page.locator("#login-description")).to_have_text(
            "صفحهٔ Gemini در مرورگر باز می‌شود. با حساب گوگل خود وارد شوید تا حسابتان به‌طور خودکار به برنامه اضافه شود.",
            use_inner_text=True,
        )
        expect(page.locator("#login-vpn-note")).to_have_text(
            "پیش از ادامه، به یک VPN با تونل کل سیستم وصل شوید. برای این کار می‌توانید از نسخهٔ دسکتاپ Windscribe استفاده کنید."
        )
        download = page.get_by_role("link", name="نسخهٔ دسکتاپ Windscribe")
        expect(download).to_have_attribute("href", WINDSCRIBE)
        expect(download).to_have_css("color", "rgb(17, 85, 181)")
        page.context.route(WINDSCRIBE, lambda route: route.fulfill(body="Windscribe"))
        with page.expect_popup() as download_tab:
            download.click()
        expect(download_tab.value).to_have_url(WINDSCRIBE)
        download_tab.value.close()
        expect(page.locator("#login-dialog")).to_be_visible()
        expect(page.locator("#start-login")).to_have_text("ادامه")
        expect(page.locator("#login-dialog input")).to_have_count(0)

        page.locator("#start-login").click()
        expect(page.locator("#login-progress-text")).to_contain_text("در پنجرهٔ مرورگر")
        page.wait_for_function("qa.attempts.length === 1")
        page.locator("#cancel-login").click()
        expect(page.locator("#login-dialog")).to_be_hidden()
        assert page.evaluate("qa.names[0]") == ""
        assert page.evaluate("qa.discarded.length") == 1

        page.evaluate("qa.mode = 'blocked'")
        page.locator("#connection-action").click()
        page.locator("#start-login").click()
        expect(page.locator("#login-error")).to_have_text("گوگل ورود را مسدود کرد.")
        expect(page.locator("#start-login")).to_be_hidden()
        page.locator("#cancel-login").click()
        expect(page.locator("#login-dialog")).to_be_hidden()

        page.evaluate("qa.mode = 'fail'")
        page.locator("#connection-action").click()
        page.locator("#start-login").click()
        expect(page.locator("#login-error")).to_have_text("دسترسی به پنجرهٔ ورود ممکن نشد. دوباره تلاش کنید.")
        expect(page.locator("#start-login")).to_have_text("تلاش دوباره")

        page.evaluate("qa.mode = 'success'")
        page.locator("#start-login").click()
        expect(page.locator("#login-dialog")).to_be_hidden()
        expect(page.locator("#dashboard")).to_be_visible()
        expect(page.locator("#connection-message")).to_contain_text("حساب Google وصل است")
        expect(page.locator("#connection-action")).to_be_hidden()
        page.evaluate("qa.offline = true; refreshStatus()")
        expect(page.locator("#connection-message")).to_contain_text("سرویس برنامه در دسترس نیست")
        expect(page.locator("#connection-action")).to_have_text("تلاش دوباره")
        expect(page.locator(".usage-card")).to_be_visible()
        expect(page.locator("#api-status")).to_have_text("در دسترس نیست")
        page.evaluate("qa.offline = false; refreshStatus()")
        expect(page.locator("#connection-message")).to_contain_text("حساب Google وصل است")
        expect(page.locator("#dashboard-account")).to_have_text("first_last@example.com")
        expect(page.locator("#dashboard-api-url")).to_have_text("http://127.0.0.1:8163/v1")
        expect(page.locator("#dashboard-api-key")).to_have_text("local")
        expect(page.locator("#usage-total")).to_have_text("۵۰")
        expect(page.locator("#usage-direction")).to_have_text("(مجموع ورودی و خروجی)")
        expect(page.locator(".usage-card")).to_have_attribute("aria-labelledby", "usage-title")
        api = page.locator(".dashboard-api").bounding_box()
        clients = page.locator(".dashboard-clients").bounding_box()
        assert api["x"] > clients["x"] and api["y"] == clients["y"] and api["width"] > clients["width"]
        expect(page.locator("#usage-input")).to_be_checked()
        expect(page.locator("#usage-output")).to_be_checked()
        assert page.locator(".usage-toggles").bounding_box()["x"] < page.locator("#usage-metric").bounding_box()["x"]
        page.locator("#usage-output").uncheck()
        expect(page.locator("#usage-total")).to_have_text("۱۱")
        expect(page.locator("#usage-feedback")).to_contain_text("آمار قدیمی‌تر")
        page.locator("#usage-metric").select_option("characters")
        expect(page.locator("#usage-total")).to_have_text("۳۰")
        page.locator("#usage-input").uncheck()
        expect(page.locator("#usage-feedback")).to_have_text("ورودی یا خروجی را انتخاب کنید.")
        page.locator("#usage-output").check()
        expect(page.locator("#usage-total")).to_have_text("۵۱")
        page.locator("#usage-metric").select_option("tokens")
        expect(page.locator("#usage-total")).to_have_text("۱۹")
        page.locator("#usage-metric").select_option("words")
        expect(page.locator("#usage-total")).to_have_text("۷")
        page.locator("#usage-input").check()
        expect(page.locator("#usage-total")).to_have_text("۲۱")
        page.locator("#usage-period").select_option("day")
        expect(page.locator("#usage-total")).to_have_text("۸")
        page.locator("#usage-columns button").click()
        expect(page.locator("#usage-point")).to_contain_text("۸ کلمه")
        page.locator("#usage-metric").select_option("tokens")
        expect(page.locator("#usage-total")).to_have_text("۱۹")
        menu = page.locator("#usage-menu summary")
        assert menu.bounding_box()["x"] == page.locator(".usage-card .view-header").bounding_box()["x"]
        expect(menu.locator("[aria-hidden=true]")).to_have_text("⋮")
        expect(page.get_by_text("حالت نمایش", exact=True)).to_have_count(0)
        clear = page.locator("#clear-usage")
        expect(clear).to_be_hidden()
        menu.click()
        page.once("dialog", lambda dialog: dialog.dismiss())
        clear.click()
        expect(page.locator("#usage-total")).to_have_text("۱۹")
        menu.click()
        page.once("dialog", lambda dialog: dialog.accept())
        clear.click()
        expect(page.locator("#usage-total")).to_have_text("۰")
        page.locator("#usage-metric").select_option("words")
        expect(page.locator("#usage-total")).to_have_text("۰")
        page.get_by_role("button", name="کپی آدرس").click()
        expect(page.locator("#toasts")).to_have_text("کپی شد")
        assert page.evaluate("qa.clipboard") == "http://127.0.0.1:8163/v1"
        page.get_by_role("button", name="کپی کلید").click()
        page.wait_for_function("qa.clipboard === 'local'")
        expect(page.locator("#chat-view")).to_be_hidden()
        expect(page.locator("#accounts-nav")).to_be_visible()
        assert page.evaluate("qa.attempts.at(-1)") == "حساب گوگل"
        assert page.evaluate("qa.names.length") == 3, "Retry should reuse the generated profile"

        page.get_by_role("button", name="ChatGPT", exact=True).click()
        expect(page.locator("#client-chatgpt")).to_be_focused()
        expect(page.locator("[data-view=integrations]")).to_have_attribute("aria-current", "page")
        expect(page.locator("#client-chatgpt")).to_have_text("ChatGPT")
        expect(page.locator("[data-integration=install_opencode]")).to_have_text("پیکربندی خودکار")
        expect(page.locator("#open-opencode-config")).to_have_text("باز کردن فایل پیکربندی")
        page.locator("[data-integration=install_opencode]").click()
        expect(page.locator("#toasts")).to_have_text("Configured")
        page.locator("#open-opencode-config").click()
        expect(page.locator("#toasts")).to_have_text("Opened")
        assert page.evaluate("qa.openedConfig") is True
        assert page.locator("#view-integrations .client-logo").evaluate_all(
            "logos => logos.every(logo => logo.src.startsWith('file:') && logo.complete && logo.naturalWidth > 0)"
        )
        page.set_viewport_size({"width": 1440, "height": 900})
        assert page.locator("#client-opencode").bounding_box()["y"] == page.locator("#client-claude").bounding_box()["y"]
        page.set_viewport_size({"width": 940, "height": 720})
        assert page.locator("#client-opencode").bounding_box()["y"] == page.locator("#client-chatgpt").bounding_box()["y"]
        assert page.locator("#client-claude").bounding_box()["y"] > page.locator("#client-chatgpt").bounding_box()["y"]
        page.set_viewport_size({"width": 1080, "height": 720})
        page.locator(".navigation [data-view=home]").click()
        page.locator("[data-client=custom]").click()
        expect(page.locator("#client-custom")).to_be_focused()
        expect(page.locator("#custom-api-url")).to_have_text("http://127.0.0.1:8163/v1")
        expect(page.locator("#custom-api-key")).to_have_text("local")
        page.get_by_role("button", name="کپی مدل").click()
        page.wait_for_function("qa.clipboard === 'gemini-web'")
        page.locator("#chat-nav").click()
        expect(page.locator("#chat-view")).to_be_visible()

        page.locator("[data-prompt=write]").click()
        expect(page.locator("#chat-input")).to_be_focused()
        page.locator("#chat-input").fill("<b>plain text</b>")
        page.locator("#chat-input").press("Enter")
        expect(page.locator(".message-assistant .message-text")).to_have_text("partial: ")
        expect(page.locator(".message-assistant .message-text")).to_have_text("partial: <b>plain text</b>")
        expect(page.get_by_role("button", name="کپی پاسخ")).to_be_visible()
        page.evaluate("qa.chatTranscript.push({role:'user', content:'latest API question', source:'api', endpoint:'/v1/chat/completions'}, {role:'assistant', content:'API reply', source:'api', endpoint:'/v1/chat/completions'})")
        page.locator("#settings-menu summary").click()
        expect(page.locator(".settings-links [data-view=logs]")).to_be_visible()
        page.locator(".settings-links [data-view=logs]").click()
        expect(page.locator("#view-logs")).to_be_visible()
        expect(page.locator(".transcript-in-app p")).to_have_text(["<b>plain text</b>", "partial: <b>plain text</b>"])
        expect(page.locator(".transcript-api p")).to_have_text(["latest API question", "API reply"])
        expect(page.locator(".transcript-api .transcript-source")).to_have_text(["API · /v1/chat/completions", "API · /v1/chat/completions"])
        expect(page.locator("#chat-transcript-panel")).to_contain_text("آخرین پیام کاربر")
        expect(page.locator("#chat-transcript-panel")).to_contain_text("فقط روی این دستگاه")
        assert page.locator("#transcript-title svg").evaluate("svg => svg.namespaceURI === 'http://www.w3.org/2000/svg' && svg.querySelectorAll('path, circle').length >= 2")
        expect(page.locator("#history-nav, #view-history, #open-chat-history")).to_have_count(0)
        page.once("dialog", lambda dialog: dialog.accept())
        page.locator("#clear-chat-transcript").click()
        expect(page.locator("#transcript-list")).to_contain_text("هنوز پیامی ذخیره نشده است.")
        expect(page.locator("#transcript-feedback")).to_have_text("History cleared")
        page.locator("#chat-nav").click()
        page.locator("#new-chat").click()
        expect(page.locator("#chat-empty")).to_be_visible()

        page.locator("#accounts-nav").click()
        expect(page.locator(".account-item h2")).to_have_text("first_last@example.com")
        page.locator(".navigation [data-view=home]").click()
        page.locator("#open-api-settings").click()
        expect(page.locator("#local-api-settings-title")).to_be_focused()
        expect(page.locator("#setting-show-console")).not_to_be_checked()
        assert "نمایش کنسول (برای عیب‌یابی و نمایش لاگ‌ها)" in page.locator("#setting-show-console").evaluate("el => el.parentElement.innerText")
        expect(page.locator("#setting-model option")).to_have_count(3)
        page.locator("#setting-model").select_option("gemini-two")
        expect(page.locator("#model-feedback")).to_contain_text("مدل برای درخواست بعدی اعمال شد")
        assert page.evaluate("async () => (await window.pywebview.api.get_config()).model") == "gemini-two"
        page.locator("#setting-api-key").fill("new-local-key")
        page.locator("#setting-language").select_option("en")
        page.locator("#setting-theme").select_option("dark")
        page.locator("#setting-port").fill("8342")
        page.locator("#setting-history").fill("0")
        page.locator("#save-settings").click()
        expect(page.locator("html")).to_have_attribute("dir", "ltr")
        assert "Show console (for troubleshooting and viewing logs)" in page.locator("#setting-show-console").evaluate("el => el.parentElement.innerText")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        expect(page.locator("#settings-feedback")).to_contain_text("Reopen the app")
        expect(page.get_by_role("button", name="Integrations").locator(".material-icon")).to_have_text("hub")
        assert page.locator(".sidebar").bounding_box()["x"] > 800
        assert page.evaluate("async () => (await window.pywebview.api.get_config()).history_context_depth") == 0

        page.locator("[data-view=integrations]").click()
        expect(page.locator("#anthropic-endpoint")).to_have_text("http://127.0.0.1:8163/v1/messages")
        expect(page.locator("#custom-api-key")).to_have_text("new-local-key")
        expect(page.locator("#custom-api-model")).to_have_text("gemini-two")
        page.evaluate("qa.extraAccount = true")
        page.locator("[data-view=diagnostics]").click()
        expect(page.locator("#diag-account")).to_have_text("first_last@example.com")
        expect(page.locator("#test-input")).to_have_value("Hi, how are you?")
        expect(page.locator("#test-account")).to_have_value("حساب گوگل")
        page.locator("#test-send").click()
        expect(page.locator(".test-result-time")).to_contain_text("0.21")
        assert page.evaluate("qa.tests.length") == 1
        page.locator("#test-account").select_option("")
        page.locator("#test-send").click()
        expect(page.locator("#test-reply .test-result")).to_have_count(2)
        expect(page.locator("#test-reply")).to_contain_text("Sign-in required")
        assert page.evaluate("qa.tests.at(-1)") == ["second", "Hi, how are you?"]
        page.locator("[data-view=about]").click()
        expect(page.locator("#view-about")).to_contain_text("Sharif Programming Team")
        expect(page.locator("#view-about")).to_contain_text("محمدرضا کیوانلو")
        update_link = page.get_by_role("link", name="Software updates")
        expect(update_link).to_have_attribute("href", TEAM_SITE)
        page.context.route(TEAM_SITE, lambda route: route.fulfill(body="Sharif Programming Team"))
        with page.expect_popup() as team_tab:
            update_link.click()
        expect(team_tab.value).to_have_url(TEAM_SITE)
        team_tab.value.close()
        page.evaluate("qa.chatTranscript = [{role:'user', content:'English API message', source:'api', endpoint:'/v1/messages'}, {role:'assistant', content:'English API reply', source:'api', endpoint:'/v1/messages'}]")
        page.locator("[data-view=logs]").click()
        expect(page.get_by_text("<hello>", exact=True)).to_be_visible()
        expect(page.locator("#chat-transcript-panel")).to_contain_text("Stored only on this device")
        expect(page.locator("#chat-transcript-panel")).to_contain_text("latest user message")
        expect(page.locator(".transcript-api .transcript-source")).to_have_text(["API · /v1/messages", "API · /v1/messages"])
        page.locator("#settings-menu summary").click()
        expect(page.locator("[data-view=logs]")).to_be_hidden()
        page.locator("#accounts-nav").click()
        page.locator("#add-account").click()
        expect(page.locator("#login-description")).to_contain_text("your account will be added to the app automatically")
        expect(page.locator("#login-vpn-note")).to_contain_text("Windscribe desktop app")
        expect(page.locator("#start-login")).to_have_text("Continue")
        page.locator("#cancel-login").click()
        expect(page.locator("#login-dialog")).to_be_hidden()
        page.set_viewport_size({"width": 700, "height": 500})
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        assert not errors, errors
        browser.close()
    print("Desktop UI checks passed")


if __name__ == "__main__":
    main()

