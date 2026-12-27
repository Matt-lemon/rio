"""Model-specific, transport-only policy. Never authorizes or executes a tool.

Profiles are explicit, operator-selected protocol behavior.
A recovery call may discard one invalid model response before any proposal is
returned. Raw protocol text is never interpreted as an executable tool call.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os


@dataclass(frozen=True)
class HarnessProfile:
    name: str
    raw_markers: tuple[str, ...] = ()
    native_repair: bool = False


LEGACY = HarnessProfile('legacy')
DEEPSEEK = HarnessProfile('deepseek',
    ('<|DSML|', '<｜DSML｜', '<think>', '</think>'), True)
GEMMA = HarnessProfile('gemma',
    ('<|tool_call>', '<tool_call|>', '<|channel>thought', '<channel|>'), True)


def profile_for(provider) -> HarnessProfile:
    mode = os.getenv('RIO_MODEL_HARNESS', 'profiled').strip().lower()
    if mode not in {'legacy', 'profiled'}:
        raise ValueError('MODEL_HARNESS_MODE_INVALID')
    if mode == 'legacy':
        return LEGACY
    if provider.name == 'primary' and os.getenv('RIO_PRIMARY_LLM_PROTOCOL') == 'deepseek':
        return DEEPSEEK
    if provider.name == 'local' and os.getenv('RIO_LOCAL_LLM_PROTOCOL') == 'gemma' and not provider.trust_env:
        return GEMMA
    return LEGACY


def deepseek_effort(value: str) -> str:
    choices = {'none': 'none', 'off': 'none', 'low': 'low', 'medium': 'high',
               'high': 'high', 'xhigh': 'max', 'max': 'max'}
    value = value.strip().lower()
    if value not in choices:
        raise ValueError('MODEL_REASONING_EFFORT_INVALID')
    return choices[value]


def apply_payload(profile: HarnessProfile, payload: dict, *, structured: bool, native: bool) -> dict:
    """Apply only documented settings for the existing model/transport pair."""
    if profile == DEEPSEEK:
        # The current Core reconstructs tool history from verified receipts,
        # not provider reasoning_content. Thinking-mode tool continuations
        # need that private state, so disable reasoning for the whole tool
        # loop (including the first turn) and structured decisions.
        if structured or native:
            payload['reasoning_effort'] = 'none'
        else:
            payload['reasoning_effort'] = deepseek_effort(os.getenv('RIO_DEEPSEEK_REPLY_EFFORT', 'off'))
    elif profile == GEMMA:
        if structured or native:
            payload['reasoning_effort'] = 'none'
            payload['chat_template_kwargs'] = {'enable_thinking': False}
        if structured and not native:
            # Existing structured planners expect one JSON object, not prose.
            payload['response_format'] = {'type': 'json_object'}
        if native:
            # llama.cpp's Gemma parser supports a single-call constraint.
            payload['parallel_tool_calls'] = False
    return payload


def raw_protocol(profile: HarnessProfile, content) -> bool:
    """Recognize leading leaked protocol markers, not examples in prose/fences.

    Do not parse argument text or infer a command. A raw marker is only a
    reason to discard a model response and optionally request a new one.
    """
    if not isinstance(content, str):
        return False
    return content.lstrip().startswith(profile.raw_markers) if profile.raw_markers else False


def recoverable_native(profile: HarnessProfile, data, native_tools) -> bool:
    if not profile.native_repair or not isinstance(data, dict):
        return False
    choices = data.get('choices')
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return False
    choice = choices[0]
    message = choice.get('message')
    if not isinstance(message, dict) or choice.get('finish_reason') not in {None, 'stop', 'tool_calls', 'length'}:
        return False
    calls = message.get('tool_calls')
    # Never repair an unknown alias, multiple calls, or structurally ambiguous
    # tool metadata into a new authorized operation. Core owns all admission.
    if calls:
        if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
            return False
        call = calls[0]
        fn = call.get('function')
        if call.get('type') != 'function' or not isinstance(fn, dict):
            return False
        alias, args = fn.get('name'), fn.get('arguments')
        if not isinstance(alias, str) or alias not in native_tools.aliases or not isinstance(args, str):
            return False
        if len(args.encode('utf-8', errors='replace')) > 16384:
            return False
        if choice.get('finish_reason') == 'length':
            return True
        if choice.get('finish_reason') != 'tool_calls':
            return False
        try:
            json.loads(args)
        except json.JSONDecodeError:
            return True
        except (ValueError, RecursionError):
            return False
        return False
    return raw_protocol(profile, message.get('content'))


def repair_payload(profile: HarnessProfile, payload: dict) -> dict:
    """Fresh model-only response with the same minimized messages and schemas.

    Do not append the failed output, its reasoning, suggested arguments or a
    fake tool result. Keep the configured output/deadline budgets and authorities.
    The single fixed correction hint adds bounded prompt overhead.
    """
    repaired = dict(payload)
    messages = [dict(message) for message in payload['messages']]
    hint = ('[Model transport correction] Return ordinary answer text or exactly one '
            'native API function call from the supplied schemas. Do not emit raw '
            'tool/control markers or a partial JSON argument. Do not repeat a completed call.')
    if messages and messages[0].get('role') == 'system' and isinstance(messages[0].get('content'), str):
        messages[0]['content'] += '\n\n' + hint
    else:
        messages.insert(0, {'role': 'system', 'content': hint})
    repaired.update(messages=messages, temperature=0)
    if profile == DEEPSEEK:
        repaired['reasoning_effort'] = 'none'
    return repaired
