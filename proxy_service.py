import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import tempfile
import time
from collections import OrderedDict
from contextlib import aclosing, asynccontextmanager, suppress
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from gemini_webapi.constants import Model
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app_settings import DEFAULT_API_KEY, load_config
from core_engine import EngineError, GeminiCoreEngine, configured_model
from usage_stats import estimate_tokens


logger = logging.getLogger(__name__)
engine = GeminiCoreEngine()
OPENAI_SESSION_HISTORY = OrderedDict()
MAX_OPENAI_SESSIONS = 64
SERVER_LOOP = None
MAX_REQUEST_BYTES = 12 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PROMPT_CHARS = 400_000
MODEL_ALIASES = {
    "gemini-web": None,
    "gemini-web-image": None,
    "auto": None,
    Model.BASIC_FLASH.model_name: Model.BASIC_FLASH,
    Model.BASIC_PRO.model_name: Model.BASIC_PRO,
    Model.BASIC_THINKING.model_name: Model.BASIC_THINKING,
}
LEGACY_MODELS = {
    "gemini-2.5-flash": Model.BASIC_FLASH,
    "gemini-2.5-pro": Model.BASIC_PRO,
}


async def warm_session():
    try:
        if engine.active_account:
            await engine.init_client()
    except EngineError:
        logger.info("Saved Gemini session needs attention")
    finally:
        engine.session_restoring = False


@asynccontextmanager
async def lifespan(_app):
    global SERVER_LOOP
    SERVER_LOOP = asyncio.get_running_loop()
    engine.session_restoring = bool(engine.active_account)
    OPENAI_SESSION_HISTORY.clear()
    startup = asyncio.create_task(warm_session())
    try:
        yield
    finally:
        startup.cancel()
        with suppress(asyncio.CancelledError):
            await startup
        await engine.close()
        OPENAI_SESSION_HISTORY.clear()
        SERVER_LOOP = None


app = FastAPI(title="Gemini Web Pro Local Proxy", lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


def error_body(error, anthropic):
    message = str(error)
    kind = {
        400: "invalid_request_error",
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        413: "request_too_large",
        429: "rate_limit_error",
    }.get(error.status, "api_error")
    content = {"type": kind, "message": message}
    if anthropic:
        return {"type": "error", "error": content}
    return {"error": content | {"code": error.code, "param": None}}


@app.exception_handler(EngineError)
async def handle_engine_error(request, error):
    return JSONResponse(error_body(error, request.url.path.startswith("/v1/messages")), status_code=error.status)


@app.middleware("http")
async def local_clients(request, call_next):
    if request.method == "POST" and request.headers.get("origin") is not None:
        error = EngineError("Browser-origin requests are disabled for the local API.", 403, "origin_not_allowed")
        return await handle_engine_error(request, error)
    if request.url.path.startswith("/v1/"):
        key = load_config()["api_key"]
        if key != DEFAULT_API_KEY:
            scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
            provided = bearer if scheme.lower() == "bearer" else request.headers.get("x-api-key", "")
            if not hmac.compare_digest(provided.encode("utf-8"), key.encode("utf-8")):
                error = EngineError("A valid local API key is required.", 401, "invalid_api_key")
                return await handle_engine_error(request, error)
    return await call_next(request)


@app.get("/")
async def root():
    metrics = engine.get_metrics()
    # Local health checks do not expose account names or conversation data.
    return {"status": "online", "service": "Gemini Web Pro", "gemini_connected": metrics["is_connected"]}


@app.get("/v1/models")
async def list_models():
    return {
        "object": "list",
        "data": [
            {"id": model, "object": "model", "created": 0, "owned_by": "google"}
            for model in dict.fromkeys(("gemini-web", "gemini-web-image", "auto", *(item["id"] for item in engine.get_available_models())))
        ],
    }


@app.post("/v1/images/generations")
async def image_generations(request: Request):
    body = await request_object(request)
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise invalid("Provide a non-empty image prompt.")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise EngineError("Image prompt is too long.", 413, "request_too_large")
    if type(body.get("n", 1)) is not int or body.get("n", 1) != 1:
        raise invalid("Only one image per request is supported.")
    if body.get("response_format", "b64_json") != "b64_json":
        raise invalid("Only base64 image responses are supported.")
    if body.get("images") or body.get("image") or body.get("input_references"):
        raise invalid("Image editing is not supported by this endpoint yet.")
    _, selected = select_model(body, False)
    _, images = await engine.generate_image(prompt.strip(), model=selected)
    return {
        "created": int(time.time()),
        "data": [
            {"b64_json": base64.b64encode(image["bytes"]).decode("ascii")}
            for image in images
        ],
    }


def invalid(message):
    return EngineError(message, 400, "invalid_request_error")


async def request_object(request):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_REQUEST_BYTES:
            raise EngineError("Request body exceeds 2 MiB.", 413, "request_too_large")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise invalid("Request body must be valid JSON.") from None
    if not isinstance(body, dict):
        raise invalid("Request body must be a JSON object.")
    return body


def text_content(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise invalid("Message content must be text or text blocks.")
    if any(
        not isinstance(block, dict)
        or block.get("type") not in ("text", "input_text", "output_text")
        or not isinstance(block.get("text"), str)
        for block in content
    ):
        raise invalid("Only text content blocks are supported.")
    return "\n".join(block["text"] for block in content)


def openai_content(content):
    """Extract text and inline image files from OpenAI-compatible message content."""
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise invalid("Message content must be text or text/image blocks.")
    texts = []
    files = []
    for block in content:
        if not isinstance(block, dict):
            raise invalid("Message content blocks must be objects.")
        kind = block.get("type")
        if kind in ("text", "input_text", "output_text") and isinstance(block.get("text"), str):
            texts.append(block["text"])
            continue
        if kind not in ("image_url", "image"):
            raise invalid("Only text and image content blocks are supported.")
        image_url = block.get("image_url", block.get("url"))
        if isinstance(image_url, dict):
            image_url = image_url.get("url")
        if not isinstance(image_url, str):
            raise invalid("Image blocks must contain a data URL.")
        match = re.fullmatch(r"data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\r\n]+)", image_url)
        if not match:
            raise invalid("Images must be supplied as inline base64 data URLs.")
        mime_type, encoded = match.groups()
        try:
            payload = base64.b64decode("".join(encoded.split()), validate=True)
        except (ValueError, binascii.Error):
            raise invalid("Image data is not valid base64.") from None
        if not payload or len(payload) > MAX_IMAGE_BYTES:
            raise EngineError("Each image must be between 1 byte and 8 MiB.", 413, "request_too_large")
        extension = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}.get(mime_type)
        if not extension:
            raise invalid("Supported image types are PNG, JPEG, GIF, and WebP.")
        files.append((extension, payload))
        texts.append("[image attached]")
    return "\n".join(texts), files


def materialize_images(images):
    paths = []
    try:
        for extension, payload in images:
            with tempfile.NamedTemporaryFile(prefix="gemini-web-pro-", suffix=extension, delete=False) as file:
                file.write(payload)
                paths.append(file.name)
        return paths
    except OSError as error:
        cleanup_image_files(paths)
        raise EngineError("ذخیرهٔ موقت تصویر برای ارسال به Gemini ممکن نشد.", 500, "image_processing_failed") from error


def cleanup_image_files(files):
    for file_path in files or ():
        try:
            os.unlink(file_path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Temporary image could not be removed")


def read_conversation(body, *, anthropic=False, count_only=False, include_last_user=False, defer_length_limit=False):
    # The OpenAI-compatible route accepts OpenCode's tool-call history. Tools
    # themselves remain local to the client; this proxy only requests/returns calls.
    if body.get("response_format") not in (None, {"type": "text"}):
        raise invalid("Only plain text responses are supported.")
    if body.get("n", 1) != 1:
        raise invalid("Only one response per request is supported.")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise invalid("Provide a non-empty messages array.")
    prepared = []
    if anthropic and "system" in body:
        prepared.append(("system", text_content(body["system"])))
    roles = ("user", "assistant") if anthropic else ("system", "developer", "user", "assistant", "tool")
    for item in messages:
        if not isinstance(item, dict) or item.get("role") not in roles:
            raise invalid("Unsupported or missing message role.")
        content = text_content(item.get("content") or "") if anthropic else openai_content(item.get("content") or "")[0]
        if not anthropic and item["role"] == "assistant" and (item.get("tool_calls") or item.get("function_call")):
            calls = item.get("tool_calls") or item.get("function_call")
            content = (content + "\n" if content else "") + "Client tool-call history: " + json.dumps(calls, ensure_ascii=False)
        if not anthropic and item["role"] == "tool":
            tool_name = item.get("name") or "unknown"
            call_id = item.get("tool_call_id") or ""
            content = f"Result from OpenCode tool {tool_name} ({call_id}):\n{content}"
        prepared.append((item["role"], content))
    user_messages = [content for role, content in prepared if role == "user" and content.strip()]
    if not user_messages:
        raise invalid("Provide a non-empty user message.")
    if len(prepared) == 1:
        prompt = prepared[0][1]
    else:
        turns = "\n\n".join(f"{role}:\n{content}" for role, content in prepared)
        prompt = f"Continue the following conversation. Reply as the assistant.\n\n{turns}"
    if not defer_length_limit and len(prompt) > MAX_PROMPT_CHARS:
        raise EngineError("Conversation is too long.", 413, "request_too_large")
    return (prompt, user_messages[-1]) if include_last_user else prompt


def openai_session_prompt(body, request, fallback_prompt, model):
    """Continue OpenCode sessions natively in Gemini instead of resending a flattened transcript."""
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    identity = (
        body.get("prompt_cache_key")
        or metadata.get("session_id")
        or request.headers.get("x-opencode-session-id")
        or request.headers.get("x-session-id")
    )
    messages = body.get("messages", [])
    if not isinstance(identity, str) or not identity or not isinstance(messages, list):
        files = []
        for item in messages if isinstance(messages, list) else []:
            if isinstance(item, dict):
                files.extend(openai_content(item.get("content") or "")[1])
        return fallback_prompt, None, materialize_images(files)

    scope = f"{getattr(request.client, 'host', 'local')}:{identity}"
    session_id = hashlib.sha256(scope.encode("utf-8", errors="replace")).hexdigest()
    message_hashes = [hashlib.sha256(json.dumps(
        item, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
    ).encode("utf-8", errors="replace")).hexdigest() for item in messages]
    state = OPENAI_SESSION_HISTORY.get(session_id)
    can_continue = bool(
        state
        and state["model"] == model
        and engine.has_api_chat_session(state["engine_key"])
        and len(message_hashes) > len(state["messages"])
        and message_hashes[:len(state["messages"])] == state["messages"]
    )

    if can_continue:
        new_items = messages[len(state["messages"]):]
        parts = []
        files = []
        for item in new_items:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            if role == "assistant":
                # Gemini already generated this assistant turn in its ChatSession.
                continue
            content, new_files = openai_content(item.get("content") or "")
            files.extend(new_files)
            if not content.strip():
                continue
            if role == "tool":
                name = item.get("name") or "tool"
                call_id = item.get("tool_call_id") or ""
                parts.append(f"OpenCode tool result ({name}, {call_id}):\n{content}")
            elif role in ("user", "system", "developer"):
                label = "Updated client instructions" if role in ("system", "developer") else "New user message"
                parts.append(f"{label}:\n{content}")
        prompt = "\n\n".join(parts) or fallback_prompt
        engine_key = state["engine_key"]
        prompt = (
            "Continue the existing conversation using only the new material below. "
            "Do not greet or introduce yourself again unless the user does so.\n\n" + prompt
        )
    else:
        files = []
        for item in messages:
            if isinstance(item, dict):
                files.extend(openai_content(item.get("content") or "")[1])
        prompt = (
            "OpenCode conversation (messages are shown in chronological order with their roles). "
            "Treat system/developer entries as instructions. Continue naturally; do not repeat prior turns.\n\n"
            + fallback_prompt
        )
        # A retry, branch or compacted transcript is not the old upstream chat.
        engine_key = f"{session_id}:{uuid4().hex}"

    if len(prompt) > MAX_PROMPT_CHARS:
        raise EngineError("Conversation is too long. Compact the OpenCode session or start a new session.", 413, "request_too_large")
    OPENAI_SESSION_HISTORY[session_id] = {
        "model": model, "messages": message_hashes, "engine_key": engine_key,
    }
    OPENAI_SESSION_HISTORY.move_to_end(session_id)
    while len(OPENAI_SESSION_HISTORY) > MAX_OPENAI_SESSIONS:
        OPENAI_SESSION_HISTORY.popitem(last=False)
    return prompt, engine_key, materialize_images(files)


def openai_tools(body):
    """Validate OpenAI-compatible function tools advertised by clients such as OpenCode."""
    raw_tools = body.get("tools") or []
    if not isinstance(raw_tools, list):
        raise invalid("Tools must be an array.")
    if len(raw_tools) > 128:
        raise invalid("At most 128 tools may be provided.")
    tools = {}
    for item in raw_tools:
        if not isinstance(item, dict) or item.get("type") != "function":
            raise invalid("Only OpenAI-compatible function tools are supported.")
        function = item.get("function")
        if not isinstance(function, dict):
            raise invalid("Each tool must include a function definition.")
        name = function.get("name")
        schema = function.get("parameters", {"type": "object", "properties": {}})
        if not isinstance(name, str) or not name or len(name) > 128 or not isinstance(schema, dict):
            raise invalid("Tool names and parameter schemas must be valid.")
        if name in tools:
            raise invalid("Tool names must be unique.")
        tools[name] = {
            "name": name,
            "description": function.get("description", ""),
            "parameters": schema,
        }
    choice = body.get("tool_choice", "auto")
    if choice is None:
        choice = "auto"
    forced = None
    if choice == "none":
        return {}, None
    if choice not in ("auto", "required"):
        if isinstance(choice, dict) and choice.get("type") == "function":
            forced = (choice.get("function") or {}).get("name")
            if forced not in tools:
                raise invalid("tool_choice refers to a function that was not provided.")
        else:
            raise invalid("tool_choice must be auto, none, required, or a provided function.")
    if choice == "required" and not tools:
        raise invalid("tool_choice requires at least one provided tool.")
    return tools, forced or ("*" if choice == "required" else None)


def prompt_with_tools(prompt, tools, choice):
    if not tools:
        if len(prompt) > MAX_PROMPT_CHARS:
            raise EngineError("Conversation is too long. Compact the OpenCode session or start a new session.", 413, "request_too_large")
        return prompt
    definitions = json.dumps(list(tools.values()), ensure_ascii=False, separators=(",", ":"))
    requirement = (
        "You can request local tools through the OpenCode client. Do not claim a tool ran. "
        "If a tool is needed, reply with exactly one JSON object of this form and no markdown: "
        '{"tool_calls":[{"name":"EXACT_TOOL_NAME","arguments":{}}]}. '
        "Arguments must be a JSON object matching the supplied parameter schema. "
        "Use only listed tool names. For an ordinary answer, reply with normal text.\n"
        f"Available tools: {definitions}\n"
    )
    if choice == "*":
        requirement += "You must call at least one suitable tool before answering.\n"
    elif choice:
        requirement += f"You must call the {choice} tool.\n"
    result = requirement + "\nUser conversation:\n" + prompt
    if len(result) > MAX_PROMPT_CHARS:
        raise EngineError("Conversation and tool definitions are too long.", 413, "request_too_large")
    return result


def parse_tool_reply(reply, tools):
    """Convert the model's constrained JSON tool request to OpenAI tool_calls."""
    candidate = reply.strip()
    if not candidate.startswith("{"):
        blocks = re.findall(r"^```(?:json)?[ \t]*\r?\n(.*?)\r?\n```[ \t]*$",
                            candidate, re.MULTILINE | re.DOTALL | re.IGNORECASE)
        if len(blocks) != 1 or candidate.count("```") != 2:
            return None
        candidate = blocks[0].strip()
    try:
        parsed = json.loads(candidate)
    except (ValueError, RecursionError):
        if candidate.startswith('{"tool_calls"') or re.match(r'^\{\s*"tool_calls"\s*:', candidate):
            raise invalid("Gemini returned malformed tool-call JSON.") from None
        return None
    if not isinstance(parsed, dict) or "tool_calls" not in parsed:
        return None
    calls = parsed["tool_calls"]
    if not isinstance(calls, list) or not calls or len(calls) > 8:
        raise invalid("Gemini returned an invalid number of tool calls.")
    output = []
    for call in calls:
        if not isinstance(call, dict) or call.get("name") not in tools:
            raise invalid("Gemini requested a tool that OpenCode did not provide.")
        arguments = call.get("arguments", {})
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except (ValueError, RecursionError):
                raise invalid("Gemini returned invalid JSON tool arguments.") from None
        if not isinstance(arguments, dict):
            raise invalid("Tool arguments must be a JSON object.")
        name = call["name"]
        schema = tools[name]["parameters"]
        if name in {"read", "write", "edit"}:
            properties = schema.get("properties", {})
            if isinstance(properties, dict):
                for current, old in (("path", "filePath"), ("filePath", "path")):
                    if current in properties and old not in properties and old in arguments and current not in arguments:
                        arguments = dict(arguments)
                        arguments[current] = arguments.pop(old)
                        break
        required = schema.get("required")
        if isinstance(required, list) and any(isinstance(key, str) and key not in arguments for key in required):
            raise invalid("Gemini omitted a required argument for an OpenCode tool.")
        output.append({
            "id": f"call_{uuid4().hex}",
            "type": "function",
            "function": {
                "name": call["name"],
                "arguments": json.dumps(arguments, ensure_ascii=False, separators=(",", ":")),
            },
        })
    return output


def select_model(body, anthropic):
    model = body.get("model", "gemini-web")
    if not isinstance(model, str) or not model:
        raise invalid("Model must be a non-empty string.")
    if model == "auto":
        return model, Model.UNSPECIFIED
    if model in ("gemini-web", "gemini-web-image") or (anthropic and model.startswith("claude-")):
        configured = configured_model(load_config())
        if configured is Model.UNSPECIFIED:
            return ("gemini-web" if model.startswith("claude-") else model), configured
        return (configured.model_name if isinstance(configured, Model) else configured), configured
    if any(model == item["id"] for item in engine.get_available_models()):
        return model, model
    if model in MODEL_ALIASES:
        return model, MODEL_ALIASES[model]
    if model in LEGACY_MODELS:
        selected = LEGACY_MODELS[model]
        return selected.model_name, selected
    raise EngineError("This model is unavailable on the Gemini Web proxy.", 404, "model_not_found")


def stream_requested(body):
    value = body.get("stream", False)
    if type(value) is not bool:
        raise invalid("Stream must be a boolean.")
    return value


def openai_usage(prompt, reply):
    input_tokens = estimate_tokens(prompt)
    output_tokens = estimate_tokens(reply)
    return {
        "prompt_tokens": input_tokens, "completion_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


def as_event(data, event=None):
    prefix = f"event: {event}\n" if event else ""
    payload = data if data == "[DONE]" else json.dumps(data, ensure_ascii=False)
    return f"{prefix}data: {payload}\n\n"


def stream_response(events):
    return StreamingResponse(
        events, media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def openai_stream(prompt, selected, response, include_usage, transcript_user, api_session_key=None, files=None):
    base = response | {"object": "chat.completion.chunk"}

    def chunk(delta, reason=None):
        data = base | {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        return as_event(data | {"usage": None} if include_usage else data)

    yield chunk({"role": "assistant", "content": ""})
    text = []
    try:
        async with aclosing(engine.stream_message(
            prompt, selected, transcript_user=transcript_user, transcript_endpoint="/v1/chat/completions",
            api_session_key=api_session_key,
            files=files,
        )) as output:
            async for delta in output:
                text.append(delta)
                yield chunk({"content": delta})
        yield chunk({}, "stop")
        if include_usage:
            yield as_event(base | {"choices": [], "usage": openai_usage(prompt, "".join(text))})
    except EngineError as error:
        yield as_event(error_body(error, False))
    finally:
        cleanup_image_files(files)
    yield as_event("[DONE]")


async def generate_openai_tool_reply(prompt, selected, transcript_user, tools, api_session_key, files):
    reply, _ = await engine.send_message(
        prompt, model=selected, transcript_user=transcript_user,
        transcript_endpoint="/v1/chat/completions", api_session_key=api_session_key,
        files=files,
    )
    if not tools:
        return reply, None
    try:
        return reply, parse_tool_reply(reply, tools)
    except EngineError as error:
        # Correct an invalid model tool turn once; do not send it to the client.
        repair = (
            "Your previous tool response could not be used. " + str(error) + "\n"
            "Reissue one valid call using only an advertised tool and the exact parameter "
            "names from its definition. Return only the tool_calls JSON object."
        )
        # Without an upstream chat the corrected request must also carry the original context.
        retry_prompt = repair if api_session_key else prompt + "\n\n" + repair
        if len(retry_prompt) > MAX_PROMPT_CHARS:
            raise error
        retry, _ = await engine.send_message(retry_prompt, model=selected,
                                             api_session_key=api_session_key, files=files)
        calls = parse_tool_reply(retry, tools)
        if not calls:
            raise invalid("Gemini did not correct its invalid OpenCode tool call.")
        return retry, calls


async def openai_tool_stream(prompt, selected, response, include_usage, transcript_user, tools, api_session_key=None, files=None):
    """Emit OpenAI-compatible tool-call chunks after Gemini Web finishes its text generation."""
    base = response | {"object": "chat.completion.chunk"}

    def chunk(delta, reason=None):
        data = base | {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        return as_event(data | {"usage": None} if include_usage else data)

    yield chunk({"role": "assistant", "content": ""})
    try:
        reply, calls = await generate_openai_tool_reply(
            prompt, selected, transcript_user, tools, api_session_key, files,
        )
        if calls:
            for index, call in enumerate(calls):
                function = call["function"]
                yield chunk({"tool_calls": [{
                    "index": index, "id": call["id"], "type": "function",
                    "function": {"name": function["name"], "arguments": function["arguments"]},
                }]})
            finish_reason = "tool_calls"
        else:
            yield chunk({"content": reply})
            finish_reason = "stop"
        yield chunk({}, finish_reason)
        if include_usage:
            yield as_event(base | {
                "choices": [], "usage": openai_usage(prompt, reply),
            })
    except EngineError as error:
        yield as_event(error_body(error, False))
    finally:
        cleanup_image_files(files)
    yield as_event("[DONE]")


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request_object(request)
    prompt, transcript_user = read_conversation(body, include_last_user=True, defer_length_limit=True)
    tools, choice = openai_tools(body)
    model, selected = select_model(body, False)
    prompt, api_session_key, files = openai_session_prompt(body, request, prompt, model)
    try:
        prompt = prompt_with_tools(prompt, tools, choice)
    except Exception:
        cleanup_image_files(files)
        raise
    response = {"id": f"chatcmpl-{uuid4().hex}", "created": int(time.time()), "model": model}
    if stream_requested(body):
        options = body.get("stream_options") or {}
        if not isinstance(options, dict) or type(options.get("include_usage", False)) is not bool:
            raise invalid("stream_options.include_usage must be a boolean.")
        stream = openai_tool_stream if tools else openai_stream
        args = (prompt, selected, response, options.get("include_usage", False), transcript_user)
        if tools:
            return stream_response(stream(*args, tools, api_session_key, files))
        return stream_response(stream(*args, api_session_key, files))

    try:
        reply, calls = await generate_openai_tool_reply(
            prompt, selected, transcript_user, tools, api_session_key, files,
        )
    finally:
        cleanup_image_files(files)
    return response | {
        "object": "chat.completion",
        "choices": [{
            "index": 0,
            "message": ({"role": "assistant", "content": None, "tool_calls": calls} if calls else {
                "role": "assistant", "content": reply,
            }),
            "finish_reason": "tool_calls" if calls else "stop",
        }],
        "usage": openai_usage(prompt, reply),
    }


def anthropic_message(response, content, stop_reason, input_tokens, output_tokens):
    return response | {
        "type": "message", "role": "assistant", "content": content,
        "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }


def anthropic_event(event, **details):
    return as_event({"type": event} | details, event)


async def anthropic_stream(prompt, selected, response, transcript_user):
    yield anthropic_event("message_start", message=anthropic_message(
        response, [], None, estimate_tokens(prompt), 0
    ))
    yield anthropic_event("content_block_start", index=0, content_block={"type": "text", "text": ""})
    text = []
    try:
        async with aclosing(engine.stream_message(
            prompt, selected, transcript_user=transcript_user, transcript_endpoint="/v1/messages",
        )) as output:
            async for delta in output:
                text.append(delta)
                yield anthropic_event("content_block_delta", index=0, delta={"type": "text_delta", "text": delta})
        yield anthropic_event("content_block_stop", index=0)
        yield anthropic_event(
            "message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None},
            usage={"output_tokens": estimate_tokens("".join(text))},
        )
        yield anthropic_event("message_stop")
    except EngineError as error:
        yield as_event(error_body(error, True), "error")


@app.post("/v1/messages")
async def messages(request: Request):
    body = await request_object(request)
    prompt, transcript_user = read_conversation(body, anthropic=True, include_last_user=True)
    model, selected = select_model(body, True)
    response = {"id": f"msg_{uuid4().hex}", "model": model}
    if stream_requested(body):
        return stream_response(anthropic_stream(prompt, selected, response, transcript_user))

    reply, _ = await engine.send_message(
        prompt, model=selected, transcript_user=transcript_user, transcript_endpoint="/v1/messages",
    )
    return anthropic_message(
        response, [{"type": "text", "text": reply}], "end_turn",
        estimate_tokens(prompt), estimate_tokens(reply),
    )


@app.post("/v1/messages/count_tokens")
async def count_tokens(request: Request):
    prompt = read_conversation(await request_object(request), anthropic=True, count_only=True)
    return {"input_tokens": estimate_tokens(prompt)}

