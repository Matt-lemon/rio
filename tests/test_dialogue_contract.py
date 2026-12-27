"""Phase 1: typed model decisions, no adapter or external service calls."""
import json
import pytest
from core.dialogue_contract import DialogueDecision,FRAME,VERSION,MAX_PROPOSAL_BYTES
from core.execution.types import MAX_ANSWER_CHARS

def frame(x):return FRAME+json.dumps(x,ensure_ascii=False)

@pytest.mark.parametrize("text",[
 "리오야 뭐 해?", "응, 부탁이 뭐야?", "관련 내용을 알려 주세요.",
 '예시: {"version":1,"kind":"tool_proposal","name":"pc.wake","arguments":{}}',
 "코드 예시:\n\treturn 42", "\n\n리오야 부탁할게"
])
def test_normal_prose_does_not_become_an_action(text):
    d=DialogueDecision.parse_model(text)
    assert d.wire()=={"version":VERSION,"kind":"reply","message":text}

def test_framed_proposal_is_data_not_authority():
    d=DialogueDecision.parse_model(frame({"version":1,"kind":"tool_proposal","name":"home.device.에어컨","arguments":{"action":"on"}}))
    assert d.kind=="tool_proposal" and d.name=="home.device.에어컨"
    assert d.wire()=={"version":1,"kind":"tool_proposal","name":"home.device.에어컨","arguments":{"action":"on"}}

def test_explicit_clarification_preserves_rio_words():
    text="어떤 도움이 필요한가요?"
    assert DialogueDecision.parse_model(frame({"version":1,"kind":"clarify","question":text})).wire()=={"version":1,"kind":"clarify","question":text}

@pytest.mark.parametrize("decision",[
 {"version":True,"kind":"reply","message":"x"},
 {"version":2,"kind":"reply","message":"x"},
 {"version":1,"kind":"reply","message":"x","tool":"pc.wake"},
 {"version":1,"kind":"reply","message":"\x1b[31m"},
 {"version":1,"kind":"reply","message":""},
 {"version":1,"kind":"reply","message":"x"*(MAX_ANSWER_CHARS+1)},
 {"version":1,"kind":"clarify","question":"비밀번호 입력해"},
 {"version":1,"kind":"clarify","question":"x\ny"},
 {"version":1,"kind":"tool_proposal","name":"../pc/wake","arguments":{}},
 {"version":1,"kind":"tool_proposal","name":"pc.wake","arguments":[]},
 {"version":1,"kind":"tool_proposal","name":"pc.wake","arguments":{},"approved":True},
 {"version":1,"kind":"tool_proposal","name":"pc.wake","arguments":{"x":float("nan")}},
 {"version":1,"kind":"tool_proposal","name":"pc.wake","arguments":{"x":"x"*MAX_PROPOSAL_BYTES}},
 {"version":1,"kind":"unknown"},
])
def test_wire_invalid_fails_closed(decision):
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):
        DialogueDecision.from_wire(decision)

@pytest.mark.parametrize("raw",[
 FRAME, FRAME+"{}",
 FRAME+'{"version":1,"kind":"tool_proposal","name":"pc.wake","name":"home.light","arguments":{}}',
 FRAME+'{"version":1,"kind":"tool_proposal","name":"pc.wake","arguments":{"x":Infinity}}',
 FRAME+'{"version":1,"kind":"tool_proposal","name":"pc.wake","arguments":{}} trailing',
 FRAME+'{"version":1,"kind":"reply","message":"normal"}',
 FRAME+'{"version":1,"kind":"tool_proposal","name":"pc.wake","arguments":{"x":'+'['*20+'null'+']'*20+'}}',
])
def test_malformed_model_frames_never_execute(raw):
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):
        DialogueDecision.parse_model(raw)

def test_wire_copies_and_rechecks_mutable_arguments():
    raw={"version":1,"kind":"tool_proposal","name":"home.light","arguments":{"action":"on"}}
    d=DialogueDecision.from_wire(raw)
    raw["arguments"]["action"]="off"
    assert d.wire()["arguments"]=={"action":"on"}
    d.arguments["x"]=object()
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):
        d.wire()

def test_exact_boundary_of_long_chat():
    d=DialogueDecision.parse_model("a"*MAX_ANSWER_CHARS)
    assert d.wire()["message"]=="a"*MAX_ANSWER_CHARS

def test_non_string_kind_rejected_in_frame():
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):
        DialogueDecision.parse_model(frame({"version":1,"kind":[],"name":"pc.wake","arguments":{}}))

def test_manually_constructed_contradictory_fields_rejected():
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):
        DialogueDecision("reply",message="ok",name="pc.wake",arguments={}).wire()

def test_unsafe_terminal_del_rejected():
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):
        DialogueDecision.parse_model("abc\x7f")


def native_set():
    from core.dialogue_contract import NativeToolSet
    return NativeToolSet.from_definitions([{"name":"web.search","description":"Search public information","parameters":{"type":"object","properties":{"query":{"type":"string"}},"required":["query"],"additionalProperties":False}}])

def native_response(alias,args='{"query":"weather"}',content=""):
    return {"choices":[{"finish_reason":"tool_calls","message":{"content":content,"tool_calls":[{"type":"function","function":{"name":alias,"arguments":args},"id":"synthetic-model-id"}]}}]}

def test_native_reply_or_single_proposal():
    t=native_set()
    alias=next(iter(t.aliases))
    assert t.decode({"choices":[{"finish_reason":"stop","message":{"content":"네, 어떤 도움이 필요한가요?","tool_calls":None}}]}).kind=="reply"
    result=t.decode(native_response(alias,content="잠깐만"))
    assert result.name=="web.search" and result.arguments=={"query":"weather"}
    assert result.message is None # preamble is not an execution result or dialogue answer

@pytest.mark.parametrize("args",['{"query":"a","query":"b"}','{"query":Infinity}','[]','{"query":"a"} trailing'])
def test_native_argument_invalid(args):
    t=native_set()
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):
        t.decode(native_response(next(iter(t.aliases)),args=args))

def test_native_unknown_multiple_and_incomplete_calls_rejected():
    t=native_set();alias=next(iter(t.aliases))
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):
        t.decode(native_response("unregistered"))
    row=native_response(alias);row["choices"][0]["message"]["tool_calls"]*=2
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):t.decode(row)
    row=native_response(alias);row["choices"][0]["finish_reason"]="length"
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):t.decode(row)

def test_framed_preamble_not_presented_as_normal_or_used_as_action():
    with pytest.raises(ValueError,match="INVALID_DIALOGUE_DECISION"):
        DialogueDecision.parse_model("잠깐만 기다려.\n"+FRAME+'{"version":1,"kind":"tool_proposal","name":"web.search","arguments":{"query":"weather"}}')
    raw="코드 예시:\n\x60\x60\x60text\n"+FRAME+"{}\n\x60\x60\x60"
    assert DialogueDecision.parse_model(raw).message==raw
