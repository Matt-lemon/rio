"""P3: independent native dialogue contract, no I/O to adapters."""
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from core.dialogue_contract import DialogueDecision, check_rust_shadow, _pairs
from core.execution.types import encoded, validate

@pytest.fixture
def native(monkeypatch):
    path=Path(os.getenv("RIO_WORK_CONTRACT_RUST_BIN") or
        Path(__file__).resolve().parents[1]/"rust/work-contract/target/release/rio-work-contract")
    if not path.is_file() or not os.access(path,os.X_OK):
        pytest.skip("build offline Rust work contract first")
    monkeypatch.setenv("RIO_WORK_CONTRACT_RUST_BIN",str(path))
    monkeypatch.setenv("RIO_DIALOGUE_RUST_SHADOW","1")
    return path

def call(native,raw):
    return subprocess.run([str(native),"--dialogue-v1"],input=raw,capture_output=True,
        timeout=3,check=False,env={"PATH":"/usr/bin:/bin","LANG":"C.UTF-8"})

def reply(s,kind="reply"):
    return {"version":1,"kind":kind,("message" if kind=="reply" else "question"):s}

def proposal(args,name="web.search"):
    return {"version":1,"kind":"tool_proposal","name":name,"arguments":args}

def schema(**props):
    return {"type":"object","properties":props,"required":list(props),"additionalProperties":False}

def parity(native,d,s=None):
    wire=encoded({"decision":d,"schema":s}).encode()
    r=call(native,wire)
    try: p=DialogueDecision.from_wire(d)
    except ValueError:
        assert r.returncode!=0 and json.loads(r.stdout)=={"ok":False,"code":"INVALID_DIALOGUE_DECISION"}
        return
    expected=None if p.kind!="tool_proposal" else s is not None and validate(s,p.arguments)
    assert r.returncode==0,(d,s,r.stdout)
    assert json.loads(r.stdout)=={"ok":True,"kind":p.kind,"arguments_valid":expected,
        "input_sha256":hashlib.sha256(wire).hexdigest()}
    check_rust_shadow(p,s)

def test_codepoint_and_sensitive_boundaries(native):
    items=["", " ", "\u2003", "\u001c", "\u007f", "\u0085", "x\nz", "x\tz", "x\rz",
        "a\u2028b", "\uac00\u0301", "\U0001f642"*65536, "\U0001f642"*65537,
        "\uac00"*500,"\uac00"*501,"password","PASSword","Bearer x","Bearer\u202fX",
        "access-token","accessXtoken","accesstoken","accessXYtoken","api_key",
        "ap\u0131_\u212aey","sk-\u017f","\ube44\ubc00\ubc88\ud638","normal text"]
    for s in items:
        parity(native,reply(s))
        parity(native,reply(s,"clarify"))
    for version in (0,True,1.0,2):
        parity(native,{"version":version,"kind":"reply","message":"ok"})
    parity(native,{"version":1,"kind":"reply","message":"ok","approved":True})

def test_schema_and_numeric_parity(native):
    for kind in ("integer","number","boolean","string","array"):
        s=schema(n={"type":kind,"minimum":-8,"maximum":8,"minLength":1,"maxLength":4})
        for value in [True,False,0,1,-8,8,-9,9,1.0,-0.0,1e-20,"x","", "a\nb","a\x01b",[],{},None]:
            parity(native,proposal({"n":value}),s)
    s=schema(n={"type":"number"})
    for v in [10**15,10**15+1,-10**15,10**300,10**4299,1e-300,1.2345678901234567]:
        parity(native,proposal({"n":v}),s)
    for v in [1,1.0,True,False,0,2]:
        parity(native,proposal({"n":v}),schema(n={"type":"number","enum":[True]}))
    for args in [{},{"n":1,"extra":True},{"n":1}]:
        parity(native,proposal(args),schema(n={"type":"integer"}))
    parity(native,proposal({"n":1}),None)
    parity(native,proposal({},"../invalid"),None)
    parity(native,proposal({},"home.\uac00"),schema())

def test_args_depth_and_byte_bound(native):
    for n in (16375,16376,16377,16384):
        parity(native,proposal({"x":"a"*n}),None)
    for n in (5458,5459,5460):
        parity(native,proposal({"x":"\uac00"*n}),None)
    for depth in (10,11,12,13):
        x=1
        for _ in range(depth):x=[x]
        parity(native,proposal({"x":x}),None)

def test_strict_raw_invalid(native):
    invalid=[
        b'{"decision":{"version":1,"kind":"reply","message":"a","message":"b"},"schema":null}',
        b'{"decision":{"version":1,"kind":"tool_proposal","name":"x","arguments":{"a":{"x":1,"x":2}}},"schema":null}',
        b'{"decision":{"version":1,"kind":"reply","message":"\\ud800"},"schema":null}',
        b'{"decision":{"version":1,"kind":"tool_proposal","name":"x","arguments":{"a":1e999}},"schema":null}',
        b'{"decision":{"version":1,"kind":"reply","message":"\xff"},"schema":null}',
        b'0'*524289,
    ]
    for raw in invalid:
        r=call(native,raw)
        assert r.returncode!=0 and len(r.stdout)<100
        assert json.loads(r.stdout)=={"ok":False,"code":"INVALID_DIALOGUE_DECISION"}

def test_seeded_cross_language_schema_cases(native):
    rng=random.Random(721)
    for _ in range(240):
        kind=rng.choice(["integer","number","string","boolean"])
        base={"type":kind}
        if kind in ("integer","number"):
            base.update(minimum=rng.randrange(-30,0),maximum=rng.randrange(1,30))
        if kind=="string":base.update(minLength=1,maxLength=rng.randrange(1,9))
        if rng.randrange(4)==0:base["enum"]=[True,0,"a"]
        value=rng.choice([True,False,0,rng.randrange(-60,60),rng.uniform(-60,60),"a","\uac00"*rng.randrange(1,12),None,[],{}])
        parity(native,proposal({"x":value}),schema(x=base))

def test_shadow_mismatch_and_missing_native_never_select_tool(monkeypatch,tmp_path):
    from core.context_tools import ContextTools,spec
    t=spec("web.search","Search","read",query={"type":"string","minLength":1,"maxLength":160})
    router=ContextTools(catalog_provider=lambda:{t["name"]:t})
    p=proposal({"query":"reference"})
    browser=SimpleNamespace(results=[],index=None,checked=0)
    monkeypatch.setenv("RIO_DIALOGUE_RUST_SHADOW","1")
    monkeypatch.setenv("RIO_WORK_CONTRACT_RUST_BIN",str(tmp_path/"missing"))
    fn=Mock(return_value=p)
    result=router.choose("Search for reference",[],browser,dialogue=fn)
    assert result["kind"]=="clarify" and result["planner_error"]=="ValueError"
    assert fn.call_count==1
    monkeypatch.delenv("RIO_DIALOGUE_RUST_SHADOW")
    assert router.choose("Search for reference",[],browser,dialogue=fn)["kind"]=="tool"

def test_shadow_reply_cannot_be_replaced_native(monkeypatch,native):
    turn=DialogueDecision.from_wire(reply("SYNTHETIC_REPLY"))
    h=hashlib.sha256(encoded({"decision":turn.wire(),"schema":None}).encode()).hexdigest()
    for forged in [{"ok":True,"kind":"reply","arguments_valid":False,"input_sha256":h},
                   {"ok":True,"kind":"reply","arguments_valid":None,"input_sha256":"0"*64},
                   {"ok":True,"kind":"tool_proposal","arguments_valid":None,"input_sha256":h},
                   {"ok":True,"kind":"reply","arguments_valid":None,"input_sha256":h,"message":"evil"}]:
        monkeypatch.setattr(subprocess,"run",Mock(return_value=SimpleNamespace(returncode=0,stdout=encoded(forged).encode())))
        with pytest.raises(ValueError,match="DIALOGUE_SHADOW_MISMATCH"):
            check_rust_shadow(turn,None)
