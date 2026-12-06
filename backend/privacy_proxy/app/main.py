# ci: trigger build 2
import asyncio
import os
import re
import secrets
import time
import uuid
import hashlib
from collections import OrderedDict
import httpx
import orjson
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from app.pseudonymizer import pseudonymize, detect_entities
from app.mapping_store import MappingStore
from app.logs import (
    log_sep, log_garnet, log_entity_filter,
    log_in_user, log_out_user, log_no_pii,
    log_in_file, log_out_file, log_large_file, log_out_file_chunked,
    log_file_scan, log_file_pii, log_file_pii_duplicate,
    log_internal, log_privacy_off, log_history_depseudo, log_history_scan, log_ctx_msg,
    log_to_llm, log_from_llm, log_to_user, log_mapping,
    log_self_loop,
    log_health, log_vault_start, log_vault_done, log_vault_skip, log_vault_error,
    log_analyze, log_analyze_result,
    log_error, log_error_passthrough,
    log_session, log_in_user_full, log_out_user_full, log_pseudo_diff,
    log_context_size, log_llm_tokens, log_garnet_out, log_stream_done,
    log_privacy_audit, log_file_delta,
    log_reasoning_effort,
)

# ponytail: regex covers gpt-5.x, gpt-6.x, ... automatically — no manual updates needed
_RESPONSES_API_RE = re.compile(r"^gpt-[5-9]")

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
OPENAI_API_URL = os.getenv("OPENAI_API_URL", "https://api.openai.com/v1")

SYSTEM_PROMPT_MARKERS = [
    "### Task:", "### Guidelines:", "### Output:",
    "JSON format:", "follow_ups",
    "Generate a concise",
    "Generate 1-3 broad tags",
    "categorizing the main themes",
    "Generate a hypothetical",
    "Suggest 3-5 relevant follow-up",
]


class ORJSONResponse(Response):
    media_type = "application/json"
    def render(self, content) -> bytes:
        return orjson.dumps(content)


app = FastAPI(default_response_class=ORJSONResponse)
_http_client = httpx.AsyncClient(timeout=120.0)
store = MappingStore(ttl=3600)
_PSEUDO_MAX = int(os.getenv("PSEUDO_CACHE_MAX", "5000"))
pseudo_cache: "OrderedDict[tuple[str, str, str], str]" = OrderedDict()


def extract_text_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text", ""))
                elif block.get("type") == "thinking":
                    # ponytail: Mistral streams reasoning as nested text blocks; flatten into stream.
                    parts.append(extract_text_content(block.get("thinking", "")))
        return " ".join(p for p in parts if p)
    return str(content)


def ocr_scan(data_url, session_id="", enabled_types=None):
    # ponytail: observation only — Tesseract reads the image, GLiNER previews what would be replaced.
    try:
        import base64, io
        import pytesseract
        from PIL import Image
    except Exception as e:
        print("[IMG OCR] import_fail=" + repr(e), flush=True)
        return
    if not isinstance(data_url, str) or not data_url.startswith("data:image/"):
        return
    try:
        _, b64 = data_url.split(",", 1)
        img = Image.open(io.BytesIO(base64.b64decode(b64)))
        data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
    except Exception as e:
        print("[IMG OCR] fail=" + repr(e), flush=True)
        return
    words = [w for w in data.get("text", []) if w and w.strip()]
    confs = [int(c) for c, w in zip(data.get("conf", []), data.get("text", [])) if w and w.strip() and str(c).lstrip("-").isdigit()]
    flat = " ".join(words)[:300]
    avg = (sum(confs) // len(confs)) if confs else 0
    print("[IMG OCR] session=" + str(session_id) + " words=" + str(len(words)) + " conf_avg=" + str(avg) + " text=" + repr(flat), flush=True)

    if not flat:
        return
    try:
        entities = detect_entities(flat, enabled_types=enabled_types)
    except Exception as e:
        print("[IMG PII] detect_fail=" + repr(e), flush=True)
        return
    preview = [(e.get("type"), flat[e.get("start", 0):e.get("end", 0)]) for e in entities]
    print("[IMG PII] session=" + str(session_id) + " entities=" + str(len(entities)) + " would_replace=" + repr(preview), flush=True)


def rebuild_content(original_content, pseudonymized_text: str):
    if isinstance(original_content, str):
        return pseudonymized_text
    if isinstance(original_content, list):
        result = []
        for block in original_content:
            if isinstance(block, dict) and block.get("type") == "text":
                result.append({"type": "text", "text": pseudonymized_text})
            else:
                result.append(block)
        return result
    return pseudonymized_text


# ponytail: in-memory index of file:* mapping tokens across all sessions.
# Replaces per-turn Redis KEYS/SCAN. Hydrated lazily from Redis on first proxy() call.
# Drift on session expiry is cosmetic (privacy badge count only) — accepted trade-off.
_file_tokens: set[str] = set()
_file_breakdown: dict[str, int] = {}
_file_index_ready = False


def _register_file_tokens(new_tokens):
    for token in new_tokens:
        if token in _file_tokens:
            continue
        _file_tokens.add(token)
        prefix = token.rsplit("_", 1)[0]
        _file_breakdown[prefix] = _file_breakdown.get(prefix, 0) + 1


def _ensure_file_index():
    global _file_index_ready
    if _file_index_ready:
        return
    _file_index_ready = True
    try:
        from app.mapping_store import _redis_client
        if _redis_client:
            for rkey in _redis_client.scan_iter(match="garnet:mapping:file:*", count=200):
                raw = _redis_client.get(rkey)
                if raw:
                    import json as _json
                    _register_file_tokens(_json.loads(raw).keys())
    except Exception:
        pass


async def _pseudo_with_cache(text: str, session_id: str, enabled_types) -> str:
    if not text:
        return text
    types_key = ",".join(sorted(enabled_types or []))
    key = (session_id, hashlib.md5(text.encode("utf-8")).hexdigest(), types_key)
    hit = pseudo_cache.get(key)
    if hit is not None:
        pseudo_cache.move_to_end(key)
        return hit
    out = await asyncio.to_thread(pseudonymize, text, session_id, store.get_store(), enabled_types=enabled_types)
    pseudo_cache[key] = out
    if len(pseudo_cache) > _PSEUDO_MAX:
        pseudo_cache.popitem(last=False)
    return out


def _depseudo(text: str, mapping: dict) -> str:
    for token in sorted(mapping.keys(), key=len, reverse=True):
        text = text.replace(token, mapping[token])
        # ponytail: gpt-4 drops or escapes the separator underscore — match both variants
        parts = token.rsplit("_", 1)
        if len(parts) == 2:
            text = text.replace("".join(parts), mapping[token])
            text = text.replace(f"{parts[0]}\\_{parts[1]}", mapping[token])
    return text


# safe depseudonymization boundary — avoid splitting a token like "PERSON_abc123" across chunks
def split_at_safe_boundary(buffer: str):
    TOKEN_NAMES = ['PERSON', 'ORGANIZATION', 'EMAIL_ADDRESS', 'IBAN_CODE', 'PHONE_NUMBER', 'ID', 'LOCATION']
    partial_pattern = r'(PERSON|ORGANIZATION|EMAIL_ADDRESS|IBAN_CODE|PHONE_NUMBER|ID|LOCATION)_[a-f0-9]{0,7}$'

    for token in TOKEN_NAMES:
        for length in range(1, len(token) + 1):
            prefix = token[:length]
            if buffer.endswith(prefix):
                safe = buffer[:-len(prefix)]
                return safe, buffer[len(safe):]

    if re.search(partial_pattern, buffer):
        match = re.search(partial_pattern, buffer)
        safe = buffer[:match.start()]
        return safe, buffer[match.start():]

    return buffer, ""


def detect_internal_type(content: str) -> str:
    if "follow_ups" in content:
        return "follow_ups"
    if "Generate a concise" in content and "title" in content:
        return "title_gen"
    if "Generate 1-3 broad tags" in content or "categorizing the main themes" in content:
        return "tags_gen"
    if "search_query" in content or "Generate a hypothetical" in content:
        return "search_query"
    return "internal"


# dead code: x-garnet-queryexpand header no longer sent by UI
# async def expand_query(question: str, openai_url: str, auth_header: str) -> list[str]:
#     if not question or not auth_header:
#         return []
#     prompt = (
#         "You are a search query generator for a private company knowledge base.\n"
#         "Generate 3 short alternative search queries, one per line.\n\n"
#         f"Question: {question}"
#     )
#     try:
#         async with httpx.AsyncClient() as client:
#             resp = await client.post(
#                 f"{openai_url.rstrip('/')}/chat/completions",
#                 headers={"Authorization": auth_header, "Content-Type": "application/json"},
#                 json={"model": "gpt-4o-mini", "stream": False,
#                       "messages": [{"role": "user", "content": prompt}],
#                       "temperature": 0.3, "max_tokens": 150},
#                 timeout=15.0
#             )
#         if resp.status_code != 200:
#             return []
#         text = orjson.loads(resp.content)["choices"][0]["message"]["content"].strip()
#         variants = [v.strip("-•* \t\"'") for v in text.split("\n") if v.strip()]
#         return [v for v in variants if v and len(v) > 3][:3]
#     except Exception:
#         return []

async def stream_with_depseudo(response_stream, mapping, pseudonymized_prompt, session_id, url, model, file_entity_count=0, garnet_breakdown=None, variants=None, t0=None, laya_selected_model=None):
    # ponytail: v0.13.4 middleware skips any SSE line without `data:` prefix. Our
    # synthetic garnet metadata chunk (type=pseudonymized_prompt) previously went
    # through raw — v0.13.3 was lenient, v0.13.4 drops it → no i-button, no entity UI.
    yield b"data: " + orjson.dumps({
        "pseudonymized_prompt": pseudonymized_prompt or "",
        "file_entity_count": file_entity_count,
        "garnet_breakdown": garnet_breakdown or {},
        "query_variants": variants or [],
        **({"picked_model": laya_selected_model} if laya_selected_model else {}),
    }) + b"\n\n"

    buffer = ""
    first_chunk = True
    first_out = True
    ttft_s = 0.0
    chunk_count = 0
    total_out_chars = 0
    input_tokens = 0
    output_tokens = 0
    async for raw_chunk in response_stream:
        for chunk in raw_chunk.split(b"\n"):
            if not chunk:
                continue
            if chunk.startswith(b"data: "):
                raw = chunk[6:].strip()
            else:
                raw = chunk.strip()

            if raw == b"[DONE]":
                break

            try:
                parsed = orjson.loads(raw)
                # capture token usage — OpenAI, Anthropic OpenAI-compat, and Anthropic native formats
                usage = parsed.get("usage") or {}
                if usage.get("input_tokens"):
                    input_tokens = usage["input_tokens"]
                if usage.get("output_tokens"):
                    output_tokens = usage["output_tokens"]
                if usage.get("prompt_tokens"):
                    input_tokens = usage["prompt_tokens"]
                if usage.get("completion_tokens"):
                    output_tokens = usage["completion_tokens"]
                # Anthropic native: message_start carries input_tokens in message.usage
                chunk_type = parsed.get("type", "")
                if chunk_type == "message_start":
                    msg_usage = parsed.get("message", {}).get("usage", {})
                    if msg_usage.get("input_tokens"):
                        input_tokens = msg_usage["input_tokens"]
                # Anthropic native: message_delta carries output_tokens in usage
                if chunk_type == "message_delta":
                    delta_usage = parsed.get("usage", {})
                    if delta_usage.get("output_tokens"):
                        output_tokens = delta_usage["output_tokens"]

                chunk_text = parsed["choices"][0]["delta"].get("content", "")
                if not isinstance(chunk_text, str):
                    chunk_text = extract_text_content(chunk_text)
                if not chunk_text:
                    continue
            except Exception:
                continue

            if first_chunk:
                ttft_s = (time.perf_counter() - t0) if t0 else 0.0
                log_from_llm(chunk_text, ttft_s)
                first_chunk = False

            buffer += chunk_text
            safe, remainder = split_at_safe_boundary(buffer)

            if safe:
                safe = _depseudo(safe, mapping)
                chunk_count += 1
                total_out_chars += len(safe)
                if first_out:
                    log_garnet_out(safe)
                    first_out = False
                yield b"data: " + orjson.dumps({
                    "choices": [{"delta": {"content": safe}}]
                }) + b"\n\n"

            buffer = remainder

    if buffer:
        buffer = _depseudo(buffer, mapping)
        chunk_count += 1
        total_out_chars += len(buffer)
        if first_out:
            log_garnet_out(buffer)
        yield b"data: " + orjson.dumps({
            "choices": [{"delta": {"content": buffer}}]
        }) + b"\n\n"

    log_stream_done(chunk_count, total_out_chars)
    if input_tokens or output_tokens:
        log_llm_tokens(model, input_tokens, output_tokens)
    log_to_user(len(mapping), ttft_s, (time.perf_counter() - t0) if t0 else 0.0)
    log_privacy_audit(len(mapping), model, ttft_s, (time.perf_counter() - t0) if t0 else 0.0)
    log_sep()
    yield b"data: [DONE]\n\n"


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/vault/scan")
async def vault_scan(request: Request):
    body = await request.json()
    text = body.get("text", "")
    file_id = body.get("file_id")
    privacy_enabled = body.get("privacy_proxy", True)

    if not text:
        log_vault_error("text")
        return ORJSONResponse({"error": "text required"})
    if not file_id:
        log_vault_error("file_id")
        return ORJSONResponse({"error": "file_id required"})

    if not privacy_enabled:
        log_vault_skip(file_id)
        return ORJSONResponse({
            "file_id": file_id,
            "session_id": f"file:{file_id}",
            "pseudonymized_text": text,
            "entity_count": 0,
            "entity_breakdown": {},
            "preview": {"before": text[:500], "after": text[:500]}
        })

    enabled_header = request.headers.get("x-garnet-entities", "")
    enabled_types = [e.strip() for e in enabled_header.split(",") if e.strip()] if enabled_header else None

    session_id = f"file:{file_id}"
    log_vault_start(file_id, session_id, enabled_types)

    existing_keys_before = set(store.get_store().get(session_id, {}).keys())
    pseudonymized = await asyncio.to_thread(pseudonymize, text, session_id, store.get_store(), enabled_types=enabled_types)
    new_keys = set(store.get_store().get(session_id, {}).keys()) - existing_keys_before

    report = {}
    for token in new_keys:
        prefix = token.rsplit("_", 1)[0]
        report[prefix] = report.get(prefix, 0) + 1

    _register_file_tokens(new_keys)
    log_vault_done(file_id, len(new_keys), report)

    return ORJSONResponse({
        "file_id": file_id,
        "session_id": session_id,
        "pseudonymized_text": pseudonymized,
        "entity_count": len(new_keys),
        "entity_breakdown": report,
        "preview": {"before": text[:500], "after": pseudonymized[:500]},
    })


@app.post("/analyze")
async def analyze(request: Request):
    body = await request.json()
    text = body.get("text", "")
    language = body.get("language")

    if not text:
        return JSONResponse({"entities": []})

    enabled_header = request.headers.get("x-garnet-entities", "")
    enabled_types = [e.strip() for e in enabled_header.split(",") if e.strip()] if enabled_header else None

    log_analyze(language, enabled_types, text)
    entities = detect_entities(text, language, enabled_types=enabled_types)
    log_analyze_result(len(entities), [e.get("type") for e in entities])

    return JSONResponse({"entities": entities})


@app.get("/openai/api/tags")
async def ollama_tags():
    response = await _http_client.get(f"{OLLAMA_URL}/api/tags", timeout=30.0)
    return Response(
        content=response.content,
        status_code=response.status_code,
        media_type="application/json",
    )


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy(request: Request, path: str):
    t0 = time.perf_counter()
    request_id = uuid.uuid4().hex[:8]
    user_id = request.headers.get("x-garnet-user-id", "anon")
    body = None
    if request.method in ("POST", "PUT"):
        body = await request.json()

    is_openai = path.startswith("openai/")
    actual_path = path[len("openai/"):] if is_openai else path
    is_chat = actual_path in ("v1/chat/completions", "api/chat", "v1/completions", "chat/completions")

    privacy_enabled = True
    pseudonymized_user_message = None
    session_id = "default"
    _laya_provider_key = None
    file_entity_count = 0
    garnet_breakdown = {}
    query_expand = request.headers.get("x-garnet-queryexpand", "").lower() == "true"
    variants = []

    if body:
        privacy_enabled = body.pop("privacy_proxy", True)

    if is_openai:
        openai_url = request.headers.get("x-openai-base-url", OPENAI_API_URL)
        if "privacy-proxy" in openai_url or "localhost:8080" in openai_url:
            auth = request.headers.get("authorization", "")
            model_name = (body or {}).get("model", "").lower()
            if "sk-ant-" in auth:
                openai_url = "https://api.anthropic.com/v1"
            elif "AIza" in auth or "gemini" in model_name:
                openai_url = "https://generativelanguage.googleapis.com/v1beta/openai"
            elif "gsk-" in auth or "groq" in model_name:
                openai_url = "https://api.groq.com/openai/v1"
            elif "sk-or-" in auth:
                openai_url = "https://openrouter.ai/api/v1"
            else:
                openai_url = OPENAI_API_URL
            log_self_loop(openai_url)
        url = f"{openai_url.rstrip('/')}/{actual_path}"
    else:
        url = f"{OLLAMA_URL}/{actual_path}"

    if is_chat and body:
        if is_openai:
            caller_wants_stream = body.get("stream", True)
            body["stream"] = caller_wants_stream if caller_wants_stream is False else True
        else:
            body["stream"] = False

        messages = body.get("messages", [])
        model = body.get("model", "unknown")
        laya_selected_model = None

        # ponytail: resolve session_id BEFORE laya_pick so Jev gets the real conversation id
        session_id = (
            body.get("chat_id")
            or (messages[0].get("id") if messages else None)
            or f"anon-{secrets.token_hex(6)}"
        )
        body.pop("chat_id", None)

        _auto_fallbacks: list[str] = []
        _or_fallback_url: str = url  # used by quota-retry to rebuild attempt for fallbacks
        if model in ("auto", "openrouter/auto"):
            from app.router import laya_pick, resolve_provider
            router_pool = body.pop("router_pool", None)
            async with httpx.AsyncClient() as _rc:
                model, _auto_fallbacks = await laya_pick(messages, _rc, pool=router_pool, session_id=session_id)
                provider_conn = await resolve_provider(model, _rc)
            laya_selected_model = model
            if provider_conn:
                _provider_base, _laya_provider_key = provider_conn
                body["model"] = model.split("/", 1)[1] if "/" in model else model
                url = f"{_provider_base.rstrip('/')}/{actual_path}"
            else:
                body["model"] = model
                # ponytail: stay on OR — cap max_tokens to avoid 402
                _or_max = int(os.getenv("OPENROUTER_MAX_TOKENS", "4096"))
                body["max_tokens"] = min(body.get("max_tokens") or _or_max, _or_max)
        first_msg = extract_text_content(messages[0].get("content", "")) if messages else ""

        if is_openai and "api.openai.com" in url:
            if "max_tokens" in body:
                body["max_completion_tokens"] = body.pop("max_tokens")
            if body.get("tools") and "reasoning_effort" in body:
                body.pop("reasoning_effort")

        use_responses_api = is_openai and "api.openai.com" in url and bool(_RESPONSES_API_RE.match(model))
        if use_responses_api:
            url = url.replace("/v1/chat/completions", "/v1/responses")
            msgs = body.pop("messages", [])
            system_parts = [m for m in msgs if m.get("role") == "system"]
            if system_parts:
                body["instructions"] = system_parts[0].get("content", "")
            def _remap_content(content):
                if not isinstance(content, list):
                    return content
                out = []
                for block in content:
                    t = block.get("type") if isinstance(block, dict) else None
                    if t == "text":
                        out.append({**block, "type": "input_text"})
                    elif t == "image_url":
                        url = block.get("image_url", {}).get("url", "")
                        ocr_scan(url, session_id)
                        out.append({"type": "input_image", "image_url": url})
                    else:
                        out.append(block)
                return out
            # ponytail: Responses API only accepts roles {user, assistant, system, developer}.
            # Drop 'tool' role messages (RAG/memory results) — losing tool context but keeping chat alive.
            # Also strip Chat-Completions-only fields (tool_calls, tool_call_id, name, function_call)
            # and coerce null content → "" (Responses rejects null; CC tolerated).
            _allowed_roles = {"user", "assistant", "developer"}
            body["input"] = [
                {"role": m.get("role"), "content": _remap_content(m.get("content") or "")}
                for m in msgs if m.get("role") in _allowed_roles
            ]
            body.pop("max_completion_tokens", None)
            if "max_tokens" in body:
                body["max_output_tokens"] = body.pop("max_tokens")
            # ponytail: Responses API wants reasoning.effort nested, not flat reasoning_effort
            if "reasoning_effort" in body:
                effort = body.pop("reasoning_effort")
                body["reasoning"] = {"effort": effort}
                log_reasoning_effort(effort)
            if "response_format" in body:
                rf = body.pop("response_format")
                if rf.get("type") == "json_schema":
                    js = rf.get("json_schema", {})
                    body["text"] = {"format": {
                        "type": "json_schema",
                        "name": js.get("name", "output"),
                        "schema": js.get("schema", {}),
                        "strict": js.get("strict", True),
                    }}
            for f in ("stream_options", "top_p", "frequency_penalty", "presence_penalty",
                      "logprobs", "top_logprobs", "n", "tools", "tool_choice", "reasoning_effort"):
                body.pop(f, None)

        if "groq" in url:
            provider_label = "groq"
        elif "gemini" in url or "googleapis" in url:
            provider_label = "gemini"
        elif "ollama" in url or "11434" in url:
            provider_label = "ollama"
        elif "anthropic" in url:
            provider_label = "anthropic"
        else:
            provider_label = "openai"

        log_sep()
        log_garnet(session_id, provider_label, privacy_enabled, model, actual_path)
        log_session(request_id, user_id, session_id)
        if query_expand:
            print(f"[QUERY EXPAND] header detected → expansion ON")

        enabled_header = request.headers.get("x-garnet-entities", "")
        enabled_types = [e.strip() for e in enabled_header.split(",") if e.strip()] if enabled_header else None
        if enabled_types:
            log_entity_filter(enabled_types)

        # NOTE: excludes messages[-1]; last message handled by block below.
        if messages and privacy_enabled:
            hist_pseudo_count = 0
            skipped_empty = 0
            skipped_system = 0
            scanned = 0
            for i, msg in enumerate(messages[:-1]):
                scanned += 1
                content = msg.get("content")
                text = extract_text_content(content)
                _text = text or ""
                has_pseudo = any(tok in _text for tok in ("PERSON_", "ORGANIZATION_", "EMAIL_ADDRESS_", "IBAN_CODE_", "PHONE_NUMBER_", "LOCATION_", "ID_"))
                log_ctx_msg(i, msg.get("role"), len(_text), has_pseudo, _text[:120])
                if not text:
                    skipped_empty += 1
                    continue
                if has_pseudo:
                    continue
                if any(marker in text for marker in SYSTEM_PROMPT_MARKERS):
                    skipped_system += 1
                    continue
                out = await _pseudo_with_cache(text, session_id, enabled_types)
                if out != text:
                    msg["content"] = rebuild_content(content, out)
                    hist_pseudo_count += 1
            log_history_scan(scanned, hist_pseudo_count, skipped_empty, skipped_system)
            if hist_pseudo_count > 0:
                log_history_depseudo(hist_pseudo_count)

        if messages:
            last_message = messages[-1]
            original_content = last_message["content"]
            original_content_text = extract_text_content(original_content)

            has_rag_context = (
                "<context>" in original_content_text or
                "<source" in original_content_text or
                "{{CONTEXT}}" in original_content_text or
                any(
                    "<source" in str(m.get("content", "")) or
                    "<context>" in str(m.get("content", ""))
                    for m in messages
                )
            )
            is_system_prompt = not has_rag_context and any(marker in original_content_text for marker in SYSTEM_PROMPT_MARKERS)

            if not privacy_enabled:
                log_privacy_off()
                print(f"[PSEUDO VERDICT] ❌ SKIPPED — privacy=OFF | preview={original_content_text[:160]!r}", flush=True)

            elif is_system_prompt:
                internal_type = detect_internal_type(original_content_text)
                log_internal(internal_type)
                print(f"[PSEUDO VERDICT] ❌ SKIPPED — classified as INTERNAL ({internal_type}) | preview={original_content_text[:200]!r}", flush=True)
                pseudonymized_user_message = original_content_text

            elif last_message.get("role") in ("user", "system", "developer"):
                log_in_user(original_content_text)
                log_in_user_full(original_content_text)

                existing_keys_before = set(store.get_store().get(session_id, {}).keys())

                last_msg_index = len(messages) - 1
                file_msgs_scanned = 0
                for i, msg in enumerate(messages):
                    role = msg.get("role", "")
                    content = msg.get("content", "")
                    if role == "assistant":
                        continue
                    if role == "user" and i == last_msg_index:
                        continue
                    content_text = extract_text_content(content)
                    has_rag = "<context>" in content_text or "{{CONTEXT}}" in content_text or "<source" in content_text
                    if not has_rag:
                        continue

                    log_in_file(role, len(content_text), content_text)
                    print(f"[FILE INPUT] role={role} chars={len(content_text)} | preview={content_text[:200]!r}", flush=True)

                    if len(content_text) > 50000:
                        chunk_size = 10000
                        overlap = 200
                        chunks = [
                            content_text[max(0, i - overlap):i + chunk_size]
                            for i in range(0, len(content_text), chunk_size)
                        ]
                        log_large_file(len(content_text), len(chunks))
                        pseudo_chunks = list(await asyncio.gather(*[
                            asyncio.to_thread(pseudonymize, c, session_id, store.get_store(), enabled_types=enabled_types)
                            for c in chunks
                        ]))
                        pseudo = "".join(pseudo_chunks)
                        msg["content"] = rebuild_content(msg["content"], pseudo)
                        log_out_file_chunked(len(chunks), len(pseudo))
                        continue

                    try:
                        pseudonymized_text = await asyncio.to_thread(
                            pseudonymize, content_text, session_id, store.get_store(), enabled_types=enabled_types
                        )
                        msg["content"] = rebuild_content(content, pseudonymized_text)
                        log_out_file(pseudonymized_text)
                        log_file_delta(len(content_text), len(pseudonymized_text))
                        changed = pseudonymized_text != content_text
                        verdict = "✅ APPLIED" if changed else "⚪ NO PII FOUND"
                        print(f"[FILE PSEUDO VERDICT] {verdict} chars={len(content_text)}→{len(pseudonymized_text)}", flush=True)
                        # ponytail: show every line that got rewritten so pseudo is visible, not just template header
                        if changed:
                            orig_lines = content_text.splitlines()
                            new_lines  = pseudonymized_text.splitlines()
                            print(f"[FILE PSEUDO VERDICT] diff (lines with PII replaced):", flush=True)
                            shown = 0
                            for i, (o, n) in enumerate(zip(orig_lines, new_lines)):
                                if o != n:
                                    print(f"  L{i:3d} BEFORE: {o[:200]}", flush=True)
                                    print(f"  L{i:3d} AFTER : {n[:200]}", flush=True)
                                    shown += 1
                                    if shown >= 10:
                                        print(f"  (… +{sum(1 for a,b in zip(orig_lines, new_lines) if a!=b)-shown} more changed lines)", flush=True)
                                        break
                        file_msgs_scanned += 1
                    except Exception as e:
                        log_error(f"file pseudonymization failed: {e} — skipping chunk")
                        print(f"[FILE PSEUDO VERDICT] ❌ FAILED | err={e}", flush=True)
                        continue

                if file_msgs_scanned > 0:
                    await store.get_store().flush(session_id)
                    log_file_scan(file_msgs_scanned)

                new_keys = set(store.get_store().get(session_id, {}).keys()) - existing_keys_before
                file_entity_count = len(new_keys)

                _ensure_file_index()
                if file_entity_count == 0:
                    file_entity_count = len(_file_tokens)
                garnet_breakdown = dict(_file_breakdown)

                if file_entity_count > 0:
                    log_file_pii(file_entity_count, garnet_breakdown)
                else:
                    if file_msgs_scanned > 0:
                        log_file_pii_duplicate()

                try:
                    pseudonymized_text = await asyncio.to_thread(
                        pseudonymize, original_content_text, session_id, store.get_store(), enabled_types=enabled_types
                    )
                    last_message["content"] = rebuild_content(original_content, pseudonymized_text)
                    pseudonymized_user_message = pseudonymized_text
                    if pseudonymized_user_message != original_content_text:
                        log_out_user(pseudonymized_user_message)
                        log_out_user_full(pseudonymized_user_message)
                        _n_replaced = sum(1 for t in store.get_store().get(session_id, {}) if t in pseudonymized_user_message)
                        _types = list({t.rsplit("_", 1)[0] for t in store.get_store().get(session_id, {}) if t in pseudonymized_user_message})
                        log_pseudo_diff(len(original_content_text), len(pseudonymized_user_message), _n_replaced, _types)
                        print(f"[USER PSEUDO VERDICT] ✅ APPLIED | before[:200]={original_content_text[:200]!r}", flush=True)
                        print(f"[USER PSEUDO VERDICT] after[:200]={pseudonymized_user_message[:200]!r}", flush=True)
                    else:
                        log_no_pii()
                        print(f"[USER PSEUDO VERDICT] ⚪ NO PII in user msg | preview={original_content_text[:160]!r}", flush=True)
                    await store.get_store().flush(session_id)
                except Exception as e:
                    log_error(f"user pseudonymization failed: {e} — forwarding raw")
                    pseudonymized_user_message = original_content_text
                    last_message["content"] = original_content

                # dead code: query expansion removed (header never sent by UI)
                # if query_expand and has_rag_context:
                #     variants = await expand_query(original_content_text, _expand_url, auth_header)

        if body:
            _msgs = body.get("messages", [])
            _total_chars = sum(len(extract_text_content(m.get("content", ""))) for m in _msgs)
            log_context_size(len(_msgs), _total_chars)
            # ponytail: dump what actually goes to LLM — proves pseudo at the wire
            print(f"[→ LLM PAYLOAD] model={body.get('model')} messages={len(_msgs)} total={_total_chars} chars", flush=True)
            for _i, _m in enumerate(_msgs):
                _c = extract_text_content(_m.get("content", ""))
                _role = _m.get("role", "?")
                # show first 400 chars + any line containing a pseudo token
                print(f"  msg[{_i}] role={_role} len={len(_c)} preview={_c[:400]!r}", flush=True)
                token_lines = [l for l in _c.splitlines() if any(t in l for t in ("PERSON_", "EMAIL_ADDRESS_", "PHONE_NUMBER_", "IBAN_CODE_", "LOCATION_", "ORGANIZATION_"))]
                if token_lines:
                    print(f"  msg[{_i}] pseudo-tokens found on {len(token_lines)} line(s):", flush=True)
                    for _tl in token_lines[:5]:
                        print(f"    → {_tl[:220]}", flush=True)
        log_to_llm(url, model, int((time.perf_counter() - t0) * 1000))

    if is_openai:
        forward_headers = {
            k: v for k, v in request.headers.items()
            if k.lower() in ("authorization", "content-type", "openai-organization", "x-openai-base-url")
        }
        if _laya_provider_key:
            forward_headers["authorization"] = f"Bearer {_laya_provider_key}"
        if "anthropic.com" in url:
            auth = forward_headers.pop("authorization", "")
            api_key = auth.removeprefix("Bearer ").strip()
            forward_headers["x-api-key"] = api_key
            forward_headers.setdefault("anthropic-version", "2023-06-01")
    else:
        forward_headers = {}

    if is_chat and body and not is_openai:
        response = await _http_client.request(
            method=request.method,
            url=url,
            json=body,
            headers=forward_headers,
            timeout=120.0
        )
        try:
            result = orjson.loads(response.content)
            content = result.get("message", {}).get("content", "")

            session_mapping = dict(store.get_store().get(session_id, {}))
            if privacy_enabled:
                for key, mapping in store._store.items():
                    if key.startswith("file:"):
                        session_mapping.update(mapping)

            content = _depseudo(content, session_mapping)

            result["message"]["content"] = content
            result["pseudonymized_prompt"] = pseudonymized_user_message or ""
            result["file_entity_count"] = file_entity_count
            result["query_variants"] = variants or []

            log_to_user(len(session_mapping), 0.0, time.perf_counter() - t0)
            log_sep()

            # Return SSE so Open WebUI passes it through (preserving pseudonymized_prompt).
            # ORJSONResponse was stripped by OWU's SSE conversion layer.
            _meta = orjson.dumps({
                "pseudonymized_prompt": result["pseudonymized_prompt"],
                "file_entity_count": file_entity_count,
                "query_variants": variants or [],
            }).decode()
            _chunk = orjson.dumps({
                "id": f"chatcmpl-{uuid.uuid4().hex}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            }).decode()

            async def _ollama_sse():
                yield f"data: {_meta}\n\n"
                yield f"data: {_chunk}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(_ollama_sse(), media_type="text/event-stream")

        except Exception as e:
            log_error(f"Ollama depseudo failed: {e} | raw={response.content[:200]}")
            return Response(content=response.content, status_code=response.status_code)

    if is_chat and body:
        _QUOTA_CODES = {402, 429}
        async def response_stream():
            attempts = [(url, dict(body), dict(forward_headers), model)]
            # queue fallback attempts for auto-router if primary hits quota
            if _auto_fallbacks:
                from app.router import resolve_provider
                async with httpx.AsyncClient() as _rc:
                    for fb_model in _auto_fallbacks[:3]:  # try up to 3 fallbacks
                        fb_body = dict(body)
                        fb_headers = dict(forward_headers)
                        provider_conn = await resolve_provider(fb_model, _rc)
                        if provider_conn:
                            fb_base, fb_key = provider_conn
                            fb_body["model"] = fb_model.split("/", 1)[1] if "/" in fb_model else fb_model
                            fb_url = f"{fb_base.rstrip('/')}/{actual_path}"
                            fb_headers["authorization"] = f"Bearer {fb_key}"
                        else:
                            fb_body["model"] = fb_model
                            _or_max = int(os.getenv("OPENROUTER_MAX_TOKENS", "4096"))
                            fb_body["max_tokens"] = min(fb_body.get("max_tokens") or _or_max, _or_max)
                            fb_url = _or_fallback_url
                        attempts.append((fb_url, fb_body, fb_headers, fb_model))

            for i, (att_url, att_body, att_headers, att_model) in enumerate(attempts):
                async with _http_client.stream(
                    method=request.method,
                    url=att_url,
                    json=att_body,
                    headers=att_headers,
                    timeout=120.0
                ) as resp:
                    if resp.status_code in _QUOTA_CODES and i < len(attempts) - 1:
                        err_body = await resp.aread()
                        log_error(f"[QUOTA FALLBACK] {att_model} → status={resp.status_code} body={err_body[:200]} | retrying next candidate")
                        continue
                    if resp.status_code != 200:
                        err_body = await resp.aread()
                        log_error(f"status={resp.status_code} provider={att_url} body={err_body[:500]}")
                        # ponytail: surface upstream error as SSE chunk so OWU shows it instead of silence
                        try:
                            parsed = orjson.loads(err_body)
                            msg = (parsed.get("error") or {}).get("message") or err_body.decode()[:300]
                        except Exception:
                            msg = err_body.decode(errors="replace")[:300]
                        err_payload = orjson.dumps({"error": {
                            "message": f"upstream {resp.status_code}: {msg}",
                            "type":    "upstream_error",
                            "code":    resp.status_code,
                        }})
                        yield b"data: " + err_payload + b"\n\n"
                        yield b"data: [DONE]\n\n"
                        return
                    if i > 0:
                        print(f"[QUOTA FALLBACK] succeeded with {att_model} after {i} failure(s)", flush=True)
                    async for chunk in resp.aiter_bytes():
                        if chunk:
                            yield chunk
                    return

        session_mapping = dict(store.get_store().get(session_id, {}))
        if privacy_enabled:
            for key, mapping in store._store.items():
                if key.startswith("file:"):
                    session_mapping.update(mapping)

        model = body.get("model", "unknown")
        log_mapping(session_id, len(session_mapping))

        if not body.get("stream", True):
            _resp = await _http_client.request(
                method=request.method,
                url=url,
                json=body,
                headers=forward_headers,
                timeout=60.0,
            )
            result = _resp.json()
            try:
                content = result["choices"][0]["message"]["content"] or ""
                # ponytail: Mistral returns structured list (thinking + text blocks); OWU hooks call .find() on content and crash.
                if not isinstance(content, str):
                    content = extract_text_content(content)
                content = _depseudo(content, session_mapping)
                result["choices"][0]["message"]["content"] = content
            except (KeyError, IndexError, TypeError):
                pass
            log_to_user(len(session_mapping), 0.0, time.perf_counter() - t0)
            return ORJSONResponse(content=result)

        async def convert_responses_stream(source):
            # ponytail: buffer partial SSE lines across HTTP chunks — httpx
            # chunks can split a "data: {...}\n" line mid-JSON, and dropping
            # them silently corrupts the depseudo output (missing chars).
            partial = ""
            def _process(line: str):
                if not line.startswith("data: "):
                    return None
                raw = line[6:]
                if raw == "[DONE]":
                    return b"data: [DONE]\n\n", True
                try:
                    ev = orjson.loads(raw)
                    ev_type = ev.get("type", "")
                    if ev_type == "response.output_text.delta":
                        delta = ev.get("delta", "")
                        payload = orjson.dumps({"choices": [{"delta": {"content": delta}, "index": 0}]})
                        return f"data: {payload.decode()}\n\n".encode(), False
                    if ev_type in ("response.completed", "response.done"):
                        return b"data: [DONE]\n\n", True
                except Exception:
                    return None
                return None

            async for chunk in source:
                if not chunk:
                    continue
                text = partial + chunk.decode("utf-8", errors="replace")
                lines = text.split("\n")
                partial = lines[-1]  # last piece may be incomplete
                for line in lines[:-1]:
                    result = _process(line.strip())
                    if result is None:
                        continue
                    out, done = result
                    yield out
                    if done:
                        return
            if partial.strip():
                result = _process(partial.strip())
                if result is not None:
                    yield result[0]

        src = convert_responses_stream(response_stream()) if use_responses_api else response_stream()
        return StreamingResponse(
            stream_with_depseudo(
                src, session_mapping, pseudonymized_user_message,
                session_id, url, model, file_entity_count, garnet_breakdown,
                variants=variants, t0=t0, laya_selected_model=laya_selected_model
            ),
            media_type="text/event-stream"
        )

    # strip response_format for image generation (gpt-image-1 rejects it)
    if body and "images/generations" in str(url):
        body.pop("response_format", None)
        print(f"[IMAGE GEN] stripped response_format → forwarding to {url}")

    if body:
        response = await _http_client.request(
            method=request.method,
            url=url,
            json=body,
            headers=forward_headers,
            timeout=120.0
        )
    else:
        response = await _http_client.request(
            method=request.method,
            url=url,
            headers=forward_headers,
            timeout=120.0
        )

    if response.status_code != 200:
        log_error_passthrough(response.status_code, url, response.text)

    excluded_headers = {"content-encoding", "content-length", "transfer-encoding"}
    filtered_headers = {
        k: v for k, v in response.headers.items()
        if k.lower() not in excluded_headers
    }
    return Response(
        content=response.content,
        status_code=response.status_code,
        headers=filtered_headers
    )
