//! Pure WorkReceiptV1 contract. Validates shapes, not evidence truth.
//! No DB, network, environment, or authority operations.
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum Outcome {
    Verified,
    Failed,
    Blocked,
    Reported,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    TaskEvent,
    GitCommit,
    TestRun,
    Observed,
    Review,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Evidence {
    pub kind: Kind,
    #[serde(rename = "ref")]
    pub reference: String,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Receipt {
    pub schema_version: i64,
    pub project: String,
    pub task_id: String,
    pub event_seq: i64,
    pub task_revision: i64,
    pub outcome: Outcome,
    pub title: String,
    pub problem: String,
    pub decision: String,
    pub changes: Vec<String>,
    pub verification: String,
    pub next_step: String,
    pub evidence: Vec<Evidence>,
}

#[derive(Debug, PartialEq, Eq)]
pub struct ContractError(pub &'static str);

impl std::fmt::Display for ContractError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for ContractError {}

fn identifier(s: &str) -> bool {
    let b = s.as_bytes();
    (1..=128).contains(&b.len())
        && b[0].is_ascii_alphanumeric()
        && b.iter()
            .all(|c| c.is_ascii_alphanumeric() || b"_.:-".contains(c))
}

fn python_whitespace(c: char) -> bool {
    c.is_whitespace() || ('\u{001c}'..='\u{001f}').contains(&c)
}

fn text(s: &str, limit: usize, empty_allowed: bool) -> bool {
    s.chars().count() <= limit
        && !s.contains('\0')
        && (empty_allowed || !s.trim_matches(python_whitespace).is_empty())
}

fn commit(s: &str) -> bool {
    (40..=64).contains(&s.len())
        && s.bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

impl Receipt {
    pub fn validate(&self) -> Result<(), ContractError> {
        if self.schema_version != 1 {
            return Err(ContractError("unknown schema_version"));
        }
        if !identifier(&self.project) || !identifier(&self.task_id) {
            return Err(ContractError("invalid identifier"));
        }
        if self.event_seq < 1 || self.task_revision < 0 {
            return Err(ContractError("invalid revision or event_seq"));
        }
        for (value, max, empty) in [
            (&self.title, 100, false),
            (&self.problem, 500, false),
            (&self.decision, 500, false),
            (&self.verification, 700, false),
            (&self.next_step, 400, true),
        ] {
            if !text(value, max, empty) {
                return Err(ContractError("invalid text"));
            }
        }
        if self.changes.len() > 12 || self.changes.iter().any(|v| !text(v, 300, false)) {
            return Err(ContractError("invalid changes"));
        }
        if !(1..=16).contains(&self.evidence.len()) {
            return Err(ContractError("invalid evidence"));
        }
        for e in &self.evidence {
            if !identifier(&e.reference) || (e.kind == Kind::GitCommit && !commit(&e.reference)) {
                return Err(ContractError("invalid evidence reference"));
            }
        }
        if !self.evidence.iter().any(|e| e.kind == Kind::TaskEvent) {
            return Err(ContractError("ledger event evidence required"));
        }
        if self.outcome == Outcome::Verified
            && !self
                .evidence
                .iter()
                .any(|e| matches!(e.kind, Kind::TestRun | Kind::Observed))
        {
            return Err(ContractError("verification evidence required"));
        }
        Ok(())
    }

    pub fn receipt_id(&self) -> Result<String, ContractError> {
        self.validate()?;
        let key = serde_json::to_vec(&(&self.project, &self.task_id, self.event_seq))
            .map_err(|_| ContractError("serialization failed"))?;
        Ok(format!("{:x}", Sha256::digest(key)))
    }

    pub fn canonical(&self) -> Result<String, ContractError> {
        self.validate()?;
        // serde_json default map is BTreeMap, including keys in evidence.
        let value =
            serde_json::to_value(self).map_err(|_| ContractError("serialization failed"))?;
        serde_json::to_string(&value).map_err(|_| ContractError("serialization failed"))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub op: String,
    pub receipt: Receipt,
}

#[derive(Serialize)]
pub struct Response {
    pub ok: bool,
    pub receipt_id: String,
    pub canonical: String,
}

pub const MAX_INPUT: usize = 65_536;

pub fn encode(input: &[u8]) -> Result<Response, ContractError> {
    if input.len() > MAX_INPUT {
        return Err(ContractError("input limit"));
    }
    let req: Request =
        serde_json::from_slice(input).map_err(|_| ContractError("invalid JSON contract"))?;
    if req.op != "encode" {
        return Err(ContractError("unknown operation"));
    }
    Ok(Response {
        ok: true,
        receipt_id: req.receipt.receipt_id()?,
        canonical: req.receipt.canonical()?,
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ProofEvent {
    kind: String,
    payload: serde_json::Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ProofRequest {
    op: String,
    revision: i64,
    events: Vec<ProofEvent>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
enum ProofOutcome {
    Passed,
    Failed,
    Recorded,
}

#[derive(Debug, Serialize)]
struct ProofRef {
    kind: Kind,
    #[serde(rename = "ref")]
    reference: String,
    outcome: ProofOutcome,
}

#[derive(Serialize)]
struct ProofResponse {
    ok: bool,
    refs: Vec<ProofRef>,
}

fn collect_proofs(input: &[u8]) -> Result<ProofResponse, ContractError> {
    let req: ProofRequest =
        serde_json::from_slice(input).map_err(|_| ContractError("invalid proof contract"))?;
    if req.op != "collect_proofs" || req.revision < 0 || req.events.len() > 128 {
        return Err(ContractError("invalid proof request"));
    }
    let mut refs: Vec<ProofRef> = Vec::new();
    for event in req.events {
        let p = event.payload;
        if p.get("task_revision").and_then(|v| v.as_i64()) != Some(req.revision) {
            continue;
        }
        let state = p.get("status").and_then(|v| v.as_str()).unwrap_or("");
        let (kind, prefix, outcome) = match event.kind.as_str() {
            "TEST_RUN" => {
                let passed = p.get("passed").and_then(|v| v.as_i64());
                let failed = p.get("failed").and_then(|v| v.as_i64());
                let (Some(passed), Some(failed)) = (passed, failed) else {
                    continue;
                };
                if passed < 0 || failed < 0 {
                    continue;
                }
                let outcome = if state == "PASSED" && passed > 0 && failed == 0 {
                    ProofOutcome::Passed
                } else if state == "FAILED" && failed > 0 {
                    ProofOutcome::Failed
                } else {
                    continue;
                };
                (Kind::TestRun, "test_run:", outcome)
            }
            "WORK_OBSERVATION" if state == "OBSERVED" => {
                (Kind::Observed, "observed:", ProofOutcome::Passed)
            }
            "WORK_REVIEW" if state == "PASSED" => (Kind::Review, "review:", ProofOutcome::Passed),
            "WORK_REVIEW" if state == "FAILED" => (Kind::Review, "review:", ProofOutcome::Failed),
            "GIT_COMMIT" if state == "OBSERVED" => {
                (Kind::GitCommit, "git_commit:", ProofOutcome::Recorded)
            }
            _ => continue,
        };
        let Some(reference) = p
            .get("receipt")
            .and_then(|v| v.as_str())
            .and_then(|v| v.strip_prefix(prefix))
        else {
            continue;
        };
        if !identifier(reference) || (kind == Kind::GitCommit && !commit(reference)) {
            continue;
        }
        if let Some(previous) = refs
            .iter_mut()
            .find(|r| r.kind == kind && r.reference == reference)
        {
            if previous.outcome != outcome {
                previous.outcome = ProofOutcome::Failed;
            }
        } else {
            refs.push(ProofRef {
                kind,
                reference: reference.to_owned(),
                outcome,
            });
        }
    }
    Ok(ProofResponse { ok: true, refs })
}

/// The typed proof operator accepts only local ledger metadata projected by its
/// trusted caller. It does not authenticate the database or perform I/O.
pub fn execute(input: &[u8]) -> Result<Vec<u8>, ContractError> {
    if input.len() > MAX_INPUT {
        return Err(ContractError("input limit"));
    }
    let value: serde_json::Value =
        serde_json::from_slice(input).map_err(|_| ContractError("invalid JSON contract"))?;
    let op = value
        .get("op")
        .and_then(|v| v.as_str())
        .ok_or(ContractError("unknown operation"))?;
    let result = match op {
        "encode" => serde_json::to_vec(&encode(input)?),
        "collect_proofs" => serde_json::to_vec(&collect_proofs(input)?),
        _ => return Err(ContractError("unknown operation")),
    };
    result.map_err(|_| ContractError("serialization failed"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn sample() -> serde_json::Value {
        json!({
            "schema_version": 1, "project": "rio", "task_id": "fixture:1",
            "event_seq": 1, "task_revision": 0, "outcome": "VERIFIED",
            "title": "회상", "problem": "문제", "decision": "수정하는 이유",
            "changes": ["변경"], "verification": "통과", "next_step": "",
            "evidence": [{"kind": "task_event", "ref": "event:1"}, {"kind": "test_run", "ref": "test:1"}]
        })
    }

    fn run(v: serde_json::Value) -> Result<Response, ContractError> {
        encode(&serde_json::to_vec(&json!({"op":"encode","receipt":v})).unwrap())
    }

    #[test]
    fn produces_compact_sorted_json_and_digest() {
        let v = sample();
        let result = run(v.clone()).unwrap();
        assert_eq!(result.canonical, serde_json::to_string(&v).unwrap());
        assert_eq!(result.receipt_id.len(), 64);
        assert_eq!(result.receipt_id, run(v).unwrap().receipt_id);
    }

    #[test]
    fn rejects_false_verification_and_untyped_fields() {
        let mut v = sample();
        v["evidence"] = json!([{"kind":"task_event", "ref":"event:1"}]);
        assert!(run(v).is_err());
        let mut v = sample();
        v["event_seq"] = json!(true);
        assert!(run(v).is_err());
        let mut v = sample();
        v["extra"] = json!("raw");
        assert!(run(v).is_err());
    }

    #[test]
    fn handles_codepoint_bounds_and_python_whitespace() {
        let mut v = sample();
        v["title"] = json!("😀".repeat(100));
        assert!(run(v.clone()).is_ok());
        v["title"] = json!("😀".repeat(101));
        assert!(run(v.clone()).is_err());
        v["title"] = json!("\u{001c}\u{2003}");
        assert!(run(v).is_err());
    }

    #[test]
    fn typed_proof_status_and_contradiction() {
        let request = json!({
            "op":"collect_proofs","revision":2,"events":[
                {"kind":"TASK_FINISHED","payload":{"task_revision":2,"status":"PASSED","receipt":"test_run:fake","passed":1,"failed":0}},
                {"kind":"TEST_RUN","payload":{"task_revision":1,"status":"PASSED","receipt":"test_run:old","passed":1,"failed":0}},
                {"kind":"TEST_RUN","payload":{"task_revision":2,"status":"PASSED","receipt":"test_run:real","passed":3,"failed":0}},
                {"kind":"TEST_RUN","payload":{"task_revision":2,"status":"FAILED","receipt":"test_run:real","passed":2,"failed":1}},
                {"kind":"TEST_RUN","payload":{"task_revision":2,"status":"PASSED","receipt":"test_run:invalid","passed":2,"failed":1}}
            ]
        });
        let result: serde_json::Value =
            serde_json::from_slice(&execute(&serde_json::to_vec(&request).unwrap()).unwrap())
                .unwrap();
        assert_eq!(
            result["refs"],
            json!([{"kind":"test_run","ref":"real","outcome":"FAILED"}])
        );
    }

    #[test]
    fn rejects_input_limit() {
        assert!(encode(&vec![0; MAX_INPUT + 1]).is_err());
    }
}

/// Pure dialogue-v1 shadow contract. No I/O, permissions, or execution.
pub mod dialogue {
    use super::{ContractError, Digest, Sha256};
    use serde::{
        Deserialize, Deserializer, Serialize,
        de::{self, MapAccess, Visitor},
    };
    use serde_json::{Value, value::RawValue};
    use std::{collections::BTreeMap, fmt};

    pub const MAX_INPUT: usize = 512 * 1024;
    const MAX_ARGS: usize = 16_384;
    type RawMap = BTreeMap<String, Box<RawValue>>;
    const INVALID: ContractError = ContractError("INVALID_DIALOGUE_DECISION");

    struct UniqueMap(RawMap);
    impl<'de> Deserialize<'de> for UniqueMap {
        fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
            struct Unique;
            impl<'de> Visitor<'de> for Unique {
                type Value = UniqueMap;
                fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
                    f.write_str("object with unique keys")
                }
                fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<Self::Value, M::Error> {
                    let mut result = BTreeMap::new();
                    while let Some((k, v)) = map.next_entry::<String, Box<RawValue>>()? {
                        if result.insert(k, v).is_some() {
                            return Err(de::Error::custom("duplicate key"));
                        }
                    }
                    Ok(UniqueMap(result))
                }
            }
            d.deserialize_map(Unique)
        }
    }
    fn map(raw: &str) -> Result<RawMap, ContractError> {
        serde_json::from_str::<UniqueMap>(raw)
            .map(|m| m.0)
            .map_err(|_| INVALID)
    }
    fn key<'a>(m: &'a RawMap, k: &str) -> Result<&'a str, ContractError> {
        m.get(k).map(|v| v.get()).ok_or(INVALID)
    }
    fn string(raw: &str) -> Result<String, ContractError> {
        serde_json::from_str(raw).map_err(|_| INVALID)
    }
    fn data(raw: &str, depth: usize, limit: usize) -> Result<(), ContractError> {
        if depth > limit {
            return Err(INVALID);
        }
        match raw.as_bytes().first() {
            Some(b'{') => {
                for v in map(raw)?.values() {
                    data(v.get(), depth + 1, limit)?;
                }
            }
            Some(b'[') => {
                let items: Vec<Box<RawValue>> = serde_json::from_str(raw).map_err(|_| INVALID)?;
                for v in items {
                    data(v.get(), depth + 1, limit)?;
                }
            }
            Some(b'"') => {
                string(raw)?;
            }
            _ if raw == "true" || raw == "false" || raw == "null" => {}
            _ => {
                // RawValue already checked JSON grammar. Preserve arbitrary
                // precision integers, but never accept non-finite floats.
                if raw.contains(['.', 'e', 'E']) {
                    if !raw.parse::<f64>().is_ok_and(f64::is_finite) {
                        return Err(INVALID);
                    }
                } else if raw.trim_start_matches('-').len() > 4300
                    || !raw
                        .trim_start_matches('-')
                        .bytes()
                        .all(|b| b.is_ascii_digit())
                {
                    return Err(INVALID);
                }
            }
        }
        Ok(())
    }
    fn sensitive(s: &str) -> bool {
        // Python re.I for the ASCII terms also accepts these four characters.
        let s: String = s
            .chars()
            .map(|c| match c {
                '\u{0130}' | '\u{0131}' => 'i',
                '\u{017f}' => 's',
                '\u{212a}' => 'k',
                c => c.to_ascii_lowercase(),
            })
            .collect();
        if [
            "\u{BE44}\u{BC00}\u{BC88}\u{D638}",
            "\u{C778}\u{C99D}\u{BC88}\u{D638}",
            "password",
            "accesstoken",
            "apikey",
            "api_key",
            "api-key",
            "api key",
        ]
        .iter()
        .any(|p| s.contains(p))
        {
            return true;
        }
        for (i, _) in s.match_indices("bearer") {
            if s[i + 6..]
                .chars()
                .next()
                .is_some_and(super::python_whitespace)
            {
                return true;
            }
        }
        for (i, _) in s.match_indices("sk-") {
            if s[i + 3..]
                .chars()
                .next()
                .is_some_and(|c| c.is_ascii_alphanumeric())
            {
                return true;
            }
        }
        for (i, _) in s.match_indices("access") {
            let tail = &s[i + 6..];
            if tail
                .chars()
                .next()
                .is_some_and(|c| c != '\n' && tail[c.len_utf8()..].starts_with("token"))
            {
                return true;
            }
        }
        false
    }
    fn bounded_text(s: &str, max: usize, question: bool) -> bool {
        s.chars().count() <= max
            && !s.trim_matches(super::python_whitespace).is_empty()
            && !s.chars().any(|c| {
                (c < '\u{20}' && (question || !matches!(c, '\n' | '\t')))
                    || ('\u{7f}'..='\u{9f}').contains(&c)
            })
            && !(question && sensitive(s))
    }
    fn tool_name(s: &str) -> bool {
        (1..=80).contains(&s.chars().count())
            && s.chars().all(|c| {
                c.is_ascii_alphanumeric()
                    || "_.-".contains(c)
                    || ('\u{ac00}'..='\u{d7a3}').contains(&c)
            })
    }
    fn py_equal(a: &Value, b: &Value) -> bool {
        if let (Some(x), Some(y)) = (number_or_bool(a), number_or_bool(b)) {
            return x == y;
        }
        match (a, b) {
            (Value::Array(a), Value::Array(b)) => {
                a.len() == b.len() && a.iter().zip(b).all(|(a, b)| py_equal(a, b))
            }
            (Value::Object(a), Value::Object(b)) => {
                a.len() == b.len()
                    && a.iter()
                        .all(|(k, v)| b.get(k).is_some_and(|w| py_equal(v, w)))
            }
            _ => a == b,
        }
    }
    fn number_or_bool(v: &Value) -> Option<f64> {
        v.as_f64()
            .or_else(|| v.as_bool().map(|b| if b { 1.0 } else { 0.0 }))
    }
    // The local, deliberately small schema dialect from execution/types.py.
    fn validate(s: &Value, v: &Value, depth: usize) -> bool {
        if depth > 12 {
            return false;
        }
        let Some(s) = s.as_object() else {
            return false;
        };
        match s.get("type").and_then(Value::as_str) {
            Some("object") => {
                let Some(obj) = v.as_object() else {
                    return false;
                };
                let props = s.get("properties").and_then(Value::as_object);
                if let Some(req) = s.get("required") {
                    let Some(req) = req.as_array() else {
                        return false;
                    };
                    if !req
                        .iter()
                        .all(|r| r.as_str().is_some_and(|k| obj.contains_key(k)))
                    {
                        return false;
                    }
                }
                return obj.iter().all(|(k, v)| {
                    props
                        .and_then(|p| p.get(k))
                        .is_some_and(|p| validate(p, v, depth + 1))
                });
            }
            Some("string") => {
                let Some(v) = v.as_str() else {
                    return false;
                };
                let n = v.chars().count() as f64;
                let min = s.get("minLength").and_then(Value::as_f64).unwrap_or(0.0);
                let max = s.get("maxLength").and_then(Value::as_f64).unwrap_or(4096.0);
                if !(min <= n && n <= max)
                    || v.chars().any(|c| c < '\u{20}' && !matches!(c, '\n' | '\t'))
                {
                    return false;
                }
            }
            Some("integer" | "number") => {
                if s.get("type").and_then(Value::as_str) == Some("integer")
                    && !(v.is_i64() || v.is_u64())
                {
                    return false;
                }
                let Some(n) = v.as_f64() else {
                    return false;
                };
                let min = s.get("minimum").and_then(Value::as_f64).unwrap_or(-1e15);
                let max = s.get("maximum").and_then(Value::as_f64).unwrap_or(1e15);
                if !(min <= n && n <= max) {
                    return false;
                }
            }
            Some("boolean") if v.is_boolean() => {}
            _ => return false,
        }
        s.get("enum").is_none_or(|e| {
            e.as_array()
                .is_some_and(|a| a.iter().any(|w| py_equal(v, w)))
        })
    }

    #[derive(Serialize)]
    struct Check<'a> {
        ok: bool,
        kind: &'a str,
        arguments_valid: Option<bool>,
        input_sha256: String,
    }
    /// Wire input is Python's canonical compact JSON; size of its args slice
    /// therefore equals the Python byte bound. Untrusted duplicate keys and
    /// invalid Unicode are still independently rejected. No contents returned.
    pub fn execute(input: &[u8]) -> Result<Vec<u8>, ContractError> {
        if input.len() > MAX_INPUT {
            return Err(INVALID);
        }
        let request = map(std::str::from_utf8(input).map_err(|_| INVALID)?)?;
        if request.len() != 2 {
            return Err(INVALID);
        }
        let decision = map(key(&request, "decision")?)?;
        let schema = key(&request, "schema")?;
        if key(&decision, "version")? != "1" {
            return Err(INVALID);
        }
        let kind = string(key(&decision, "kind")?)?;
        let arguments_valid = match kind.as_str() {
            "reply" if decision.len() == 3 && schema == "null" => {
                if !bounded_text(&string(key(&decision, "message")?)?, 65536, false) {
                    return Err(INVALID);
                }
                None
            }
            "clarify" if decision.len() == 3 && schema == "null" => {
                if !bounded_text(&string(key(&decision, "question")?)?, 500, true) {
                    return Err(INVALID);
                }
                None
            }
            "tool_proposal" if decision.len() == 4 => {
                if !tool_name(&string(key(&decision, "name")?)?) {
                    return Err(INVALID);
                }
                let a = key(&decision, "arguments")?;
                if !a.starts_with('{') || a.len() > MAX_ARGS {
                    return Err(INVALID);
                }
                data(a, 0, 12)?;
                data(schema, 0, 64)?;
                let accepted = if schema == "null" {
                    false
                } else {
                    let s: Value = serde_json::from_str(schema).map_err(|_| INVALID)?;
                    serde_json::from_str::<Value>(a).is_ok_and(|v| validate(&s, &v, 0))
                };
                Some(accepted)
            }
            _ => return Err(INVALID),
        };
        serde_json::to_vec(&Check {
            ok: true,
            kind: &kind,
            arguments_valid,
            input_sha256: format!("{:x}", Sha256::digest(input)),
        })
        .map_err(|_| INVALID)
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use serde_json::json;
        fn check(d: Value, s: Value) -> Result<Value, ContractError> {
            let bytes = serde_json::to_vec(&json!({"decision":d,"schema":s})).unwrap();
            serde_json::from_slice(&execute(&bytes)?).map_err(|_| INVALID)
        }
        #[test]
        fn reply_limits_and_question_secrets() {
            assert!(
                check(
                    json!({"version":1,"kind":"reply","message":"🙂".repeat(65536)}),
                    Value::Null
                )
                .is_ok()
            );
            assert!(
                check(
                    json!({"version":1,"kind":"reply","message":"🙂".repeat(65537)}),
                    Value::Null
                )
                .is_err()
            );
            for s in [
                "password",
                "Bearer x",
                "access-token",
                "ap\u{0131}_\u{212a}ey",
                "sk-\u{017f}",
                "\u{be44}\u{bc00}\u{bc88}\u{d638}",
                "\u{85}",
                "x\nz",
            ] {
                assert!(
                    check(
                        json!({"version":1,"kind":"clarify","question":s}),
                        Value::Null
                    )
                    .is_err(),
                    "{s}"
                );
            }
        }
        #[test]
        fn access_token_separator_matches_python_dot() {
            for s in [
                "access-token",
                "accesséTOKEN",
                "access🔑token",
                "access\rtoken",
            ] {
                assert!(sensitive(s), "{s:?}");
            }
            for s in ["access", "access\ntoken", "accessééTOKEN"] {
                assert!(!sensitive(s), "{s:?}");
            }
        }
        #[test]
        fn rejects_duplicate_unknown_and_invalid_utf8() {
            for raw in [
                r#"{"decision":{"version":true,"kind":"reply","message":"ok"},"schema":null}"#,
                r#"{"decision":{"version":1,"kind":"reply","message":"ok","approved":true},"schema":null}"#,
                r#"{"decision":{"version":1,"kind":"tool_proposal","name":"pc.status","arguments":{"a":{"x":1,"x":0}}},"schema":null}"#,
                r#"{"decision":{"version":1,"kind":"reply","message":"\ud800"},"schema":null}"#,
                r#"{"decision":{"version":1,"kind":"tool_proposal","name":"pc.status","arguments":{"a":1e999}},"schema":null}"#,
            ] {
                assert!(execute(raw.as_bytes()).is_err(), "{raw}");
            }
            assert!(execute(&[0xff]).is_err());
        }
        #[test]
        fn proposal_shapes_not_authority() {
            let s = json!({"type":"object","properties":{"n":{"type":"integer","minimum":1,"maximum":5}},"required":["n"],"additionalProperties":false});
            for (v, accepted) in [
                (json!(3), true),
                (json!(3.0), false),
                (json!(true), false),
                (json!(6), false),
            ] {
                let d = json!({"version":1,"kind":"tool_proposal","name":"home.test","arguments":{"n":v}});
                assert_eq!(
                    check(d.clone(), s.clone()).unwrap()["arguments_valid"],
                    accepted
                );
                assert_eq!(check(d, Value::Null).unwrap()["arguments_valid"], false);
            }
        }
    }
}

/// P4 lifecycle metadata oracle. It has no database or execution authority.
pub mod lifecycle {
    use super::{ContractError, identifier};
    use serde::{Deserialize, Serialize};
    use sha2::{Digest, Sha256};
    pub const MAX_INPUT: usize = 16 * 1024;
    const MAX_COUNTER: u64 = i64::MAX as u64;

    #[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
    #[serde(rename_all = "SCREAMING_SNAKE_CASE")]
    enum State {
        Queued, Running, Paused, WaitingInput, Unknown, Completed, Failed, Cancelled,
    }

    #[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
    #[serde(deny_unknown_fields)]
    struct Snapshot {
        id: String,
        project: String,
        session_id: String,
        state: State,
        revision: u64,
        owner_token: u64,
        fence: u64,
    }

    impl Snapshot {
        fn valid(&self) -> bool {
            identifier(&self.id) && identifier(&self.project) && identifier(&self.session_id)
                && [self.revision, self.owner_token, self.fence].iter().all(|&n| n <= MAX_COUNTER)
        }
        fn bound(&self, other: &Self) -> bool {
            self.valid() && other.valid() && self.id == other.id
                && self.project == other.project && self.session_id == other.session_id
        }
    }

    #[derive(Debug, Deserialize)]
    #[serde(rename_all = "snake_case")]
    enum Action { Claim, Stop, StopResult, Steer, Resume, Finish, Recover, Wake }

    // Only the Core classifies authenticated receipts and pending approval
    // requests. Neither arbitrary SQL nor adapter/model text crosses this wire.
    #[derive(Debug, Deserialize)]
    #[serde(rename_all = "SCREAMING_SNAKE_CASE")]
    enum StopTarget { Paused, Cancelled }

    impl StopTarget {
        fn state(self) -> State {
            match self { Self::Paused => State::Paused, Self::Cancelled => State::Cancelled }
        }
    }

    #[derive(Debug, Deserialize)]
    #[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
    enum Decision {
        Claim {},
        Stop { target: StopTarget, withdrawal_pending: bool },
        StopResult { target: StopTarget, revoked: bool },
        Steer {},
        ResumeReady {},
        ResumeStatus { status: String },
        ResumeFailure {},
        Finish { outcome: State },
        Recover {},
        Wake { outcome: State },
    }

    #[derive(Debug, PartialEq, Eq, Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Binding {
        id: String,
        task_id: String,
        name: String,
        revision: String,
        effect: String,
        args_sha256: String,
    }
    impl Binding {
        fn valid(&self) -> bool {
            [&self.id, &self.task_id, &self.name, &self.revision, &self.effect]
                .iter().all(|s| identifier(s))
                && self.args_sha256.len() == 64
                && self.args_sha256.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        }
    }

    #[derive(Debug, Deserialize)]
    #[serde(deny_unknown_fields)]
    struct FinishEvent { task_id: String, session_id: String, seq: u64, state: State, revision: u64 }

    #[derive(Debug, Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Outbox { project: String, task_id: String, event_seq: u64, task_revision: u64, state: String }

    #[derive(Debug, Deserialize)]
    #[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
    enum Request {
        Plan { before: Snapshot, executor: u64, decision: Decision },
        Transition { action: Action, before: Snapshot, after: Snapshot, executor: u64 },
        Claim { current: Snapshot, claim: Snapshot, project: String, executor: u64,
                running: bool, revision: bool },
        Idempotency { old: Binding, new: Binding },
        Outbox { task: Snapshot, event: FinishEvent, outbox: Outbox },
    }

    fn plan(decision: Decision, before: &Snapshot, executor: u64) -> Option<Snapshot> {
        use State::*;
        let (action, state) = match decision {
            Decision::Claim {} => (Action::Claim, Running),
            Decision::Stop { target, withdrawal_pending } =>
                (Action::Stop, if withdrawal_pending { Unknown } else { target.state() }),
            Decision::StopResult { target, revoked } =>
                (Action::StopResult, if revoked { target.state() } else { Unknown }),
            Decision::Steer {} => (Action::Steer, Queued),
            Decision::ResumeReady {} => (Action::Resume, Queued),
            Decision::ResumeStatus { status } => (Action::Resume, match status.as_str() {
                "PREPARED" | "IN_FLIGHT" | "UNKNOWN" | "DISPATCHED" => Unknown,
                "FAILED" => Failed,
                "CANCELLED" | "REJECTED" | "NEED_INPUT" | "PREVIEW" | "UNAVAILABLE" => WaitingInput,
                _ => return None,
            }),
            Decision::ResumeFailure {} => (Action::Resume, Failed),
            Decision::Finish { outcome } => (Action::Finish, outcome),
            Decision::Recover {} => (Action::Recover, Paused),
            Decision::Wake { outcome } => (Action::Wake, outcome),
        };
        let mut after = before.clone();
        after.state = state;
        if matches!(action, Action::Claim) {
            after.owner_token = executor;
            after.fence = before.fence.checked_add(1)?;
        }
        if matches!(action, Action::Stop | Action::Steer) {
            after.revision = before.revision.checked_add(1)?;
        }
        transition(action, before, &after, executor).then_some(after)
    }

    fn transition(action: Action, b: &Snapshot, a: &Snapshot, executor: u64) -> bool {
        use State::*;
        if !b.bound(a) || executor == 0 || executor > MAX_COUNTER { return false; }
        if matches!(action, Action::Claim) {
            return b.state == Queued && a.state == Running && a.owner_token == executor
                && b.fence.checked_add(1) == Some(a.fence) && a.revision == b.revision;
        }
        if b.owner_token != a.owner_token || b.fence != a.fence { return false; }
        let inc = u64::from(matches!(action, Action::Stop | Action::Steer));
        if b.revision.checked_add(inc) != Some(a.revision) { return false; }
        match action {
            Action::Claim => false,
            Action::Stop => !matches!(b.state, Completed | Failed | Cancelled) &&
                matches!(a.state, Paused | Cancelled | Unknown),
            Action::StopResult => b.state == Unknown && matches!(a.state, Paused | Cancelled | Unknown),
            Action::Steer => matches!(b.state, Running | Queued | Paused | WaitingInput) && a.state == Queued,
            Action::Resume => matches!(b.state, Paused | WaitingInput | Unknown) &&
                matches!(a.state, Queued | Unknown | Failed | WaitingInput),
            Action::Finish => b.state == Running && b.owner_token == executor &&
                matches!(a.state, Completed | Failed | Paused | WaitingInput | Unknown),
            Action::Recover => matches!(b.state, Running | Queued) && a.state == Paused,
            Action::Wake => matches!(b.state, Paused | Unknown) && matches!(a.state, Completed | Failed | Unknown),
        }
    }

    #[derive(Serialize)]
    struct Response { ok: bool, allowed: bool, input_sha256: String }

    #[derive(Serialize)]
    struct PlanResponse { ok: bool, after: Option<Snapshot>, input_sha256: String }

    pub fn execute(input: &[u8]) -> Result<Vec<u8>, ContractError> {
        if input.len() > MAX_INPUT { return Err(ContractError("INVALID_LIFECYCLE")); }
        let req: Request = serde_json::from_slice(input).map_err(|_| ContractError("INVALID_LIFECYCLE"))?;
        let allowed = match req {
            Request::Plan { before, executor, decision } => return serde_json::to_vec(&PlanResponse {
                ok: true, after: plan(decision, &before, executor),
                input_sha256: format!("{:x}", Sha256::digest(input)),
            }).map_err(|_| ContractError("INVALID_LIFECYCLE")),
            Request::Transition { action, before, after, executor } =>
                transition(action, &before, &after, executor),
            Request::Claim { current, claim, project, executor, running, revision } =>
                current.bound(&claim) && identifier(&project) && current.project == project
                && executor > 0 && executor <= MAX_COUNTER
                && current.owner_token == executor && claim.owner_token == executor
                && current.fence == claim.fence && current.fence > 0
                && (!running || current.state == State::Running)
                && (!revision || current.revision == claim.revision),
            Request::Idempotency { old, new } => old.valid() && new.valid() && old == new,
            Request::Outbox { task, event, outbox } => task.valid()
                && matches!(task.state, State::Completed | State::Failed)
                && event.task_id == task.id && event.session_id == task.session_id
                && event.state == task.state && event.revision == task.revision
                && event.seq > 0 && event.seq <= MAX_COUNTER
                && outbox.project == task.project && outbox.task_id == task.id
                && outbox.event_seq == event.seq && outbox.task_revision == task.revision
                && outbox.state == "PENDING",
        };
        serde_json::to_vec(&Response { ok: true, allowed,
                    input_sha256: format!("{:x}", Sha256::digest(input)) })
            .map_err(|_| ContractError("INVALID_LIFECYCLE"))
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        fn row(state: State, owner: u64, fence: u64, revision: u64) -> Snapshot {
            Snapshot { id: "task".into(), project: "project".into(), session_id: "session".into(),
                       state, owner_token: owner, fence, revision }
        }
        #[test]
        fn claims_and_fences() {
            assert!(transition(Action::Claim, &row(State::Queued, 0, 0, 0),
                    &row(State::Running, 3, 1, 0), 3));
            assert!(!transition(Action::Claim, &row(State::Queued, 0, 0, 0),
                    &row(State::Running, 3, 0, 0), 3));
            assert!(!transition(Action::Claim, &row(State::Queued, 0, MAX_COUNTER, 0),
                    &row(State::Running, 3, MAX_COUNTER, 0), 3));
        }
        #[test]
        fn terminal_and_cancel_guards() {
            assert!(!transition(Action::Resume, &row(State::Completed, 3, 1, 0),
                    &row(State::Queued, 3, 1, 0), 3));
            assert!(transition(Action::Stop, &row(State::Running, 3, 1, 0),
                    &row(State::Unknown, 3, 1, 1), 3));
            assert!(!transition(Action::StopResult, &row(State::Cancelled, 3, 1, 1),
                    &row(State::Paused, 3, 1, 1), 3));
            assert!(!transition(Action::Finish, &row(State::Running, 2, 1, 0),
                    &row(State::Completed, 2, 1, 0), 3));
        }
        #[test]
        fn cross_project_and_strict_wire() {
            let b = row(State::Paused, 1, 1, 1);
            let mut a = row(State::Queued, 1, 1, 1);
            a.project = "other".into();
            assert!(!transition(Action::Resume, &b, &a, 1));
            assert!(execute(br#"{"kind":"idempotency","old":{},"new":{}}"#).is_err());
            assert!(execute(br#"{"kind":"claim","kind":"claim"}"#).is_err());
            assert!(execute(&vec![b' '; MAX_INPUT + 1]).is_err());
        }

        #[test]
        fn plans_bind_withdrawal_and_reject_stale_finish() {
            let running = row(State::Running, 3, 4, 5);
            let stopped = plan(
                Decision::Stop {
                    target: StopTarget::Cancelled,
                    withdrawal_pending: true,
                },
                &running,
                3,
            )
            .unwrap();
            assert_eq!(stopped, row(State::Unknown, 3, 4, 6));
            assert_eq!(
                plan(
                    Decision::StopResult {
                        target: StopTarget::Cancelled,
                        revoked: false,
                    },
                    &stopped,
                    3,
                ),
                Some(row(State::Unknown, 3, 4, 6))
            );
            assert!(plan(Decision::Finish { outcome: State::Completed }, &stopped, 3).is_none());
            assert!(plan(Decision::Finish { outcome: State::Completed }, &running, 4).is_none());
            assert!(plan(Decision::Recover {}, &running, 4).is_some());
            assert!(plan(Decision::Claim {}, &row(State::Queued, 0, MAX_COUNTER, 0), 3).is_none());
        }

        #[test]
        fn plan_wire_binds_input_and_rejects_unexpected_observations() {
            let request = serde_json::json!({
                "kind": "plan", "executor": 3, "before": row(State::Paused, 3, 1, 2),
                "decision": {"action": "resume_status", "status": "DISPATCHED"}
            });
            let wire = serde_json::to_vec(&request).unwrap();
            let reply: serde_json::Value = serde_json::from_slice(&execute(&wire).unwrap()).unwrap();
            assert_eq!(reply["after"], serde_json::json!(row(State::Unknown, 3, 1, 2)));
            assert_eq!(reply["input_sha256"], format!("{:x}", Sha256::digest(&wire)));
            let mut malformed = request;
            malformed["decision"] = serde_json::json!({"action": "resume_ready", "status": "DISPATCHED"});
            assert!(execute(&serde_json::to_vec(&malformed).unwrap()).is_err());
        }
    }
}
