"""Optional, explicitly configured model routing with loopback fallback.

The router only changes which OpenAI-compatible endpoint answers a model call.
Identity, memory retrieval, tool selection/execution and Dike approval remain
owned by the existing conversation/core code. Optional primary credentials are
read from explicit environment configuration, not a file or request payload.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import asyncio
from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
import re
import threading
import time
from typing import Any, Iterator
from urllib.parse import urlsplit

import httpx


LOCAL_BASE_URL = "http://127.0.0.1:8080/v1"
LOCAL_MODEL = "local-model"
SERVICE_OUTAGE_STATUS = frozenset({401, 408, 500, 502, 503, 504})
ROUTING_MODES = {"configured"}
LEGACY_MODES = {"", "off", "0", "false", "no", "local", "legacy", "disabled"}

_MEMORY_SECTION = re.compile(
    r"\n*### 메모리 정책.*?(?=\n*### (?:기억을 활용한 답변|출력 스타일 잠금)|\Z)",
    re.S,
)
_WEB_EVIDENCE = re.compile(r"\n*### 웹 검색 참고 자료.*?(?=\n*### |\Z)", re.S)
_AUTH_HEADER = re.compile(r"(?im)\b(proxy-authorization|authorization)\s*[:=]\s*(?:(?:Bearer|Basic)\s+)?[^\s,;]+")
_BEARER = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_KV_SECRET = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|access[_-]?token|refresh[_-]?token|"
    r"api[_-]?key|apikey|auth[_-]?key|subscription[_-]?key|cookie|session[_-]?id|"
    r"비밀번호|인증번호)([\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&}\]\)]+)"
)
_KEY_TOKEN = re.compile(r"(?i)(?<![A-Za-z0-9])(?:cb_|ak_|sk-)[A-Za-z0-9_-]+")
_URL = re.compile(r"https?://[^\s<>\"'`)\]}]+")
_LOCAL_PATH = re.compile(
    r"(?<![\w:/])(?:file://[^\s\"'`<>,;)\]}]+|"
    r"~?/(?:home|Users|tmp|var|opt|srv|mnt|media|run|etc|proc|root|workspace|private)"
    r"(?:/[^\s\"'`<>,;)\]}]*)?|[A-Za-z]:\\[^\s\"'`<>,;)\]}]+)"
)
_SENSITIVE_KEY = re.compile(
    r"(?i)(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|auth|cookie|session)"
)
_FREE_FORM_ARG_KEYS = {
    "body", "content", "text", "prompt", "message", "data", "payload",
    "input", "output", "raw", "html", "markdown", "note", "description",
    "result", "reply", "stdout", "stderr", "script",
}
_MEMORY_SECRET = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|apikey|bearer|"
    r"cb_|ak_|sk-|비밀번호|인증번호|비밀)"
)
_DIALOGUE_CUE = re.compile(
    r"(?:그거|그것|그건|그럼|이거|이것|이건|아까|방금|앞서|그\s*조명|그\s*기기|"
    r"그\s*거|그\s*것|같은\s*거|다른\s*거|첫\s*번째|두\s*번째|세\s*번째|네\s*번째|"
    r"다섯\s*번째|[1-5]\s*번|계속|이어서|또\s)"
)
_RECALL_COMMAND = re.compile(r"^/recall(?:\s+(.*))?$", re.I)
_NAS_ONLY = re.compile(
    r"\bnas\s*(?:안|내)?\s*에서\s*(?:만|찾|검색)|\bnas\s*만", re.I
)
_MEMORY_CONFIRM = re.compile(
    r"(?:다고|라고)\s*(?:했지|했었나|했었지|했었어|했나|했어)"
)
_MEMORY_WROTE = re.compile(r"(?:적어|기록해|메모해)\s*(?:두|둔|둬|뒀|놨|놓)")
_MEMORY_LOCATION = re.compile(r"(?:어디|어디에)\s*(?:있었|있었지)")
_TEMPORAL_RECALL = re.compile(
    r"(?:내가\s*전에|전에\s*(?:내가|말한|했던|산|먹|간|본|들은|쓴|"
    r"좋아|정리|적어|기억|두었|둔|뒀))"
)
_MEMORY_DECLINED = re.compile(
    r"기억(?:해\s*둔|된|돼\s*있는|해\s*놓은)?\s*"
    r"(?:내용|것|거|기록|정보|자료)?\s*(?:은|는|을|를|도)?\s*"
    r"(?:읽지|보지|쓰지|찾지|꺼내지|참고하지|조회하지|가져오지)\s*(?:말|마)"
    r"|기억(?:은|을|는)?\s*(?:빼고|말고|없이|제외|안\s*읽고|읽지\s*말고)"
    r"|기억하지\s*(?:말|마)"
    r"|기억(?:나지|하지)?\s*않아도"
)
_FILE_SCOPE_CUE = re.compile(
    r"폴더|파일|사진|이미지|영상|문서|디렉터리|directory|file|photo|image|\bnas\b",
    re.I,
)
_FILE_TARGET_CUE = re.compile(
    r"폴더|파일|사진|이미지|영상|문서|디렉터리|directory|file|photo|image",
    re.I,
)
_FILE_SEARCH_ACTION = re.compile(
    r"찾|검색|어디|정리|목록|열어|보여|확인|뒤져",
    re.I,
)
_FILE_FOLLOWUP_CUE = re.compile(
    r"(?:그|이|저)\s*(?:폴더|파일|사진|이미지|영상|문서|거|것)|"
    r"거기|같은|다른|말고|아까|앞서",
    re.I,
)


class ModelRoutingError(httpx.HTTPError):
    """Routing failure that legacy httpx error handlers can display."""


class ModelRoutingConfigError(ModelRoutingError):
    pass


class ModelContentError(ModelRoutingError):
    """Provider answered but content was missing, empty or unusable."""


class ModelReplyCancelled(ValueError):
    """The requesting Core disconnected or is stopping; do not fall back."""
    def __init__(self):
        super().__init__("MODEL_REPLY_CANCELLED")


_reply_cancel_check = ContextVar("rio_reply_cancel_check", default=None)


@contextmanager
def reply_cancellation(check):
    """Bind a peer-liveness callback to this reply, never to other calls."""
    token = _reply_cancel_check.set(check)
    try:
        yield
    finally:
        _reply_cancel_check.reset(token)


def _check_reply_cancelled():
    check = _reply_cancel_check.get()
    if check is not None and check():
        raise ModelReplyCancelled()


async def _await_reply(awaitable):
    """Close the in-progress HTTP client/stream promptly on peer cancellation."""
    if _reply_cancel_check.get() is None:
        return await awaitable
    task = asyncio.create_task(awaitable)
    try:
        while True:
            _check_reply_cancelled()
            if task.done():
                return task.result()
            await asyncio.wait({task}, timeout=.1)
    finally:
        if not task.done():
            task.cancel()
        # Collect cancellation or completion, without losing the primary error.
        await asyncio.gather(task, return_exceptions=True)


class ModelOutputIncomplete(ModelContentError, ValueError):
    """Provider reported an incomplete output; never mark it successful."""


def check_finish_reason(reason):
    if reason == "length":
        raise ModelOutputIncomplete("MODEL_OUTPUT_TRUNCATED")
    if reason is not None and reason != "stop":
        raise ModelOutputIncomplete("MODEL_OUTPUT_INCOMPLETE")


class StreamInterrupted(ModelRoutingError):
    """Primary stream broke after content was already emitted; do not replay."""


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    model: str
    api_key: str
    timeout: float
    trust_env: bool = True
    absolute_reply_deadline: bool = False


@dataclass(frozen=True)
class RoutingConfig:
    enabled: bool
    primary: Provider | None
    local: Provider
    cooldown: float
    legacy: bool = False


_lock = threading.Lock()
_unavailable_until = 0.0


def reset_routing_state() -> None:
    global _unavailable_until
    with _lock:
        _unavailable_until = 0.0


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _mode() -> str:
    return os.getenv("RIO_MODEL_ROUTING", "").strip().lower()


def routing_enabled() -> bool:
    mode = _mode()
    if mode in LEGACY_MODES:
        return False
    if mode in ROUTING_MODES:
        return True
    raise ModelRoutingConfigError("ROUTING_MODE_INVALID")


def _legacy_provider() -> Provider:
    return Provider(
        "local",
        os.getenv("LLM_BASE_URL", LOCAL_BASE_URL).rstrip("/"),
        os.getenv("LLM_MODEL", LOCAL_MODEL),
        os.getenv("LLM_API_KEY", "not-needed"),
        _env_float("LLM_TIMEOUT", 120.0),
        True,
    )


def _nas_local_provider() -> Provider:
    # Protected routing has an independent loopback-only fallback.
    timeout = _env_float("RIO_LOCAL_LLM_TIMEOUT", 120.0)
    model = os.getenv("RIO_LOCAL_LLM_MODEL", LOCAL_MODEL)
    return Provider("local", LOCAL_BASE_URL, model, "not-needed", timeout, False)


def _configured_primary_provider() -> Provider:
    """Only an explicitly configured HTTPS origin/model may receive public dialogue."""
    base_url = os.getenv("RIO_PRIMARY_LLM_BASE_URL", "").rstrip("/")
    model = os.getenv("RIO_PRIMARY_LLM_MODEL", "").strip()
    key = os.getenv("RIO_PRIMARY_LLM_API_KEY", "").strip()
    try:
        endpoint = urlsplit(base_url)
        valid = (endpoint.scheme == "https" and bool(endpoint.hostname)
                 and endpoint.username is None and endpoint.password is None
                 and not endpoint.query and not endpoint.fragment
                 and not any(ch.isspace() or ord(ch) < 32 for ch in base_url)
                 and len(model) <= 512 and model.isprintable() and bool(key))
    except ValueError:
        valid = False
    if not valid:
        raise ModelRoutingConfigError("PRIMARY_PROVIDER_NOT_CONFIGURED")
    timeout = _env_float("RIO_PRIMARY_LLM_TIMEOUT", 20.0)
    return Provider("primary", base_url, model, key, timeout, False)


def resolve_config(*, local_only=False) -> RoutingConfig:
    mode = _mode()
    if mode in LEGACY_MODES:
        return RoutingConfig(False, None, _legacy_provider(), 0.0, legacy=True)
    if mode not in ROUTING_MODES:
        raise ModelRoutingConfigError("ROUTING_MODE_INVALID")
    return RoutingConfig(
        True,
        None if local_only else _configured_primary_provider(),
        _nas_local_provider(),
        _env_float("RIO_PRIMARY_COOLDOWN", 30.0),
    )

def routing_label() -> str:
    try:
        config = resolve_config()
    except ModelRoutingError:
        return "nas-routing(config-error)"
    if not config.enabled:
        return "legacy-local"
    return "configured-with-local-fallback"


def _headers(provider: Provider) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {provider.api_key}",
        "Content-Type": "application/json",
    }


def _payload(provider: Provider, messages: list[dict[str, str]], *,
             max_tokens: int | None, stream: bool, structured: bool,
             temperature: float | None = None, native: bool = False) -> dict[str, Any]:
    from core.model_harness import profile_for, apply_payload
    profile = profile_for(provider)
    if provider.name == "local":
        from rio_core import completion_payload
        payload = completion_payload(messages, max_tokens=max_tokens)
        payload["stream"] = stream
        if structured:
            payload["temperature"] = 0
        if provider.model:
            payload["model"] = provider.model
        return apply_payload(profile, payload, structured=structured, native=native)

    payload: dict[str, Any] = {
        "model": provider.model,
        "messages": messages,
        "temperature": 0 if structured else (
            temperature if temperature is not None
            else _env_float("RIO_PRIMARY_TEMPERATURE", _env_float("LLM_TEMPERATURE", 0.8))
        ),
        "top_p": _env_float("RIO_PRIMARY_TOP_P", _env_float("LLM_TOP_P", 0.95)),
        "stream": stream,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    else:
        setting = os.getenv(
            "RIO_PRIMARY_LLM_MAX_TOKENS", os.getenv("LLM_MAX_TOKENS", "256")
        ).strip()
        if setting and setting != "provider-default":
            try:
                payload["max_tokens"] = int(setting)
            except ValueError:
                pass
    return apply_payload(profile, payload, structured=structured, native=native)


def _timeout(provider: Provider, override: float | None) -> httpx.Timeout:
    seconds = provider.timeout
    if override and override > 0:
        seconds = min(seconds, override)
    return httpx.Timeout(seconds, connect=min(5.0, seconds))


def _is_outage(error: BaseException) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in SERVICE_OUTAGE_STATUS
    # Do not use httpx.ProtocolError: it also includes client-side LocalProtocolError.
    return isinstance(error, (
        httpx.TimeoutException,
        httpx.NetworkError,
        httpx.RemoteProtocolError,
    ))


def _circuit_open(cooldown: float, clock=time.monotonic) -> bool:
    with _lock:
        return _unavailable_until > clock()


def _record_failure(cooldown: float, clock=time.monotonic) -> None:
    global _unavailable_until
    with _lock:
        _unavailable_until = clock() + max(0.0, cooldown)


def _record_success() -> None:
    global _unavailable_until
    with _lock:
        _unavailable_until = 0.0


def check_response_model(data: Any, model: str) -> None:
    """Require the provider response to name the exact requested model ID.

    Missing or mismatched response metadata is unusable evidence, not a
    successful completion. It is not an outage, so no replay/fallback occurs.
    """
    if not isinstance(data, dict) or data.get("model") != model:
        raise ModelOutputIncomplete("MODEL_RESPONSE_ID_MISMATCH")


def completion_text(data: Any, *, validate: bool = True) -> str:
    try:
        choice = data["choices"][0]
        check_finish_reason(choice.get("finish_reason"))
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        if validate:
            raise ModelContentError("INVALID_CONTENT_SHAPE") from exc
        return ""
    if validate and (not isinstance(content, str) or not content.strip()):
        raise ModelContentError("EMPTY_CONTENT")
    return str(content)


async def _check_reply_status(response, *, local):
    # The server has the actual tokenizer and context length. Do not reject
    # valid Korean/code inputs using an approximate character/token ratio.
    if not local and response.status_code in {400, 413, 422}:
        # Do not retry increasingly expensive remote generation or silently
        # downshift after a server rejects the configured request/budget.
        raise ModelOutputIncomplete("MODEL_PRIMARY_REQUEST_REJECTED")
    if local and response.status_code in {400, 413, 422}:
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            raw.extend(chunk[:max(0,65536-len(raw))])
            if len(raw) >= 65536:
                break
        text = raw.decode("utf-8",errors="replace")
        if re.search(r"context.{0,80}(?:length|size|window|limit|exceed|too long)|"
                     r"(?:exceed|too long|maximum).{0,80}(?:context|n_ctx)|"
                     r"n_ctx|prompt.{0,80}(?:too long|too large|exceed)",
                     text, re.I | re.S):
            raise ModelOutputIncomplete("MODEL_CONTEXT_LIMIT")
    response.raise_for_status()


async def _bounded_reply_response(url, headers, payload, *, seconds, trust_env, local):
    # Absolute wall-time deadline includes connect/write/read, not just an
    # inactivity timeout. A dribbling response cannot keep the worker forever.
    try:
        async with asyncio.timeout(seconds):
            async with httpx.AsyncClient(
                    timeout=httpx.Timeout(seconds, connect=min(5.0, seconds)),
                    trust_env=trust_env) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as response:
                    await _check_reply_status(response, local=local)
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > 2 * 1024 * 1024:
                            raise ModelOutputIncomplete("MODEL_ANSWER_LIMIT")
                        raw.extend(chunk)
                    return json.loads(raw)
    except TimeoutError as exc:
        raise httpx.ReadTimeout("MODEL_REPLY_DEADLINE") from exc


def bounded_reply_response(url, headers, payload, *, seconds, trust_env=True, local=True):
    return asyncio.run(_await_reply(_bounded_reply_response(
        url, headers, payload, seconds=seconds, trust_env=trust_env, local=local)))


def _complete_once(provider: Provider, messages: list[dict[str, str]], *,
                   max_tokens: int | None, structured: bool,
                   timeout: float | None, validate: bool, native_tools=None):
    from core.model_harness import (profile_for, raw_protocol, recoverable_native,
                                    repair_payload)
    profile = profile_for(provider)
    payload = _payload(provider, messages, max_tokens=max_tokens, stream=False,
                       structured=structured, native=native_tools is not None)
    if native_tools is not None:
        if native_tools.schemas:
            payload.update(tools=native_tools.schemas,tool_choice='auto')
        else:
            payload.pop('parallel_tool_calls',None)
        history=native_tools.history_local if provider.name=='local' else native_tools.history_external
        if history:
            payload['messages']=[*messages,*history]
    seconds = min(provider.timeout, timeout) if timeout and timeout > 0 else provider.timeout
    deadline = time.monotonic() + seconds

    def send(body, *, recovery=False):
        _check_reply_cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ModelOutputIncomplete('MODEL_TOOL_RECOVERY_FAILED')
        if provider.absolute_reply_deadline:
            data = bounded_reply_response(
                provider.base_url + "/chat/completions", _headers(provider), body,
                seconds=remaining if recovery else seconds, trust_env=provider.trust_env, local=provider.name=="local")
        else:
            with httpx.Client(timeout=_timeout(provider, remaining if recovery else timeout),
                              trust_env=provider.trust_env) as client:
                response = client.post(provider.base_url + "/chat/completions",
                                        headers=_headers(provider), json=body)
                response.raise_for_status()
                data = response.json()
        check_response_model(data, provider.model)
        return data

    def decode(data):
        choices=data.get('choices',[]) if isinstance(data,dict) else []
        if isinstance(choices,list) and len(choices)==1 and isinstance(choices[0],dict):
            reason=choices[0].get('finish_reason')
            if reason!='tool_calls': check_finish_reason(reason)
            message=choices[0].get('message')
            if isinstance(message,dict) and raw_protocol(profile,message.get('content')):
                raise ModelOutputIncomplete('MODEL_TOOL_FORMAT_INVALID')
        return native_tools.decode(data)

    data = send(payload)
    if native_tools is None:
        return completion_text(data, validate=validate)
    try:
        return decode(data)
    except ValueError:
        if not recoverable_native(profile,data,native_tools):
            raise
    # Exactly one fresh inference, before any proposal has been returned.
    # No exception from this repair may trigger a third attempt/fallback.
    _check_reply_cancelled()
    try:
        data = send(repair_payload(profile,payload), recovery=True)
        return decode(data)
    except ModelReplyCancelled:
        raise
    except (ValueError,httpx.HTTPError) as exc:
        _check_reply_cancelled()
        raise ModelOutputIncomplete('MODEL_TOOL_RECOVERY_FAILED') from exc


def sanitize_external_payload(value: Any, *, schema: bool = False,
                              tool_dict: bool = False) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)[:100]
            if tool_dict and name == "args":
                result[name] = sanitize_external_payload(item, schema=True)
            elif name == "tools" and isinstance(item, list):
                result[name] = [
                    sanitize_external_payload(part, tool_dict=True)
                    for part in item
                ]
            elif schema:
                result[name] = sanitize_external_payload(item, schema=True)
            elif _SENSITIVE_KEY.search(name):
                result[name] = "[비밀]"
            else:
                result[name] = sanitize_external_payload(item)
        return result
    if isinstance(value, list):
        return [
            sanitize_external_payload(item, schema=schema, tool_dict=tool_dict)
            for item in value
        ]
    if isinstance(value, str):
        return sanitize_external_text(value, limit=4000)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return sanitize_external_text(value, limit=4000)

def _sanitize_message_content(content: str) -> str:
    stripped = content.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(content)
        except (ValueError, TypeError):
            return sanitize_external_text(content, limit=8000)
        if isinstance(parsed, (dict, list)):
            return json.dumps(
                sanitize_external_payload(parsed),
                ensure_ascii=False,
                separators=(",", ":"),
            )
    return sanitize_external_text(content, limit=8000)


def _finalize_external_messages(messages: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    projected: list[dict[str, str]] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in {"system", "user", "assistant"}:
            continue
        content = message.get("content", "")
        if not isinstance(content, str):
            content = "" if content is None else str(content)
        clean = _sanitize_message_content(content)
        if clean:
            projected.append({"role": role, "content": clean})
    return projected

PRIMARY_REPLY_DEFAULT = 32768
LOCAL_REPLY_DEFAULT = 4096
PRIMARY_REPLY_MAX = 65536
LOCAL_REPLY_MAX = 8192
PRIMARY_REPLY_TIMEOUT_MAX = 1200.0
LOCAL_REPLY_TIMEOUT_MAX = 120.0
# Core waits for at most one remote attempt and one independent local attempt.
MODEL_REPLY_IPC_TIMEOUT = PRIMARY_REPLY_TIMEOUT_MAX + LOCAL_REPLY_TIMEOUT_MAX + 30.0


def reply_token_budget(provider: str = "local") -> int:
    """Bound output separately for the remote and local model."""
    if provider == "primary":
        raw = os.getenv("RIO_PRIMARY_REPLY_MAX_TOKENS", str(PRIMARY_REPLY_DEFAULT))
        maximum = PRIMARY_REPLY_MAX
    elif provider == "local":
        raw = os.getenv("RIO_LOCAL_REPLY_MAX_TOKENS",
                        os.getenv("RIO_REPLY_MAX_TOKENS", str(LOCAL_REPLY_DEFAULT)))
        maximum = LOCAL_REPLY_MAX
    else:
        raise ValueError("MODEL_REPLY_BUDGET_INVALID")
    try:
        budget = int(raw)
    except ValueError as exc:
        raise ValueError("MODEL_REPLY_BUDGET_INVALID") from exc
    if not 256 <= budget <= maximum:
        raise ValueError("MODEL_REPLY_BUDGET_INVALID")
    return budget


def local_reply_token_budget(messages, requested=None) -> int:
    # The provider owns the real tokenizer/context packing, which may encode
    # Korean and code far more efficiently than UTF-8 byte length. Reserve a
    # small configured context floor without truncating or guessing input.
    # Provider context errors are surfaced explicitly rather than replayed.
    try:
        context = int(os.getenv("RIO_LOCAL_CONTEXT_TOKENS", "8192"))
    except ValueError as exc:
        raise ValueError("MODEL_REPLY_BUDGET_INVALID") from exc
    if not 2048 <= context <= 262144:
        raise ValueError("MODEL_REPLY_BUDGET_INVALID")
    limit = min(reply_token_budget("local"), context - 1024)
    if requested is not None:
        limit = min(limit, requested)
    return limit


def _reply_provider(provider: Provider) -> Provider:
    key, default, maximum = (
        ("RIO_PRIMARY_REPLY_TIMEOUT", 600.0, PRIMARY_REPLY_TIMEOUT_MAX)
        if provider.name == "primary" else
        ("RIO_LOCAL_REPLY_TIMEOUT", 120.0, LOCAL_REPLY_TIMEOUT_MAX)
    )
    return replace(provider, timeout=min(maximum, _env_float(key, default)),
                   absolute_reply_deadline=True)


def _reply_config(config: RoutingConfig):
    return replace(
        config,
        primary=_reply_provider(config.primary) if config.primary is not None else None,
        local=_reply_provider(config.local),
    )


def complete(messages: list[dict[str, str]], *,
             max_tokens: int | None = None,
             structured: bool = False,
             timeout: float | None = None,
             external_messages: list[dict[str, str]] | None = None,
             local_only: bool = False,
             reply: bool = False, native_tools=None):
    """Return one completion, falling back only on unavailable primary."""
    _check_reply_cancelled()
    # An explicitly local request must never depend on a remote credential.
    config = resolve_config(local_only=True) if local_only else resolve_config()
    if reply:
        config = _reply_config(config)
    def local_limit():
        return local_reply_token_budget(messages, max_tokens) if reply else max_tokens
    native_kwargs={} if native_tools is None else {'native_tools':native_tools}
    if not config.enabled:
        return _complete_once(config.local, messages, max_tokens=local_limit(),
                              structured=structured, timeout=timeout, validate=False, **native_kwargs)
    if local_only or _circuit_open(config.cooldown):
        _check_reply_cancelled()
        return _complete_once(config.local, messages, max_tokens=local_limit(),
                              structured=structured, timeout=timeout, validate=True, **native_kwargs)
    assert config.primary is not None
    source = (
        external_messages if external_messages is not None
        else minimize_external_messages(messages)
    )
    primary_messages = _finalize_external_messages(source)
    try:
        primary_limit = (min(reply_token_budget("primary"), max_tokens) if max_tokens is not None
                         else reply_token_budget("primary")) if reply else max_tokens
        answer = _complete_once(config.primary, primary_messages,
                                max_tokens=primary_limit, structured=structured,
                                timeout=timeout, validate=True, **native_kwargs)
    except Exception as error:
        _check_reply_cancelled()  # No remote retry or local fallback on shutdown.
        if not _is_outage(error):
            raise
        _record_failure(config.cooldown)
        return _complete_once(config.local, messages, max_tokens=local_limit(),
                              structured=structured, timeout=timeout, validate=True, **native_kwargs)
    _record_success()
    return answer


async def _async_reply_sse(url, headers, payload, *, seconds, trust_env, local):
    async with httpx.AsyncClient(
            timeout=httpx.Timeout(seconds, connect=min(5.0, seconds)),
            trust_env=trust_env) as client:
        async with client.stream("POST", url, headers=headers, json=payload) as response:
            await _check_reply_status(response, local=local)
            pending = bytearray()
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > 2 * 1024 * 1024:
                    raise ModelOutputIncomplete("MODEL_ANSWER_LIMIT")
                pending.extend(chunk)
                while (position := pending.find(b'\n')) >= 0:
                    line = bytes(pending[:position]).rstrip(b'\r')
                    del pending[:position+1]
                    yield line.decode("utf-8")
            if pending:
                yield bytes(pending).rstrip(b'\r').decode("utf-8")


def bounded_reply_stream_lines(url, headers, payload, *, seconds, trust_env=True, local=True):
    deadline = time.monotonic() + seconds
    with asyncio.Runner() as runner:
        iterator = _async_reply_sse(url, headers, payload,
                                    seconds=seconds, trust_env=trust_env, local=local)
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise httpx.ReadTimeout("MODEL_REPLY_DEADLINE")
                try:
                    line = runner.run(asyncio.wait_for(anext(iterator), timeout=remaining))
                except StopAsyncIteration:
                    return
                except TimeoutError as exc:
                    raise httpx.ReadTimeout("MODEL_REPLY_DEADLINE") from exc
                yield line
        finally:
            runner.run(iterator.aclose())


def _stream_lines(provider, payload, timeout):
    if provider.absolute_reply_deadline:
        seconds = min(provider.timeout, timeout) if timeout and timeout > 0 else provider.timeout
        yield from bounded_reply_stream_lines(
            provider.base_url + "/chat/completions", _headers(provider), payload,
            seconds=seconds, trust_env=provider.trust_env, local=provider.name=="local")
        return
    with httpx.Client(timeout=_timeout(provider, timeout),
                      trust_env=provider.trust_env) as client:
        with client.stream(
            "POST", provider.base_url + "/chat/completions",
            headers=_headers(provider), json=payload,
        ) as response:
            if not 200 <= response.status_code < 300:
                response.read()
                response.raise_for_status()
            yield from response.iter_lines()


def _stream_once(provider: Provider, messages: list[dict[str, str]], *,
                 max_tokens: int | None, timeout: float | None,
                 validate: bool) -> Iterator[str]:
    payload = _payload(provider, messages, max_tokens=max_tokens, stream=True,
                       structured=False)
    completed = False
    emitted = False
    with closing(_stream_lines(provider, payload, timeout)) as lines:
        for line in lines:
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                completed = True
                break
            try:
                event = json.loads(data)
            except json.JSONDecodeError as exc:
                if validate:
                    raise ModelContentError("INVALID_SSE_JSON") from exc
                continue
            if not isinstance(event, dict):
                if validate:
                    raise ModelContentError("INVALID_SSE_EVENT")
                continue
            if event.get("error"):
                if validate:
                    raise ModelContentError("SSE_ERROR_EVENT")
                continue
            if event.get("choices"):
                check_response_model(event, provider.model)
            choices = event.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            text = (choice.get("delta") or {}).get("content")
            if isinstance(text, str) and text:
                emitted = True
                yield text
            if choice.get("finish_reason") is not None:
                check_finish_reason(choice["finish_reason"])
                completed = True
    if not validate:
        return
    if not completed:
        if emitted:
            raise StreamInterrupted("SSE_INCOMPLETE")
        raise ModelContentError("SSE_INCOMPLETE")
    if not emitted:
        raise ModelContentError("EMPTY_STREAM")


def stream_completion(messages: list[dict[str, str]], *,
                      max_tokens: int | None = None,
                      timeout: float | None = None,
                      external_messages: list[dict[str, str]] | None = None,
                      reply: bool = False) -> Iterator[str]:
    """Stream tokens; fallback only before the primary emitted any token."""
    config = resolve_config()
    if reply:
        config = _reply_config(config)
    def local_limit():
        return local_reply_token_budget(messages, max_tokens) if reply else max_tokens
    if not config.enabled:
        yield from _stream_once(config.local, messages, max_tokens=local_limit(),
                                timeout=timeout, validate=False)
        return
    assert config.primary is not None
    if _circuit_open(config.cooldown):
        yield from _stream_once(config.local, messages, max_tokens=local_limit(),
                                timeout=timeout, validate=True)
        return
    source = (
        external_messages if external_messages is not None
        else minimize_external_messages(messages)
    )
    primary_messages = _finalize_external_messages(source)
    emitted = False
    try:
        primary_limit = (min(reply_token_budget("primary"), max_tokens) if max_tokens is not None
                         else reply_token_budget("primary")) if reply else max_tokens
        for chunk in _stream_once(config.primary, primary_messages,
                                  max_tokens=primary_limit, timeout=timeout,
                                  validate=True):
            emitted = True
            yield chunk
    except Exception as error:
        if not _is_outage(error):
            raise
        _record_failure(config.cooldown)
        if emitted:
            # Content already reached the user; replaying local would duplicate it.
            raise StreamInterrupted("PRIMARY_STREAM_INTERRUPTED") from error
        yield from _stream_once(config.local, messages, max_tokens=local_limit(),
                                timeout=timeout, validate=True)
        return
    _record_success()

def _safe_url(raw: str) -> str:
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return "[링크]"
    host = parsed.hostname or ""
    if not host:
        return "[링크]"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{host}{port}{parsed.path or ''}"


def sanitize_external_text(value: Any, *, limit: int = 1200) -> str:
    """Redact credentials, local paths and URL query strings for external use."""
    text = str(value)
    text = _AUTH_HEADER.sub(lambda m: f"{m.group(1)}: [비밀]", text)
    text = _URL.sub(lambda m: _safe_url(m.group(0)), text)
    def redact_kv(match):
        value = match.group(3)
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[0] + "[비밀]" + value[0]
        else:
            value = "[비밀]"
        return f"{match.group(1)}{match.group(2)}{value}"

    text = _KV_SECRET.sub(redact_kv, text)
    text = _BEARER.sub(lambda m: f"{m.group(1)} [비밀]", text)
    text = _KEY_TOKEN.sub("[키]", text)
    text = _LOCAL_PATH.sub("[로컬 경로]", text)
    text = "".join(c for c in text if c.isprintable() or c in "\n\t")
    return text[:limit]


def safe_arguments(value: Any, *, depth: int = 0) -> Any:
    """Allow only shallow non-sensitive scalar tool arguments for external use."""
    if isinstance(value, dict):
        if depth > 0:
            return "[중첩 생략]"
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)[:80]
            if name.lower() in _FREE_FORM_ARG_KEYS:
                continue
            if _SENSITIVE_KEY.search(name):
                result[name] = "[비밀]"
            elif isinstance(item, (int, float, bool)) or item is None:
                result[name] = item
            elif isinstance(item, str):
                result[name] = sanitize_external_text(item, limit=200)
            elif isinstance(item, list):
                result[name] = [
                    sanitize_external_text(part, limit=200)
                    if isinstance(part, str) else part
                    for part in item
                    if isinstance(part, (str, int, float, bool)) or part is None
                ]
            else:
                result[name] = "[중첩 생략]"
        return result
    if isinstance(value, list):
        return [
            sanitize_external_text(item, limit=200) if isinstance(item, str) else item
            for item in value
            if isinstance(item, (str, int, float, bool)) or item is None
        ]
    if isinstance(value, str):
        return sanitize_external_text(value, limit=200)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return sanitize_external_text(value, limit=200)


def safe_tool_schema(value: Any) -> Any:
    """Preserve all public tool argument names and compact schema values."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)[:80]
            if isinstance(item, str):
                result[name] = sanitize_external_text(item, limit=80)
            elif isinstance(item, list):
                result[name] = [
                    sanitize_external_text(part, limit=80)
                    if isinstance(part, str) else part
                    for part in item
                    if isinstance(part, (str, int, float, bool)) or part is None
                ]
            elif isinstance(item, dict):
                result[name] = safe_tool_schema(item)
            elif isinstance(item, (int, float, bool)) or item is None:
                result[name] = item
            else:
                result[name] = sanitize_external_text(item, limit=80)
        return result
    return safe_arguments(value)

def needs_dialogue_context(text: str) -> bool:
    return bool(_DIALOGUE_CUE.search(str(text or "")))


def memory_record_is_sensitive(item: Any) -> bool:
    if not isinstance(item, dict):
        return True
    content = item.get("content", "")
    if not isinstance(content, str) or not content.strip():
        return True
    return bool(_MEMORY_SECRET.search(content) or _LOCAL_PATH.search(content))


def safe_memory_records(memories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only safe content; key/score metadata stays on NAS."""
    return [
        {"content": item["content"]}
        for item in memories or []
        if isinstance(item, dict) and not memory_record_is_sensitive(item)
    ]


def is_explicit_recall(text: str) -> bool:
    return bool(_RECALL_COMMAND.match(str(text or "").strip()))


def recall_query(text: str) -> str:
    raw = str(text or "").strip()
    match = _RECALL_COMMAND.match(raw)
    if match:
        return (match.group(1) or "").strip()
    return raw


def nas_scope_requested(text: str) -> bool:
    raw = str(text or "").strip().lower()
    return bool(raw and _NAS_ONLY.search(raw))


def nas_only_requested(text: str) -> bool:
    return nas_scope_requested(text)


def memory_recall_declined(text: str) -> bool:
    raw = str(text or "").strip().lower()
    return bool(raw and _MEMORY_DECLINED.search(raw))


def file_search_requested(text: str) -> bool:
    raw = str(text or "").strip().lower()
    return bool(
        raw and _FILE_TARGET_CUE.search(raw)
        and _FILE_SEARCH_ACTION.search(raw)
    )


_FILE_EXPLANATION_CUE = re.compile(
    r"기능|설명|사용법|방법|뭐야|뭐지|무엇|어떻게|차이|알려\s*줘|알려줘", re.I
)
_FILE_SEARCH_IMPERATIVE = re.compile(
    r"찾아\s*(?:줘|봐|라|볼래)|검색해\s*(?:줘|봐|볼래)|검색\s*좀|뒤져|"
    r"목록\s*보여|파일\s*목록", re.I
)


def file_search_explanation_requested(text: str) -> bool:
    """Feature explanation questions are not an instruction to run a search."""
    raw = str(text or "").strip()
    return bool(
        file_search_requested(raw)
        and _FILE_EXPLANATION_CUE.search(raw)
        and not _FILE_SEARCH_IMPERATIVE.search(raw)
    )


def _memory_clauses(text: str) -> str:
    """Drop only the clauses that are explicitly about file search."""
    # Korean connective verb endings also separate requests. A file-search
    # clause must not swallow an explicit recall joined without punctuation.
    clauses = re.split(
        r"[.!?。！？]+\s*|\n+|,\s*|\s+(?:그리고|그런데|또)\s+"
        r"|(?:하면서|주면서|주고|하고|주되|한\s*뒤|한\s*다음|고\s*나서)\s+",
        text,
    )
    return " ".join(
        clause for clause in clauses
        if clause.strip() and not file_search_requested(clause)
    )


def memory_requested(text: str) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if _RECALL_COMMAND.match(low):
        return True
    search_text = _MEMORY_DECLINED.sub(" ", low)
    if file_search_requested(search_text):
        search_text = _memory_clauses(search_text)
        if not search_text.strip():
            return False
    if (_MEMORY_CONFIRM.search(search_text) or _MEMORY_WROTE.search(search_text)
            or _MEMORY_LOCATION.search(search_text)
            or _TEMPORAL_RECALL.search(search_text)):
        return True
    triggers = (
        "기억", "내 컴퓨터", "내 사양", "내 그래픽", "내 gpu", "내 cpu",
        "내 램", "내 메모리", "내 장비", "내 설정", "내 취향", "내 선호",
        "내가 쓰는", "내가 사용하는", "우리 프로젝트", "리오 프로젝트",
        "뭐였", "어땠지", "뭐라고 했지", "무슨 말 했지",
        "예전에", "지난번",
    )
    return any(trigger in search_text for trigger in triggers)


def _connected_file_followup(text: str) -> bool:
    raw = str(text or "").strip().lower()
    if not raw:
        return False
    if _FILE_SCOPE_CUE.search(raw) and (
            _FILE_FOLLOWUP_CUE.search(raw) or _FILE_SEARCH_ACTION.search(raw)):
        return True
    # "그거 말고 다른 것도 찾아줘" omits the file noun but still asks for
    # another search; the active NAS scope supplies that context.
    return bool(
        _FILE_FOLLOWUP_CUE.search(raw) and _FILE_SEARCH_ACTION.search(raw)
    )


def _prior_user_texts(history: Any, current: str = "") -> list[str]:
    items = list(history or [])
    if (items and isinstance(items[-1], dict)
            and items[-1].get("role") == "user"
            and str(items[-1].get("content", "")).strip() == str(current).strip()):
        items = items[:-1]
    texts: list[str] = []
    for item in items:
        if isinstance(item, dict):
            if item.get("role") != "user":
                continue
            texts.append(str(item.get("content", "")))
        else:
            texts.append(str(item))
    return texts


def next_nas_scope(scope: str, text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return str(scope or "")
    if nas_scope_requested(raw):
        return "nas"
    if str(scope or "") == "nas" and _connected_file_followup(raw):
        return "nas"
    return ""


def turn_tag(text: str, scope_before: str = "", *, role: str = "user",
             previous_tag: str = "") -> str:
    if role != "user":
        return previous_tag or ""
    raw = str(text or "").strip()
    if not raw:
        return ""
    scope_after = next_nas_scope(scope_before, raw)
    if scope_after == "nas" and (
        nas_scope_requested(raw) or _connected_file_followup(raw)
    ):
        return "scope"
    if memory_requested(raw):
        return "memory"
    if scope_after == "nas":
        return "scope"
    return ""


def tag_protected(tag: Any, *, local_only: bool | None = None) -> bool:
    if local_only is None:
        local_only = os.getenv("RIO_MEMORY_LOCAL_ONLY", "1") == "1"
    if tag in {"scope", "work"}:
        return True
    if tag == "memory":
        return bool(local_only)
    return False


def nas_scope_active(text: str, history: Any = None, *,
                     scope: str = "") -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    if nas_scope_requested(raw):
        return True
    if not _connected_file_followup(raw):
        return False
    if str(scope or "") == "nas":
        return True
    for content in reversed(_prior_user_texts(history, raw)):
        if nas_scope_requested(content):
            return True
        if _connected_file_followup(content):
            continue
        return False
    return False


def protected_turn_requested(text: str, history: Any = None, *,
                             local_only: bool | None = None,
                             scope: str = "", tag: str | None = None) -> bool:
    if tag is not None:
        return tag_protected(tag, local_only=local_only)
    if local_only is None:
        local_only = os.getenv("RIO_MEMORY_LOCAL_ONLY", "1") == "1"
    return bool(
        (local_only and memory_requested(text))
        or nas_scope_requested(text)
        or nas_scope_active(text, history, scope=scope)
    )


def local_only_memory_request(text: str) -> bool:
    return (
        os.getenv("RIO_MEMORY_LOCAL_ONLY", "1") == "1"
        and memory_requested(text)
    )


def nas_memory_lines(memories: list[dict[str, Any]], *,
                     max_items: int = 3, max_chars: int = 320) -> list[str]:
    """Safe selected memory facts for NAS-local user display only."""
    lines: list[str] = []
    for item in safe_memory_records(memories):
        content = item.get("content", "")
        clean = "".join(c for c in " ".join(content.split()) if c.isprintable())
        if clean and clean not in lines:
            lines.append(clean[:max_chars])
        if len(lines) >= max_items:
            break
    return lines

def external_memory_context(memories: list[dict[str, Any]]) -> str:
    """Derived, non-sensitive memory metadata only: no content, key or score."""
    if os.getenv("RIO_MEMORY_LOCAL_ONLY", "1") == "1":
        return ""
    count = len(safe_memory_records(memories))
    if not count:
        return ""
    return (
        "### NAS 기억 참고\n"
        f"- 관련 기억 {count}건이 NAS에서 선택됨. 원문은 외부로 보내지 않고 NAS가 최종 응답에 반영한다."
    )

def minimize_external_messages(
    messages: list[dict[str, str]],
    *,
    keep_history: int = 0,
    max_chars: int = 1200,
) -> list[dict[str, str]]:
    """Default minimal projection: sanitized system + current/last user only."""
    system_parts: list[str] = []
    user_turns: list[dict[str, str]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role", "user"))
        content = str(message.get("content", ""))
        if role == "system":
            if content.startswith("### 웹 검색 참고 자료"):
                continue
            content = _MEMORY_SECTION.sub("", content)
            content = _WEB_EVIDENCE.sub("", content)
            if content.strip():
                system_parts.append(sanitize_external_text(content, limit=max_chars))
        elif role == "user":
            user_turns.append({
                "role": "user",
                "content": sanitize_external_text(content, limit=max_chars),
            })
    projected: list[dict[str, str]] = []
    if system_parts:
        projected.append({"role": "system", "content": "\n\n".join(system_parts)})
    if user_turns:
        selected = user_turns[-(keep_history + 1):] if keep_history > 0 else user_turns[-1:]
        projected.extend(selected)
    return _finalize_external_messages(projected)


def external_chat_messages(system_prompt: str, user_text: str,
                           *, memory_facts: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
    """Minimal direct-chat projection: identity, current request, optional selected facts."""
    projected: list[dict[str, str]] = []
    system = sanitize_external_text(system_prompt, limit=4000)
    memory = external_memory_context(memory_facts or [])
    if memory:
        system = (system + "\n\n" + memory).strip()
    if system:
        projected.append({"role": "system", "content": system})
    projected.append({
        "role": "user",
        "content": sanitize_external_text(user_text, limit=2000),
    })
    return _finalize_external_messages(projected)
