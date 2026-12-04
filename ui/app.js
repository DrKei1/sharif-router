"use strict";

const id = name => document.getElementById(name);
const all = selector => [...document.querySelectorAll(selector)];
const loginDialog = id("login-dialog");
const loginButton = id("start-login");
const cancelButton = id("cancel-login");
const chatInput = id("chat-input");
const chatMessages = id("chat-messages");
const localeText = all("[data-en]").map(node => [node, node.textContent, node.dataset.en]);
const localePlaceholders = all("[data-en-placeholder]").map(node => [
  node, node.placeholder, node.dataset.enPlaceholder,
]);

let bridge;
let language = "fa";
let view = "home";
let status;
let integrationInfo;
let session;
let statusRequest;
let sending = false;
let activeChatStreamId;
let cancelChatRequested = false;
let accountListRequest = 0;
let messageNumber = 0;
let usageKey;
let usagePoints;
let usageRevision = 0;
let savedModel = "UNSPECIFIED";
let modelSave = Promise.resolve(true);
let modelSelection = 0;
let autoRefreshedModels = false;
let diagnosticAccounts = [];

const copyPrompts = {
  learn: ["برام ساده توضیح بده که ", "Explain in simple words how "],
  write: ["کمکم کن دربارهٔ این موضوع بنویسم: ", "Help me write about: "],
  ideas: ["چند ایده برای این موضوع پیشنهاد بده: ", "Give me a few ideas for: "],
};

function t(fa, en) {
  return language === "en" ? en : fa;
}

function applyAppearance(config) {
  language = config.language === "en" ? "en" : "fa";
  document.documentElement.lang = language;
  document.documentElement.dir = language === "fa" ? "rtl" : "ltr";
  document.documentElement.dataset.theme = config.theme === "dark" ? "dark" : "light";
  for (const [node, fa, en] of localeText) node.textContent = t(fa, en);
  for (const [node, fa, en] of localePlaceholders) node.placeholder = t(fa, en);
  const testPrompt = id("test-input");
  const useDefault = testPrompt.value === testPrompt.defaultValue;
  testPrompt.defaultValue = t("سلام، خوبی؟", "Hi, how are you?");
  if (useDefault) testPrompt.value = testPrompt.defaultValue;
  if (usagePoints) renderUsage();
}

async function invoke(method, ...args) {
  if (!bridge) throw new Error(t("برنامه در حال آماده‌شدن است.", "The app is still opening."));
  return await bridge[method](...args);
}

function showFeedback(element, message, error = false) {
  element.textContent = message || "";
  element.hidden = !message;
  element.classList.toggle("error", Boolean(error));
}

function toast(message, error = false) {
  const box = document.createElement("div");
  box.className = "toast" + (error ? " error" : "");
  box.textContent = message;
  if (error) box.setAttribute("role", "alert");
  id("toasts").replaceChildren(box);
  setTimeout(() => box.remove(), error ? 7000 : 2800);
}

function showResult(result) {
  if (result?.message) toast(result.message, !result.success);
  return Boolean(result?.success);
}

function errorMessage(error) {
  return error?.message || t("مشکلی پیش آمد. دوباره تلاش کن.", "Something went wrong. Try again.");
}

async function withButton(button, action) {
  if (button.disabled) return;
  button.disabled = true;
  try {
    await action();
  } catch (error) {
    toast(errorMessage(error), true);
  } finally {
    button.disabled = false;
  }
}

function connected() {
  return Boolean(status?.online && status.metrics?.is_connected && status.active_account);
}

function renderHome() {
  const ready = connected();
  const waiting = !status || status.starting || status.restoring_session;
  const active = status?.active_account;
  const serverUp = status?.online;
  const checkingAccount = Boolean(waiting || (status?.online && status.metrics?.is_connected === undefined));
  id("dashboard").hidden = false;
  id("connection-banner").hidden = false;
  id("connection-spinner").hidden = !checkingAccount;
  id("connection-icon").hidden = checkingAccount || ready;
  id("connection-banner").classList.toggle("connected", ready);
  id("connection-banner").classList.toggle("connection-error", !checkingAccount && !ready && (!serverUp || Boolean(active)));
  id("connection-action").hidden = checkingAccount || ready;
  const accountName = status?.active_account_email || displayName(active);
  id("connection-message").textContent = checkingAccount
    ? t("در حال بررسی اتصال حساب‌های Google؛ لطفاً منتظر بمانید…", "Checking Google account connection. Please wait…")
    : !serverUp
      ? t("سرویس برنامه در دسترس نیست. برای بازیابی، وضعیت را دوباره بررسی کنید.", "The app service is unavailable. Retry to check the connection.")
      : ready
        ? t(`حساب Google وصل است: ${accountName}`, `Google account connected: ${accountName}`)
        : active
          ? t("حساب ذخیره شده است اما اتصال Gemini برقرار نیست.", "The saved account is not connected to Gemini.")
          : t("هیچ حساب Google وصل نیست.", "No Google account is connected.");
  id("connection-action").textContent = active && serverUp
    ? t("ورود دوباره", "Sign in again")
    : serverUp ? t("افزودن حساب", "Add account") : t("تلاش دوباره", "Retry");
  id("connection-action").dataset.action = !serverUp ? "retry" : active ? "login" : "add";
  id("chat-nav").hidden = !ready;
  id("accounts-nav").hidden = !ready;
  if (!ready && view === "chat") void navigate("home", false);
  id("dashboard-account").textContent = status?.active_account_email || displayName(active);
  id("api-status").textContent = serverUp ? t("فعال", "Active") : t("در دسترس نیست", "Unavailable");
  id("api-status").classList.toggle("offline", !serverUp);
  renderDiagnostics();
}

async function refreshStatus() {
  if (!bridge) return;
  if (statusRequest) return statusRequest;
  statusRequest = fetchStatus();
  try {
    await statusRequest;
  } finally {
    statusRequest = null;
  }
}

async function fetchStatus() {
  try {
    const previous = status;
    status = await invoke("get_status");
    if (previous?.active_account && previous.active_account !== status.active_account) {
      resetChatView();
    }
    renderHome();
    if (connected() && !integrationInfo) {
      try { await loadIntegrations(); } catch { /* Retry on the next status update. */ }
    }
    if (connected() && view === "home") void refreshUsage();
    if (view === "accounts" && previous?.active_account !== status.active_account) {
      await loadAccounts();
    }
  } catch {
    status = {online: false};
    renderHome();
  }
}

async function navigate(name, focus = true) {
  if (name === "chat" && !connected()) name = "home";
  view = name;
  for (const section of all(".view")) section.hidden = section.id !== "view-" + name;
  for (const button of all(".nav-button[data-view]")) {
    if (button.dataset.view === name) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  id("workspace").scrollTop = 0;
  if (name === "home" && connected()) void refreshUsage();
  try {
    if (name === "accounts") await loadAccounts();
    if (name === "integrations") await loadIntegrations();
    if (name === "logs") await Promise.all([loadLogs(), loadChatTranscript()]);
    if (name === "diagnostics") {
      await refreshStatus();
      await loadDiagnosticAccounts();
    }
    if (name === "settings") {
      const models = await invoke("get_available_models");
      showModelOptions(models, id("setting-model").value || savedModel);
      if (!autoRefreshedModels && status?.online) {
        autoRefreshedModels = true;
        void withButton(id("refresh-models"), refreshModelOptions);
      }
    }
  } catch (error) {
    toast(errorMessage(error), true);
  }
  if (!focus) return;
  if (name === "home") {
    id("dashboard-title").focus();
  } else if (name === "chat") {
    chatInput.focus();
  } else {
    id("view-" + name).querySelector("h1").focus();
  }
}

async function loadChatTranscript() {
  const result = await invoke("get_chat_transcript");
  if (!result?.success) throw new Error(result?.message || t("تاریخچه بارگذاری نشد.", "Could not load conversation history."));
  const list = id("transcript-list");
  const entries = (Array.isArray(result.value) ? result.value : []).map(message => {
    const row = document.createElement("article");
    row.className = "transcript-message transcript-" + (message.role === "user" ? "user" : "assistant")
      + (message.source === "api" ? " transcript-api" : " transcript-in-app");
    row.setAttribute("role", "listitem");
    const heading = document.createElement("header");
    const speaker = document.createElement("strong");
    speaker.textContent = message.role === "user" ? t("شما", "You") : "Gemini";
    const source = document.createElement("span");
    source.className = "transcript-source";
    source.textContent = message.source === "api"
      ? `API · ${message.endpoint || t("endpoint نامشخص", "unknown endpoint")}`
      : t("چت داخلی", "In-app chat");
    heading.append(speaker, source);
    if (message.timestamp) {
      const time = document.createElement("time");
      time.dateTime = message.timestamp;
      const parsed = new Date(message.timestamp);
      time.textContent = Number.isNaN(parsed.valueOf()) ? message.timestamp : new Intl.DateTimeFormat(
        language === "fa" ? "fa-IR" : "en-US", {dateStyle: "short", timeStyle: "short"},
      ).format(parsed);
      heading.append(time);
    }
    const content = document.createElement("p");
    content.dir = "auto";
    content.textContent = typeof message.content === "string" ? message.content : "";
    row.append(heading, content);
    return row;
  });
  if (!entries.length) {
    const empty = document.createElement("p");
    empty.className = "empty-list";
    empty.textContent = t("هنوز پیامی ذخیره نشده است.", "No messages have been saved yet.");
    entries.push(empty);
  }
  list.replaceChildren(...entries);
  showFeedback(id("transcript-feedback"), "");
}

function displayName(name) {
  return String(name || "").replaceAll("_", " ");
}

function openLogin(name = null) {
  if (session) return;
  session = {
    account: name, existing: Boolean(name), waiting: false, cancelling: false,
    error: "", blocked: false, run: null, opener: document.activeElement,
  };
  renderLogin();
  loginDialog.showModal();
  loginButton.focus();
}

function renderLogin() {
  if (!session) return;
  const progress = session.waiting || session.cancelling;
  const retry = Boolean(session.error);
  id("login-title").textContent = session.existing
    ? t("ورود به حساب", "Sign in to account") : t("افزودن حساب", "Add account");
  id("login-add-note").hidden = session.existing;
  id("login-existing-note").hidden = !session.existing;
  id("login-progress").hidden = !progress;
  id("login-progress-text").textContent = session.cancelling
    ? t("در حال بستن پنجرهٔ ورود…", "Closing the sign-in window…")
    : t("در پنجرهٔ مرورگر وارد حساب گوگل خود شوید و منتظر تأیید بمانید.",
        "Sign in to your Google Account in the browser window and wait for confirmation.");
  showFeedback(id("login-error"), progress ? "" : session.error, true);
  loginButton.hidden = progress || session.blocked;
  loginButton.disabled = progress;
  loginButton.textContent = retry ? t("تلاش دوباره", "Try again") : t("ادامه", "Continue");
  cancelButton.textContent = progress ? t("لغو ورود", "Cancel sign-in") :
    session.blocked ? t("بستن", "Close") : t("انصراف", "Cancel");
  cancelButton.disabled = session.cancelling;
  id("close-login").disabled = session.cancelling;
}

async function performLogin(current) {
  try {
    if (!current.account) {
      const result = await invoke("create_account", "");
      if (!result.success) {
        current.error = result.message;
        return;
      }
      current.account = result.value;
    }
    if (current.cancelling) return;
    const result = await invoke("launch_browser_login", current.account);
    if (current.cancelling) return;
    if (!result.success) {
      current.blocked = result.code === "google_sign_in_blocked";
      if (current.blocked) {
        current.error = t(result.message, "Google blocked sign-in from the app's window. To use Gemini on the web, open it in your regular browser.");
      } else if (result.code === "browser_unavailable") {
        current.error = t("دسترسی به پنجرهٔ ورود ممکن نشد. دوباره تلاش کنید.", "The sign-in window is unavailable. Try again.");
      } else {
        current.error = result.message;
      }
      return;
    }
    closeLogin(current);
    if (statusRequest) await statusRequest;
    await refreshStatus();
    await navigate("home");
  } catch (error) {
    if (!current.cancelling) current.error = errorMessage(error);
  } finally {
    current.waiting = false;
    if (session === current) {
      renderLogin();
      if (!current.cancelling) (current.blocked ? cancelButton : loginButton).focus();
    }
  }
}

function closeLogin(current) {
  loginDialog.close();
  session = null;
  if (current.opener?.isConnected && !current.opener.closest("[hidden]")) current.opener.focus();
}

async function cancelLogin() {
  const current = session;
  if (!current || current.cancelling) return;
  current.cancelling = true;
  renderLogin();
  try {
    if (current.waiting && current.account) await invoke("cancel_browser_login", current.account);
    if (current.run) await current.run;
    if (!current.existing && current.account) {
      await invoke("discard_unconnected_account", current.account);
    }
  } catch (error) {
    toast(errorMessage(error), true);
  } finally {
    closeLogin(current);
    await refreshStatus();
    if (view === "accounts") await loadAccounts();
  }
}

function accountButton(label, style, action) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "button " + style;
  button.textContent = label;
  button.addEventListener("click", () => withButton(button, action));
  return button;
}

async function loadAccounts() {
  const request = ++accountListRequest;
  try {
    const accounts = await invoke("list_accounts");
    if (request !== accountListRequest) return;
    const list = id("account-list");
    const rows = accounts.map(account => {
      const row = document.createElement("article");
      row.className = "account-item";
      const heading = document.createElement("div");
      const name = document.createElement("h2");
      name.dir = "auto";
      name.textContent = account.email || displayName(account.name);
      const detail = document.createElement("p");
      detail.textContent = account.connected ? t("حساب فعال", "Active account") :
        account.has_auth ? t("آمادهٔ اتصال", "Ready to connect") : t("نیاز به ورود", "Sign-in required");
      heading.append(name, detail);

      const actions = document.createElement("div");
      actions.className = "actions";
      if (!account.connected && account.has_auth) {
        actions.append(accountButton(t("اتصال", "Connect"), "secondary", async () => {
          if (showResult(await invoke("switch_account", account.name))) {
            await refreshStatus();
            await navigate("home");
          } else {
            await loadAccounts();
          }
        }));
      }
      if (!account.connected || !account.email) {
        const label = account.connected ? t("ورود دوباره", "Sign in again") : t("ورود", "Sign in");
        actions.append(accountButton(label, "secondary", () => openLogin(account.name)));
      }
      actions.append(accountButton(t("حذف", "Remove"), "quiet danger", async () => {
        if (!confirm(t("این حساب از برنامه حذف شود؟", "Remove this account from the app?"))) return;
        const result = await invoke("delete_account", account.name);
        if (showResult(result)) {
          await refreshStatus();
          if (connected() || !account.connected) await loadAccounts();
          else await navigate("home");
        }
      }));
      row.append(heading, actions);
      return row;
    });
    if (!rows.length) {
      const empty = document.createElement("p");
      empty.className = "empty-list";
      empty.textContent = t("حسابی اضافه نشده است.", "No accounts have been added.");
      rows.push(empty);
    }
    list.replaceChildren(...rows);
  } catch (error) {
    toast(errorMessage(error), true);
  }
}

function resetChatView() {
  if (activeChatStreamId) void invoke("cancel_chat_stream", activeChatStreamId).catch(() => {});
  messageNumber++;
  chatMessages.replaceChildren();
  id("chat-empty").hidden = false;
  id("new-chat").hidden = true;
  chatInput.value = "";
  showFeedback(id("chat-feedback"), "");
}

function appendMessage(role, text) {
  const box = document.createElement("article");
  const label = document.createElement("div");
  const content = document.createElement("p");
  box.className = "message message-" + role;
  label.className = "message-label";
  label.textContent = role === "user" ? t("شما", "You") : "Gemini";
  content.className = "message-text";
  content.dir = "auto";
  content.textContent = text;
  box.append(label, content);
  chatMessages.append(box);
  return {box, content};
}

function scrollChat() {
  const scroll = id("chat-scroll");
  scroll.scrollTop = scroll.scrollHeight;
}

async function copyText(value) {
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
  } catch {
    const previous = document.activeElement;
    const field = document.createElement("textarea");
    field.value = value;
    field.className = "sr-only";
    document.body.append(field);
    field.select();
    const copied = document.execCommand("copy");
    field.remove();
    previous?.focus();
    if (!copied) throw new Error(t("کپی انجام نشد.", "Could not copy."));
  }
  toast(t("کپی شد", "Copied"));
}

async function sendChat() {
  if (sending) {
    if (activeChatStreamId && !cancelChatRequested) {
      cancelChatRequested = true;
      id("send-btn").disabled = true;
      id("send-btn-label").textContent = t("در حال توقف…", "Stopping…");
      try { await invoke("cancel_chat_stream", activeChatStreamId); } catch { /* The stream may already have completed. */ }
    }
    return;
  }
  const prompt = chatInput.value.trim();
  if (!prompt) return;
  sending = true;
  const version = messageNumber;
  const button = id("send-btn");
  button.disabled = true;
  id("new-chat").disabled = true;
  chatInput.disabled = true;
  id("chat-empty").hidden = true;
  id("new-chat").hidden = false;
  chatInput.value = "";
  showFeedback(id("chat-feedback"), "");
  appendMessage("user", prompt);
  const reply = appendMessage("assistant", t("در حال دریافت پاسخ…", "Waiting for a reply…"));
  scrollChat();
  let streamId;
  let replyText = "";
  let streamError;
  let completed = false;
  try {
    if (!await modelSelectionReady()) {
      throw new Error(t("مدل جدید ذخیره نشد. مدل را دوباره انتخاب کن.", "The new model was not saved. Choose it again."));
    }
    const started = await invoke("start_chat_stream", prompt, true);
    if (!started.success) throw new Error(started.message || t("شروع پاسخ ممکن نشد.", "Could not start the response."));
    streamId = started.stream_id;
    activeChatStreamId = streamId;
    if (version !== messageNumber) {
      cancelChatRequested = true;
      await invoke("cancel_chat_stream", streamId);
    } else {
      button.disabled = false;
      id("send-btn-label").textContent = t("توقف", "Stop");
    }

    while (true) {
      const batch = await invoke("read_chat_stream", streamId);
      if (batch.missing) throw new Error(t("جریان پاسخ در دسترس نیست.", "The response stream is unavailable."));
      for (const event of batch.events) {
        if (event.type === "delta") {
          replyText += event.text;
          if (version === messageNumber) {
            reply.content.textContent = replyText;
            scrollChat();
          }
        } else if (event.type === "error") {
          streamError = event.message;
        } else if (event.type === "done") {
          completed = event.success;
          if (event.cancelled) cancelChatRequested = true;
        }
      }
      if (batch.events.some(event => event.type === "done")) break;
      await new Promise(resolve => setTimeout(resolve, 40));
    }

    if (version !== messageNumber) return;
    if (streamError) {
      reply.content.textContent = streamError;
      reply.content.classList.add("error");
      if (!chatInput.value) chatInput.value = prompt;
    } else if (completed) {
      const footer = document.createElement("div");
      footer.className = "message-footer";
      footer.append(accountButton(t("کپی پاسخ", "Copy reply"), "quiet", () => copyText(replyText)));
      reply.box.append(footer);
    } else if (cancelChatRequested) {
      if (!replyText) reply.content.textContent = t("پاسخ متوقف شد.", "Response stopped.");
      showFeedback(id("chat-feedback"), t("پاسخ متوقف شد.", "Response stopped."));
    } else {
      reply.content.textContent = t("پاسخ کامل نشد.", "The response did not finish.");
      reply.content.classList.add("error");
      if (!chatInput.value) chatInput.value = prompt;
    }
  } catch (error) {
    if (version === messageNumber) {
      reply.content.textContent = errorMessage(error);
      reply.content.classList.add("error");
      if (!chatInput.value) chatInput.value = prompt;
    }
  } finally {
    if (streamId) {
      try { await invoke("finish_chat_stream", streamId); } catch { /* The app bridge may be closing. */ }
      if (activeChatStreamId === streamId) activeChatStreamId = undefined;
    }
    sending = false;
    cancelChatRequested = false;
    button.disabled = false;
    id("send-btn-label").textContent = t("ارسال", "Send");
    chatInput.disabled = false;
    id("new-chat").disabled = false;
    scrollChat();
    if (view === "home" && connected()) chatInput.focus();
    await refreshStatus();
  }
}

const settingsFields = {
  language: "setting-language", theme: "setting-theme",
  show_console: "setting-show-console", port: "setting-port", host: "setting-host",
  api_key: "setting-api-key",
  model: "setting-model", history_context_depth: "setting-history",
  deep_research: "setting-deep-research", temporary_chat: "setting-temporary-chat",
  fallback_enabled: "setting-fallback", log_chat_content: "setting-log-content",
};

function showSettings(config) {
  savedModel = config.model || "UNSPECIFIED";
  showModelOptions([], savedModel);
  for (const [key, name] of Object.entries(settingsFields)) {
    const field = id(name);
    if (key === "model") continue;
    if (field.type === "checkbox") field.checked = Boolean(config[key]);
    else if (config[key] !== undefined) field.value = config[key];
  }
}

function showModelOptions(models, preferred) {
  const field = id("setting-model");
  const automatic = field.options[0];
  field.replaceChildren(automatic, ...models.map(model => {
    const label = model.label === model.id ? model.id : `${model.label} · ${model.id}`;
    return new Option(label, model.id);
  }));
  const available = preferred === automatic.value || models.some(model => model.id === preferred);
  if (!available && preferred) {
    const pending = new Option(t("مدل ذخیره‌شده: ", "Saved model: ") + preferred, preferred);
    pending.disabled = true;
    field.add(pending);
  }
  field.value = preferred || automatic.value;
  const message = !available && preferred
    ? t("مدل ذخیره‌شده در فهرست فعلی نیست. فهرست را تازه کن یا مدل دیگری بگیر.", "The saved model is not in this catalog. Refresh or choose another model.")
    : models.length ? "" : t("هنوز مدلی از حساب‌ها دریافت نشده است.", "No account models have been found yet.");
  showFeedback(id("model-feedback"), message);
}

function saveModelChoice() {
  const field = id("setting-model");
  const requested = field.value;
  const revision = ++modelSelection;
  modelSave = modelSave.then(async () => {
    try {
      const result = await invoke("save_config_key", "model", requested);
      if (!result?.success) throw new Error(result?.message);
      savedModel = requested;
      if (revision === modelSelection) {
        showFeedback(id("model-feedback"), t("مدل برای درخواست بعدی اعمال شد.", "Model saved for the next request."));
        integrationInfo = undefined;
        void loadIntegrations().catch(() => {});
      }
      return true;
    } catch (error) {
      if (revision === modelSelection) {
        if (![...field.options].some(option => option.value === savedModel)) {
          field.add(new Option(savedModel, savedModel));
        }
        field.value = savedModel;
        showFeedback(id("model-feedback"), errorMessage(error), true);
        toast(errorMessage(error), true);
      }
      return false;
    }
  });
}

async function refreshModelOptions() {
  const feedback = id("model-feedback");
  showFeedback(feedback, t("در حال بررسی مدل‌های حساب‌ها…", "Checking account models…"));
  try {
    const result = await invoke("refresh_available_models");
    if (!result.success) {
      showFeedback(feedback, result.message, true);
      return;
    }
    showModelOptions(result.value, id("setting-model").value);
  } catch (error) {
    showFeedback(feedback, errorMessage(error), true);
  }
}

async function modelSelectionReady() {
  let pending, success;
  do {
    pending = modelSave;
    success = await pending;
  } while (pending !== modelSave);
  // Report a failed model change once rather than silently using the old model.
  if (!success) modelSave = Promise.resolve(true);
  return success;
}

async function saveSettings() {
  const changes = {};
  for (const [key, name] of Object.entries(settingsFields)) {
    if (key === "model") continue; // This field is applied independently on change.
    const field = id(name);
    changes[key] = field.type === "checkbox" ? field.checked :
      field.type === "number" ? field.valueAsNumber : field.value;
  }
  const result = await invoke("save_all_settings", changes);
  if (result.success) {
    applyAppearance(changes);
    renderHome();
    integrationInfo = undefined;
    try { await loadIntegrations(); } catch { /* A connection refresh will try again. */ }
  }
  const message = result.success
    ? result.restart_required
      ? t("تنظیمات ذخیره شد. برای اعمال آدرس جدید API برنامه را دوباره باز کنید.", "Saved. Reopen the app to apply the new API address.")
      : t("تنظیمات ذخیره شد.", "Settings saved.")
    : result.message;
  showFeedback(id("settings-feedback"), message, !result.success);
}

async function loadIntegrations() {
  integrationInfo = await invoke("get_integrations_info");
  const {base_url, api_key, model} = integrationInfo.openai_compatible;
  id("opencode-path").textContent = integrationInfo.opencode.path;
  id("remove-opencode").hidden = !integrationInfo.opencode.status.configured;
  id("openai-endpoint").textContent = base_url;
  id("openai-key").textContent = api_key;
  id("anthropic-endpoint").textContent = integrationInfo.anthropic_compatible.messages_endpoint;
  id("dashboard-api-url").textContent = base_url;
  id("dashboard-api-key").textContent = api_key;
  id("dashboard-api-model").textContent = model;
  id("custom-api-url").textContent = base_url;
  id("custom-api-key").textContent = api_key;
  id("custom-api-model").textContent = model;
}

async function refreshUsage() {
  const period = id("usage-period").value;
  const key = `${period}:${new Date().toDateString()}:${status?.metrics?.successful_requests}:${usageRevision}`;
  if (key === usageKey) return;
  usageKey = key;
  try {
    const points = await invoke("get_usage", period);
    if (key !== usageKey) return;
    usagePoints = points;
    renderUsage();
  } catch {
    if (key !== usageKey) return;
    id("usage-summary").hidden = true;
    id("usage-figure").hidden = true;
    showFeedback(id("usage-feedback"), t("خواندن آمار مصرف ممکن نشد.", "Usage data could not be loaded."), true);
  }
}

function renderUsage() {
  const selector = id("usage-metric");
  const metric = selector.value;
  const input = id("usage-input").checked;
  const output = id("usage-output").checked;
  if (!input && !output) {
    id("usage-summary").hidden = true;
    id("usage-figure").hidden = true;
    showFeedback(id("usage-feedback"), t("ورودی یا خروجی را انتخاب کنید.", "Select Input or Output."));
    return;
  }
  const combined = input && output;
  const direction = combined ? t("مجموع ورودی و خروجی", "Input + output") :
    input ? t("فقط ورودی", "Input only") : t("فقط خروجی", "Output only");
  const columnKey = combined ? metric : `${input ? "input" : "output"}_${metric}`;
  const pointUnit = selector.selectedOptions[0].textContent;
  const unit = combined && metric !== "tokens" ? t(`مجموع ${pointUnit}`, `Total ${pointUnit.toLowerCase()}`) : pointUnit;
  const points = usagePoints;
  const value = point => point[columnKey] ?? 0;
  const total = points.reduce((sum, point) => sum + value(point), 0);
  const max = points.reduce((top, point) => Math.max(top, value(point)), 0);
  const locale = t("fa-IR", "en-US");
  const number = new Intl.NumberFormat(locale);
  id("usage-total").textContent = number.format(total);
  id("usage-unit").textContent = unit;
  id("usage-direction").textContent = `(${direction})`;
  id("usage-direction").hidden = false;
  id("usage-summary").hidden = false;
  id("usage-figure").hidden = !max;
  const hasCombinedOnly = !combined && points.some(point => point[metric] >
    (point[`input_${metric}`] ?? 0) + (point[`output_${metric}`] ?? 0));
  const feedback = hasCombinedOnly
    ? t("برای آمار قدیمی‌تر فقط مجموع ورودی و خروجی ثبت شده است.", "Older usage is available only in the combined total.")
    : max ? "" : t("در این بازه مصرفی ثبت نشده است.", "No usage was recorded in this period.");
  showFeedback(id("usage-feedback"), feedback);
  if (!max) return;

  const date = new Intl.DateTimeFormat(locale, {month: "numeric", day: "numeric", timeZone: "UTC"});
  const fullDate = new Intl.DateTimeFormat(locale, {dateStyle: "medium", timeZone: "UTC"});
  const hour = new Intl.DateTimeFormat(locale, {hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "UTC"});
  const step = Math.max(1, Math.ceil(Math.min(points.length, 30) / 7));
  id("usage-maximum").textContent = number.format(max);
  id("usage-point").textContent = "";
  const columns = id("usage-columns");
  columns.style.setProperty("--usage-count", points.length);
  columns.replaceChildren(...points.map((point, index) => {
    const column = document.createElement("div");
    column.className = "usage-column";
    const bar = document.createElement("button");
    bar.type = "button";
    bar.className = "usage-bar";
    const fill = document.createElement("span");
    fill.style.setProperty("--usage-height", `${value(point) / max * 100}%`);
    bar.append(fill);
    const hourly = typeof point.label === "number";
    const moment = hourly ? new Date(point.label * 3600000) : new Date(`${point.label}T00:00:00Z`);
    const shortLabel = (hourly ? hour : date).format(moment);
    const detail = `${(hourly ? hour : fullDate).format(moment)} · ${number.format(value(point))} ${pointUnit}`;
    bar.setAttribute("aria-label", detail);
    bar.title = detail;
    bar.tabIndex = value(point) ? 0 : -1;
    const showPoint = () => { id("usage-point").textContent = detail; };
    bar.addEventListener("focus", showPoint);
    bar.addEventListener("click", showPoint);
    const label = document.createElement("span");
    label.className = "usage-label";
    label.setAttribute("aria-hidden", "true");
    if (index % step === 0) label.textContent = shortLabel;
    column.append(bar, label);
    return column;
  }));
}

function renderDiagnostics() {
  if (!status) return;
  const metrics = status.metrics || {};
  id("diag-server").textContent = status.online ? status.host + ":" + status.port : t("در دسترس نیست", "Unavailable");
  id("diag-account").textContent = connected()
    ? status.active_account_email || displayName(status.active_account) : t("وصل نیست", "Disconnected");
  id("diag-latency").textContent = metrics.successful_requests ? status.latency.toFixed(2) + " s" : "—";
  id("diag-requests").textContent = metrics.successful_requests || 0;
}

async function loadDiagnosticAccounts() {
  const field = id("test-account");
  const previous = field.options.length ? field.value : status?.active_account;
  diagnosticAccounts = await invoke("list_accounts");
  const options = diagnosticAccounts.map(account => new Option(account.email || displayName(account.name), account.name));
  field.disabled = !options.length;
  id("test-send").disabled = !options.length;
  if (!options.length) {
    field.replaceChildren();
    showFeedback(id("test-status"), t("حسابی برای آزمایش وجود ندارد.", "There are no accounts to test."));
    return;
  }
  field.replaceChildren(new Option(t("همهٔ حساب‌ها", "All accounts"), ""), ...options);
  field.value = previous === "" || options.some(option => option.value === previous)
    ? previous : options.find(option => option.value === status?.active_account)?.value || options[0].value;
  showFeedback(id("test-status"), "");
}

async function testSelectedAccounts() {
  const prompt = id("test-input").value.trim();
  if (!prompt) return;
  const selected = id("test-account").value;
  const accounts = diagnosticAccounts.filter(account => !selected || account.name === selected);
  const results = id("test-reply");
  results.replaceChildren();
  const seconds = new Intl.NumberFormat(t("fa-IR", "en-US"), {
    style: "unit", unit: "second", maximumFractionDigits: 2,
  });
  for (const account of accounts) {
    const name = account.email || displayName(account.name);
    showFeedback(id("test-status"), t("در حال آزمایش حساب…", "Testing account…") + " " + name);
    let response;
    try {
      response = await invoke("test_account", account.name, prompt);
    } catch (error) {
      response = {success: false, message: errorMessage(error)};
    }
    const row = document.createElement("article");
    row.className = "test-result";
    const title = document.createElement("h2");
    title.dir = "auto";
    title.textContent = name;
    const text = document.createElement("p");
    text.dir = "auto";
    text.classList.toggle("error", !response.success);
    text.textContent = response.success ? response.value[0] : response.message;
    row.append(title, text);
    if (response.success) {
      const time = document.createElement("span");
      time.className = "test-result-time";
      time.textContent = seconds.format(response.value[1]);
      row.append(time);
    }
    results.append(row);
  }
  showFeedback(id("test-status"), "");
  await refreshStatus();
}

async function loadLogs() {
  const logs = await invoke("get_logs");
  const rows = logs.map(log => {
    const latency = log.latency ?? log.latency_seconds;
    const values = [log.timestamp, displayName(log.account), typeof latency === "number" ? latency + " s" : "",
      log.success === false ? t("خطا", "Failed") : t("موفق", "OK"), log.user, log.bot ?? log.gemini];
    const row = document.createElement("tr");
    for (const [i, value] of values.entries()) {
      const cell = document.createElement("td");
      const text = String(value || "—");
      cell.textContent = i > 3 && text.length > 45 ? text.slice(0, 45) + "…" : text;
      if (i > 3) cell.title = text;
      row.append(cell);
    }
    return row;
  });
  if (!rows.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 6;
    cell.textContent = t("درخواستی ثبت نشده است.", "No requests have been logged.");
    row.append(cell);
    rows.push(row);
  }
  id("log-rows").replaceChildren(...rows);
}

async function connect() {
  if (bridge || !window.pywebview?.api) return;
  bridge = window.pywebview.api;
  try {
    const config = await invoke("get_config");
    applyAppearance(config);
    showSettings(config);
    await refreshStatus();
  } catch (error) {
    status = {online: false};
    renderHome();
    toast(errorMessage(error), true);
  }
  setInterval(refreshStatus, 1500);
}

for (const button of all("[data-view]")) button.addEventListener("click", () => navigate(button.dataset.view));
id("open-api-settings").addEventListener("click", async () => {
  id("settings-menu").open = true;
  await navigate("settings", false);
  if (view === "settings") id("local-api-settings-title").focus();
});
id("setting-model").addEventListener("change", saveModelChoice);
id("refresh-models").addEventListener("click", event => withButton(event.currentTarget, refreshModelOptions));
for (const button of all("[data-client]")) button.addEventListener("click", async () => {
  await navigate("integrations", false);
  if (view === "integrations") id("client-" + button.dataset.client).focus();
});
for (const control of all("#usage-metric, #usage-input, #usage-output")) {
  control.addEventListener("change", () => { if (usagePoints) renderUsage(); });
}
const usageMenu = id("usage-menu");
usageMenu.addEventListener("keydown", event => {
  if (event.key === "Escape" && usageMenu.open) {
    usageMenu.open = false;
    usageMenu.querySelector("summary").focus();
  }
});
document.addEventListener("click", event => {
  if (usageMenu.open && !usageMenu.contains(event.target)) usageMenu.open = false;
});
id("clear-usage").addEventListener("click", event => withButton(event.currentTarget, async () => {
  usageMenu.open = false;
  usageMenu.querySelector("summary").focus();
  const message = t(
    "آمار مصرف توکن، کاراکتر و کلمه برای همهٔ روزها پاک شود؟",
    "Clear all token, character, and word usage statistics for every day?",
  );
  if (!confirm(message)) return;
  if (!await invoke("clear_usage")) {
    toast(t("پاک‌کردن آمار مصرف ممکن نشد.", "Could not clear usage statistics."), true);
    return;
  }
  usageRevision += 1;
  await refreshUsage();
  toast(t("آمار مصرف پاک شد.", "Usage statistics cleared."));
}));
id("usage-period").addEventListener("change", () => {
  usagePoints = null;
  id("usage-summary").hidden = true;
  id("usage-figure").hidden = true;
  showFeedback(id("usage-feedback"), t("در حال دریافت آمار مصرف…", "Loading usage data…"));
  void refreshUsage();
});
id("add-account").addEventListener("click", () => openLogin());
loginDialog.addEventListener("cancel", event => { event.preventDefault(); cancelLogin(); });
id("close-login").addEventListener("click", cancelLogin);
cancelButton.addEventListener("click", cancelLogin);
id("login-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!session || session.waiting || session.cancelling) return;
  session.error = "";
  session.waiting = true;
  renderLogin();
  cancelButton.focus();
  session.run = performLogin(session);
});
id("chat-form").addEventListener("submit", event => { event.preventDefault(); sendChat(); });
chatInput.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    sendChat();
  }
});
for (const button of all("[data-prompt]")) {
  button.addEventListener("click", () => {
    chatInput.value = copyPrompts[button.dataset.prompt][language === "fa" ? 0 : 1];
    chatInput.focus();
    chatInput.selectionStart = chatInput.selectionEnd = chatInput.value.length;
  });
}
id("new-chat").addEventListener("click", event => withButton(event.currentTarget, async () => {
  const result = await invoke("clear_chat_history");
  if (result.success) {
    resetChatView();
    chatInput.focus();
  } else {
    showResult(result);
  }
}));
id("connection-action").addEventListener("click", event => withButton(event.currentTarget, async () => {
  if (event.currentTarget.dataset.action === "login" && status?.active_account) openLogin(status.active_account);
  else if (event.currentTarget.dataset.action === "add") openLogin();
  else await refreshStatus();
}));
id("clear-chat-transcript").addEventListener("click", event => withButton(event.currentTarget, async () => {
  if (!confirm(t("همهٔ پیام‌های ذخیره‌شده پاک شوند؟", "Clear all saved conversation messages?"))) return;
  const result = await invoke("clear_chat_transcript");
  if (!result?.success) throw new Error(result?.message || t("پاک‌کردن تاریخچه ممکن نشد.", "Could not clear conversation history."));
  await loadChatTranscript();
  showFeedback(id("transcript-feedback"), result.message || t("تاریخچه پاک شد.", "History cleared."));
}));
id("panel-settings").addEventListener("submit", event => {
  event.preventDefault();
  withButton(id("save-settings"), saveSettings);
});
for (const button of all("[data-integration]")) {
  button.addEventListener("click", () => withButton(button, async () => {
    if (showResult(await invoke(button.dataset.integration))) await loadIntegrations();
  }));
}
for (const button of all("[data-copy]")) {
  button.addEventListener("click", () => withButton(button, async () => {
    if (!integrationInfo) await loadIntegrations();
    const [group, key] = button.dataset.copy.split(".");
    await copyText(integrationInfo[group][key]);
  }));
}
id("test-form").addEventListener("submit", event => {
  event.preventDefault();
  withButton(id("test-send"), testSelectedAccounts);
});
id("refresh-logs").addEventListener("click", event => withButton(event.currentTarget, loadLogs));
id("clear-logs").addEventListener("click", event => withButton(event.currentTarget, async () => {
  if (!confirm(t("سوابق درخواست‌ها پاک شود؟", "Clear the request logs?"))) return;
  if (await invoke("clear_logs")) await loadLogs();
  else toast(t("پاک‌کردن سوابق ممکن نشد.", "Could not clear the logs."), true);
}));

window.addEventListener("pywebviewready", connect, {once: true});
if (window.pywebview?.api) connect();
else setTimeout(() => {
  if (!bridge) {
    status = {online: false};
    renderHome();
  }
}, 5000);

