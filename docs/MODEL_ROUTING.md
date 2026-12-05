# Model routing for OSIRIS skills

Models propose; policy authorizes; adapters execute. This page describes how a skill's model is chosen
(`osiris_cli/skill_router.py`), how every provider is called through one client
(`osiris_cli/providers/unified.py`), and how the `deploy-to-vercel` skill turns a model's proposal
into governed commands (`osiris_cli/vercel_deploy.py`).

## Providers

| Provider | Transport | Credential or endpoint | Counts as | Model ids from |
|---|---|---|---|---|
| `ollama` | `/api/chat` (NDJSON streaming, `format` for JSON, native tools) | `OLLAMA_HOST` (default `http://127.0.0.1:11434`) | on device | `/api/tags` |
| `gemini` | `osiris_cli.gemini_gateway` only (redaction, token budget, call ledger) | `GEMINI_API_KEY` or `GOOGLE_API_KEY` | cloud | the gateway's model listing; only `gemini-*` ids are routable |
| `mistral` | OpenAI-compatible | `MISTRAL_API_KEY` | cloud | `/models` |
| `qwen` | OpenAI-compatible (DashScope, `json_object` mode) | `DASHSCOPE_API_KEY`; region via `OSIRIS_QWEN_BASE_URL` | cloud | `/models`, or the operator pin `OSIRIS_QWEN_MODEL` when the listing is unavailable |
| `nvidia` | OpenAI-compatible (NVIDIA NIM) | `NVIDIA_API_KEY` | cloud | `/models`, or the operator pin `OSIRIS_NVIDIA_MODEL` when the listing is unavailable |
| `openai` | OpenAI-compatible | `OPENAI_API_KEY` | cloud | `/models` |
| `local` | OpenAI-compatible, keyless (llama.cpp, LM Studio, vLLM) | `OSIRIS_LOCAL_BASE_URL` (optional `OSIRIS_LOCAL_API_KEY`) | on device only for loopback/private hosts | `/v1/models` or `OSIRIS_LOCAL_MODEL` |
| `gemma` | OpenAI-compatible Gemma endpoint, keyless | `OSIRIS_GEMMA_ENDPOINT` (optional `OSIRIS_GEMMA_API_KEY`) | on device only for loopback/private hosts | `/v1/models` or `OSIRIS_GEMMA_MODEL` |

Gemma models served by Ollama (for example `gemma3:1b`) are routed as `ollama` models of the `gemma` family.
No model id, context limit or price is invented: ids come from a provider's own listing or from the
operator. `osiris providers env` shows which variables are set (names only, never values).

## Per-skill routes

| Skill | Task | Tier | Leaves the device by default | Family order |
|---|---|---|---|---|
| `osiris-preflight-check` | validation | edge | no | gemma, qwen, llama, phi, smollm |
| `osiris-claims-grounding-audit` | validation | edge | no | qwen, gemma, llama |
| `osiris-dual-node-sync` | parsing | edge | no | gemma, qwen, llama |
| `osiris-sandbox-patch` | code | workstation | no | qwen, deepseek, nemotron, llama, gemma, mistral |
| `deep-research` | research | frontier | yes, when a key is set | gemini, mistral, qwen |
| `exotic-physics-paper` | writing | frontier | yes, when a key is set | gemini, mistral, qwen |
| `deploy-to-vercel` | orchestration (tools + JSON) | frontier | yes, when a key is set | gemini, mistral, qwen |

- **edge:** local only; the smallest installed model first, so it fits Node Alpha.
- **workstation:** local only; the largest model that fits free RAM/VRAM first (Node Beta).
- **frontier:** the best cloud model of the first available family, then the best model of another cloud
  provider, then two local models as the offline fallback.
- **code hints:** for skills that set `family_hints` (currently `osiris-sandbox-patch`), model ids
  containing a hint (e.g. `coder`, `codestral`) rank above the vendor tier naming within the same
  family, below the operator pin. A naming convention, not a measured ranking: the bench ledger
  holds the measured evidence.

Within a cloud family the operator's `OSIRIS_<PROVIDER>_MODEL` pin wins, then the vendor's tier naming
(`pro`, `large`/`medium`, `max`/`plus`), then the model id. The tier naming is a naming convention, not a
measured quality ranking, and the decision says so. A skill without an entry gets a local-only default.

## Flags and environment

| Control | Effect |
|---|---|
| `--provider P` | run on provider `P` only (an explicit cloud provider is allowed even for an edge skill) |
| `--model M` | run model `M` only; with `--provider`, an id the provider does not list is accepted as the operator's own declaration |
| `--local-only`, `OSIRIS_LOCAL_ONLY=1`, `OSIRIS_NO_CLOUD=1` | nothing leaves the device; an explicit cloud provider is then REFUSED, never silently run locally |

The flags work on `osiris skills route`, `osiris deploy vercel`, and in the REPL directly after the
skill name: `/skill deep-research --provider mistral --model mistral-large-latest <task>`.

## What is guaranteed

- Every decision is deterministic and sealed (`osiris.skill-route-decision.v1`, RFC 8785 canonical JSON
  and SHA-256); `skill_router.verify()` detects any edit.
- Structured output is validated locally against the requested schema (`providers/schema_guard.py`).
  Schemas that use a keyword the validator cannot enforce are refused, never partially applied.
- Tool calls from every provider are normalized and validated against the offered schema
  (`providers/tool_shim.py`); unoffered tools and invalid arguments are failed attempts, never actions.
- Fallbacks are ordered and recorded attempt by attempt; when every target fails, the result is not ok.
  A stream never switches provider after text has been shown.
- A provider's canned mock output is never accepted as a model answer.
- `/skill` keeps EXEC_GATE, the SYS-024 claims firewall, probes, the grounding audit and the
  hash-chained `living/exchanges.jsonl` record; the record now carries the route decision hash.
- `deploy-to-vercel` commands are built from fixed templates, never from model text, and run only with
  `--execute` through `osiris_cli/exec_kernel.py` (MUTATE/ASK, one receipt per step).

## Verification

```bash
osiris providers env --json
```

```bash
osiris skills list
```

```bash
osiris skills route deploy-to-vercel --json
```

```bash
osiris deploy vercel --project-dir . --task "Deploy a preview"
```

```bash
pytest -o cache_dir=/tmp/osiris_pytest_cache -q tests/test_schema_guard_and_tool_shim.py tests/test_unified_client.py tests/test_skill_router.py tests/test_vercel_deploy.py tests/test_skill_routing_cli_and_repl.py tests/test_unified_skills.py
```
