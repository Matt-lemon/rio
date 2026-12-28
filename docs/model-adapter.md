# Replaceable model slot

`rio_core.py` reads `LLM_BASE_URL`, `LLM_MODEL`, sampling/time limits and an optional API key from local configuration. It builds payloads for an OpenAI-compatible chat-completions HTTP endpoint; this is a protocol choice, not a dependency on OpenAI's hosted API or Codex source code.

`core/context_tools.py` and `core/execution/planner.py` parse bounded model proposals. Tool names/arguments still pass through current Catalog validation and adapter permissions. Unparseable, missing, changed or ambiguous plans are not new permissions. Changing endpoint/model does not move identity, state, memory or policy into weights.

The planner, tool selector and ordinary response path have different payload/limit requirements. The existing contract is not a universal adapter for every model/API. Identical prompt/tool behavior across models, multimodal support, automatic model downloads and automatic GPU/server startup are **not implemented** guarantees.

The offline demo never calls this endpoint. For optional conversation use, copy a generic identity configuration and set the endpoint for a model you are entitled to run. Model weights and their licenses remain separate; this preview makes no model-quality claim.

## v0.2 preview routing

No primary provider is set by default. The split Core may opt in to
`RIO_MODEL_ROUTING=configured` with an explicit HTTPS primary URL, model ID and
credential from the environment. `RIO_PRIMARY_LLM_PROTOCOL=deepseek` and
`RIO_LOCAL_LLM_PROTOCOL=gemma` are optional compatibility switches, not provider
discovery. The independent loopback fallback takes its exact model ID from
`RIO_LOCAL_LLM_MODEL` (default `local-model`). This does not enroll the arithmetic
pilot, which has its own fixed fixture boundary. See the
[v0.2 release notes](release/v0.2.0-preview.md) before enabling routing.
