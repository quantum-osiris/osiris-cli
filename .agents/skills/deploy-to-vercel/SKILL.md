---
name: deploy-to-vercel
description: Plan and run a governed Vercel deployment of a linked project in this workspace. A routed model proposes a schema-validated plan (pull, build, deploy), deterministic code builds the vercel CLI commands, and nothing runs without --execute plus a per-step operator confirmation. Use when deploying a workspace project to a Vercel preview or, with explicit --prod approval, to production.
---

# OSIRIS Deploy to Vercel

Models propose; policy authorizes; adapters execute. The model never runs a command and never writes an argv: it inspects the project through one read-only tool and submits a plan that must validate against a strict schema. `osiris_cli/vercel_deploy.py` turns a validated plan into fixed `vercel` CLI commands, and every command goes through `osiris_cli/exec_kernel.py` with an operator confirmation and a hash-chained receipt.

## When to Use

- Deploying a project inside the current workspace to a Vercel preview
- Promoting to production, only when the operator explicitly passes `--prod`
- Checking what a deployment would do before running it (a dry run is the default)

## Steps

1. **Check prerequisites (operator):**
   - The Vercel CLI is installed and logged in (`vercel whoami`). OSIRIS never puts a token on a command line.
   - The project is linked (`vercel link` writes `.vercel/project.json`). OSIRIS never creates or links Vercel projects.
2. **Inspect the route:** `osiris skills route deploy-to-vercel --json` prints the sealed routing decision.
3. **Plan and dry run:**

   ```bash
   osiris deploy vercel --project-dir . --task "Deploy the docs site to a preview"
   ```

   - The model may call `inspect_project` (read-only: framework from dependency names, script names, lockfile, whether `vercel.json` exists, linked status; it never opens `.env` files) and must finish with `submit_deploy_plan`.
   - The plan is rejected unless it validates against `PLAN_SCHEMA`: `target` is `preview` or `production`; `steps` come from `pull`, `build`, `deploy` in that order and end with `deploy`; `env_names` holds variable names only; no other keys.
   - Policy then refuses a production target without `--prod`, an unlinked project, and a project directory outside the workspace. A model that never submits a valid plan ends the run; the next routed model is tried and every failure is listed.
4. **Execute (operator):** re-run with `--execute`. Each command (`vercel pull --yes --environment=preview`, `vercel build`, `vercel deploy --prebuilt`, with `--prod` added only for an approved production target) is classified by `exec_kernel` as MUTATE/ASK, shown, and run only after a `[y/N]` confirmation. Execution stops at the first declined or failed step.
5. **Record:** keep the `--json` output. It carries the route `decision_sha256`, the `plan_sha256`, the commands and each step's exec-journal `receipt_id`.

## Model Routing

- Model calls for this skill go through `osiris_cli/skill_router.py` (orchestration, tool calls and JSON required). Frontier tier: a configured cloud model is tried first in the family order gemini, mistral, qwen, only when its key is set and neither `--local-only` nor `OSIRIS_NO_CLOUD` is in force. Installed local models follow as the offline fallback, in the order qwen, llama, mistral, gemma. Within a cloud family the operator's `OSIRIS_<PROVIDER>_MODEL` pin wins, then the vendor's tier naming, which is a naming convention and not a measured quality ranking.
- Tool calls are normalized across providers and validated against the offered schema; a call to an unoffered tool or with invalid arguments is a failed attempt, never an action.
- Inspect the sealed decision before running: `osiris skills route deploy-to-vercel --json`.
- Override for one run: `osiris deploy vercel --provider <provider> --model <model>`; force on-device with `--local-only` (or `OSIRIS_LOCAL_ONLY=1`). An explicit cloud provider together with `--local-only` is refused, never silently run locally.
- Provider keys and endpoints come from the environment only; `osiris providers env` lists which are set, never their values.

## Gotchas

- **Production by accident:** a plan asking for `production` is refused unless the operator passed `--prod`; when it applies, the dry run shows `--prod` on the build and deploy commands.
- **Non-interactive shells:** without a TTY every confirmation declines, so `--execute` stops at the first step. Run it from a real terminal.
- **Secrets:** environment variable values are never part of a plan. Set them in the Vercel dashboard or with `vercel env` yourself.
