"""Rio v0.2 dialogue contract: proposal data is never execution authority.

Normal text is a reply, not a tool call. A model without native tool calling
may opt into the exact, versioned frame below for clarification/proposal.
The Core must still validate a proposed capability, arguments, and authority.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any

from core.execution.types import MAX_ANSWER_CHARS, SENSITIVE, encoded

VERSION = 1
FRAME = "RIO_DIALOGUE_V1\n"
MAX_PROPOSAL_BYTES = 16_384
MAX_QUESTION_CHARS = 500
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.\-\uac00-\ud7a3]{1,80}")

def _error():
    raise ValueError("INVALID_DIALOGUE_DECISION")

def _string(value, limit, *, question=False):
    if (not isinstance(value,str) or not value.strip() or len(value)>limit
            or any((ord(c)<32 and c not in "\n\t") or 0x7f<=ord(c)<=0x9f for c in value)
            or (question and (SENSITIVE.search(value) or any(ord(c)<32 for c in value)))):
        _error()
    try:
        value.encode("utf-8",errors="strict")
    except UnicodeError:
        _error()
    return value

def _json_data(value,depth=0):
    if depth>12:
        _error()
    if value is None or type(value) in (str,int,bool,float):
        if type(value) is str:
            try: value.encode("utf-8",errors="strict")
            except UnicodeError: _error()
        return value
    if isinstance(value,list):
        return [_json_data(v,depth+1) for v in value]
    if isinstance(value,dict):
        if any(type(k) is not str for k in value):
            _error()
        return {k:_json_data(v,depth+1) for k,v in value.items()}
    _error()

def _pairs(pairs):
    result={}
    for k,v in pairs:
        if k in result:
            _error()
        result[k]=v
    return result

@dataclass(frozen=True)
class DialogueDecision:
    kind: str
    message: str | None = None
    question: str | None = None
    name: str | None = None
    arguments: dict[str,Any] | None = None

    @classmethod
    def from_wire(cls, raw):
        """Validate the exact typed return contract at either IPC endpoint."""
        if not isinstance(raw,dict) or type(raw.get("version")) is not int or raw["version"]!=VERSION:
            _error()
        kind=raw.get("kind")
        if kind=="reply" and set(raw)=={"version","kind","message"}:
            return cls(kind,message=_string(raw["message"],MAX_ANSWER_CHARS))
        if kind=="clarify" and set(raw)=={"version","kind","question"}:
            return cls(kind,question=_string(raw["question"],MAX_QUESTION_CHARS,question=True))
        if kind=="tool_proposal" and set(raw)=={"version","kind","name","arguments"}:
            name=raw["name"]; args=raw["arguments"]
            if not isinstance(name,str) or not _TOOL_NAME.fullmatch(name) or not isinstance(args,dict):
                _error()
            args=_json_data(args)
            try:
                size=len(encoded(args).encode("utf-8"))
            except (ValueError,TypeError,UnicodeError,OverflowError):
                _error()
            if size>MAX_PROPOSAL_BYTES:
                _error()
            return cls(kind,name=name,arguments=args)
        _error()

    def wire(self):
        """Return a fresh JSON-compatible value; revalidate mutable arguments."""
        if self.kind=="reply" and all(v is None for v in (self.question,self.name,self.arguments)):
            raw={"version":VERSION,"kind":self.kind,"message":self.message}
        elif self.kind=="clarify" and all(v is None for v in (self.message,self.name,self.arguments)):
            raw={"version":VERSION,"kind":self.kind,"question":self.question}
        elif self.kind=="tool_proposal" and self.message is None and self.question is None:
            raw={"version":VERSION,"kind":self.kind,"name":self.name,"arguments":self.arguments}
        else:
            _error()
        checked=type(self).from_wire(raw)
        if checked.kind=="tool_proposal":
            raw["arguments"]=checked.arguments
        return raw

    @classmethod
    def parse_model(cls, raw):
        """Plain prose stays plain prose even if it contains example JSON.

        Only the exact prefix can carry a structured decision. Invalid framed
        text fails closed; it never degrades into a tool or partial result.
        """
        if not isinstance(raw,str):
            _error()
        if not raw.startswith(FRAME):
            # A non-leading unquoted frame is malformed model output, not a
            # proposal and not user-facing prose. Preserve fenced examples.
            boundary=raw.find("\n"+FRAME)
            if boundary>=0 and raw[:boundary].count("\x60\x60\x60")%2==0:
                _error()
            return cls.from_wire({"version":VERSION,"kind":"reply","message":raw})
        body=raw[len(FRAME):]
        try:
            if len(body.encode("utf-8"))>MAX_PROPOSAL_BYTES:
                _error()
            value=json.loads(body,object_pairs_hook=_pairs,parse_constant=lambda _: _error())
        except (ValueError,TypeError,UnicodeError,RecursionError):
            _error()
        # Structured reply is not required; no separate classifier precedes text.
        if not isinstance(value,dict) or value.get("kind") not in ("clarify","tool_proposal"):
            _error()
        return cls.from_wire(value)


@dataclass(frozen=True)
class NativeToolSet:
    """Per-turn bijection between API-safe tool names and registered names."""
    aliases: dict[str,str]
    schemas: list[dict[str,Any]]
    history_local: tuple = ()
    history_external: tuple = ()

    @classmethod
    def from_definitions(cls, definitions):
        import hashlib
        if not isinstance(definitions,list):
            _error()
        aliases={}; schemas=[]
        for item in definitions:
            if not isinstance(item,dict) or set(item)!={"name","description","parameters"}:
                _error()
            name=item["name"]
            if not isinstance(name,str) or not _TOOL_NAME.fullmatch(name):
                _error()
            description=_string(item["description"],400)
            parameters=item["parameters"]
            if not isinstance(parameters,dict) or parameters.get("type")!="object":
                _error()
            # Function name is portable across OpenAI-compatible providers.
            slug=re.sub(r"[^A-Za-z0-9_-]", "_",name).strip("_")[:40] or "tool"
            alias="rio_"+slug+"_"+hashlib.sha256(name.encode()).hexdigest()[:10]
            if alias in aliases:
                _error()
            aliases[alias]=name
            schemas.append({"type":"function","function":{"name":alias,
                "description":description,"parameters":_json_data(parameters)}})
        try:
            if len(encoded(schemas).encode())>32768:
                _error()
        except (ValueError,TypeError,UnicodeError,OverflowError):
            _error()
        return cls(aliases,schemas)

    def decode(self, data):
        """Only provider tool metadata is a native proposal; prose stays prose."""
        if not isinstance(data,dict):
            _error()
        choices=data.get("choices")
        if not isinstance(choices,list) or len(choices)!=1 or not isinstance(choices[0],dict):
            _error()
        choice=choices[0];message=choice.get("message")
        if not isinstance(message,dict):
            _error()
        finish=choice.get("finish_reason");calls=message.get("tool_calls")
        if finish=="tool_calls":
            if not isinstance(calls,list) or len(calls)!=1 or not isinstance(calls[0],dict):
                _error()
            call=calls[0];fn=call.get("function")
            if call.get("type")!="function" or not isinstance(fn,dict):
                _error()
            alias=fn.get("name");arguments=fn.get("arguments")
            if not isinstance(alias,str) or alias not in self.aliases or not isinstance(arguments,str):
                _error()
            try:
                if len(arguments.encode("utf-8"))>MAX_PROPOSAL_BYTES:
                    _error()
                args=json.loads(arguments,object_pairs_hook=_pairs,parse_constant=lambda _: _error())
            except (ValueError,TypeError,UnicodeError,RecursionError):
                _error()
            return DialogueDecision.from_wire({"version":1,"kind":"tool_proposal",
                "name":self.aliases[alias],"arguments":args})
        if finish not in (None,"stop") or calls:
            _error()
        return DialogueDecision.from_wire({"version":1,"kind":"reply","message":message.get("content")})

def check_rust_shadow(turn: DialogueDecision, schema: dict | None) -> None:
    """Opt-in cross-check only: Python remains sole authority/executor.

    Send a canonical decision and relevant trusted schema to the local binary.
    Return only a digest, variant and schema verdict; never dispatch or log text.
    """
    import os
    if os.getenv("RIO_DIALOGUE_RUST_SHADOW") != "1":
        return
    import hashlib
    import subprocess
    from work_memory import verify_native_binary
    from core.execution.types import validate

    try:
        expected = None if turn.kind != "tool_proposal" else (
            schema is not None and validate(schema, turn.arguments))
        wire = encoded({"decision": turn.wire(), "schema": schema}).encode("utf-8")
        if len(wire) > 512 * 1024:
            raise ValueError()
        result = subprocess.run(
            [str(verify_native_binary()), "--dialogue-v1"], input=wire,
            capture_output=True, timeout=3, check=False, cwd="/",
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        )
        if result.returncode != 0 or len(result.stdout) > 512:
            raise ValueError()
        out = json.loads(result.stdout, object_pairs_hook=_pairs)
        if (not isinstance(out, dict)
                or set(out) != {"ok", "kind", "arguments_valid", "input_sha256"}
                or out["ok"] is not True or out["kind"] != turn.kind
                or out["arguments_valid"] is not expected
                or out["input_sha256"] != hashlib.sha256(wire).hexdigest()):
            raise ValueError()
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError, UnicodeError) as exc:
        raise ValueError("DIALOGUE_SHADOW_MISMATCH") from exc
