# VIBE_HANDOVER.md — OSIRIS-VIBE-TAKEOVER-20261214-01

Updated: 2026-12-14 (UTC) · Agent: Mistral Vibe (external development agent; NOT an OSIRIS runtime provider)

## Recovered OpenCode checkpoint

- Last OpenCode state: provider.free-limit HTTP 429; final artifact `C:\Users\osiri\AppData\Local\Temp\opencode\p1_act02a_fp.sh` created but never executed.
- Terminal P1 state recovered from `osiris-terminal/BLOCKERS.md` / `BUILD_STATUS.md` (updated 2026-12-14T15:20Z): P0 PASSED (APK sha256 `11B7F49B…614F`, installed in place, data preserved); ACT-01/B-02 RESOLVED (editable install of osiris-cli 6.2.5 into `~/.venvs/osiris-alpha`, canonical entry point `osiris_cli.osiris_repl:main`); B-07 OPEN (mitigated via `~/.bashrc` guards only).
- ACT-02A source convergence CONFIRMED byte-identical Beta↔Alpha:
  - `osiris_cli/ollama_bootstrap.py` = `1ee8fcd7a0991fbc55142409b01a56bd99dd5165540dfee20b4250cf9a654e2b`
  - `osiris_ollama.py` = `6f82aee6615d7b72ac9238082c30be2a1f6d5239b9084d201dd711b2cfb05906`
  - Alpha recovery dir `~/.osiris/backups/p1-act02a-20261214/` present on device (pre-change copies).
- Alpha device: `RFGLA2L296N` reachable via Windows adb (`/mnt/c/Users/osiri/AppData/Local/Android/Sdk/platform-tools/adb.exe`); WSL adb sees no device (B-04, expected). Device checkout `5a5a077f` (main), 123 working-tree entries. Ollama on device: only `llama3.2:3b` (restored inventory), server on 11434.

## Repository state at handover (osiris-cli, branch fix/acp-security-hardening, HEAD f93333ce)

- Pre-existing operator/agent modifications preserved; `git diff --check` clean.
- Vibe modifications this session (all uncommitted, per propose-only rules):
  - `tests/test_ollama_bootstrap.py` — hermeticity fix: `test_autostart_never_pulls_without_operator` now delenvs `OSIRIS_OLLAMA_AUTOSTART`/`OSIRIS_OLLAMA_AUTOPULL` (operator shell exports both =0; ambient leak caused 1 spurious failure).
  - `osiris_cli/orchestration/task_protocol.py` — ACT-13: `open_message` rejects duplicate JSON keys (`DUPLICATE_FIELD`) and non-object bodies (`BAD_BODY`) with controlled `TaskProtocolError` before the envelope/body node-id binding.
  - `osiris_cli/engineering_proposal.py` — NEW: ACT-14/15/16 proposal IR (`osiris.engineering.proposal/v1`) + deterministic compiler (schema → confinement → pre-image → exact anchor → post-image → AST → difflib patch → RFC 8785 artifact digest → policy) + `grant_for`/`grant_digest` (artifact-bound, revision-chained grants).
  - `osiris_cli/engineering_lifecycle.py` — model now proposes IR JSON (not raw diffs); per-attempt compiled artifact, artifact-bound grant, fresh lease per revision (`intent_digest=artifact_sha256`, `parent_lease_id` chain, spawn/memory/output/wall budgets), lease re-verified before write; raw/IR/patch/artifact preserved separately per attempt.
  - `tests/test_task_protocol_strict.py`, `tests/test_engineering_proposal.py` — NEW; `tests/test_engineering_lifecycle.py` updated to IR fake.

## Test evidence (actual exit codes captured)

- Focused acquisition+protocol+compiler set: `35 passed` (RC=0) then `73 passed` (RC=0) then broader related set `71 passed` (RC=0).
- FULL Beta suite on the final modified tree (after the Android `/etc`-symlink hardening): `5192 passed, 43 skipped, 0 failed in 783.63s`, recorded RC=0 (`/tmp/vibe_scratch/full_regression2.rc`); HEAD `f93333ce`. Earlier full run on the pre-hardening tree: `5192 passed, 43 skipped in 784.33s`, RC=0, tree digest `05ce8653…`.
- Alpha focused suite on the physical device (synced files, osiris-alpha venv): `73 passed in 5.61s`, RC=0.
- `py_compile` OK on all touched modules; `git diff --check` OK.

## ACT-02A / B-07 containment evidence (Beta + physical Alpha)

Beta (`osiris-terminal/evidence/P1/act02a/`):
- Instrumented boot + denial probes against live 11434: `CLI_DENY_EXIT=2`, `ALLOWLIST_DENY_EXIT=2`, `unauthorized_acquisition_calls=0`, `unauthorized_process_launches=0` (`probe_instrumented.txt`, `blackbox_probe.txt`).
- Port 9 = CONNECTION REFUSED (0.000s), not "closed-by-timeout"; 11434 = operational snap `ollama serve` (pid 565) — no stray process, nothing killed (`port_process_audit.txt`).
- Pipeline exit-status defect corrected via `PIPESTATUS`/pipefail (python exit 2 vs head 0).
- SHA-256 store manifests (`/var/snap/ollama/common/models`, 65 files) before/after full matrix: `STORE_MANIFEST_IDENTICAL`, `API_TAGS_IDENTICAL` (10 models unchanged).

Physical Alpha (A5 PTY, clean env — no .bashrc, no OSIRIS_OLLAMA_* vars), evidence in `evidence/P1/act02a/alpha/`:
- Canonical `osiris` console in a real PTY: boot line `Ollama up at http://localhost:11434 · 1/8 models installed` + `model acquisition disabled: … (operator action: … --authorize-download …)` — NO pull.
- Real inference: `/chat Reply with exactly one word: ACK` → `ACK` (llama3.2:3b, 28s). `/exit` → session closed, shell alive.
- On-device denial probe `--pull qwen3:8b` (no flag) → `model acquisition denied`, exit 2.
- Store manifests 9 files before/after: `STORE_IDENTICAL`; API tags `['llama3.2:3b']` unchanged. Exchange ledger `verify_chain` INTACT (3 entries, head d07c33d89b23), 0 orphans.
- Classification: B-07 runtime-level default-deny DEMONSTRATED on device → `IMPLEMENTED_AND_VERIFIED` (launcher-level env injection remains ACT-03).

## ACT-02B — Alpha runtime dependencies: RESOLVED

- Before: `pip check` rc=1, osiris-cli 6.2.5 missing requests, pyyaml, rich, networkx, rfc8785 in `~/.venvs/osiris-alpha`.
- Fix: offline transfer of the exact Beta-verified pure-Python packages (sha256 manifest, 1283 files, verified on device 0 failures; arch-specific `.so` excluded, WHEEL tags corrected to py3-none-any for pyyaml/charset-normalizer). No network, no new downloads.
- After: `pip check` rc=0 ("No broken requirements found"); imports OK: requests 2.34.2, PyYAML 6.0.4, rich, networkx 3.7, rfc8785 0.1.4 (canon check `{"a":[3,2],"b":1}`), cryptography 51.0.1, pytest 9.2.0, osiris_cli 6.2.5.
- Beta venv `pip check` rc=1 only due to pre-existing third-party range notes (tket/hugr, pyopenssl/cryptography) — out of scope, unchanged.

## ACT-13..ACT-17: implemented and unit-verified

- ACT-13 strict `open_message`: 13 new tests (non-object bodies, dup keys nested/top, missing/wrong-typed identity, unknown fields, envelope/body mismatch) — all controlled `TaskProtocolError`; 22/22 passed with existing protocol tests.
- ACT-14/15 compiler: 11 tests incl. byte-identical determinism, stale preimage, ambiguous anchor (0/2), empty edit, BAD_AST, traversal+symlink escape, unknown op/profile, grant binding; 73/73 focused passed.
- ACT-16: lease per attempt bound to compiled artifact digest + grant digest (authorize id + artifact + scope + ops + max_attempts + profile + prohibited side effects), `parent_lease_id` chain, budgets passed to `LeaseStore.acquire`, lease re-read and verified before any write.
- ACT-17: `osiris engineering run … --authorize` (CLI verified via --help) drives the compiler path; REPL conversation unchanged and cannot reach a write.

## ACT-18/19 — unassisted engineering qualification (Beta, qwen2.5-coder:7b via local Ollama)

- Fresh signed node-beta advertisement appended to live registry (sequence 15, ttl 1800s, enrolled key; expired ads NOT replayed). `admit_role(code_generation)` → `ollama:qwen2.5-coder:7b`.
- 5 seeded defect tasks, 8 governed runs (evidence: `artifacts/engineering/act18-vibe-20261214/`):
  - VERIFIED: `eng-38e074d11ce7` (nearest-rank percentile boundary, 1 attempt, independently re-verified `verified=True`); `eng-9a8f806e5434` (zero-total score boundary, 1 attempt, re-verified `verified=True`).
  - BLOCKED (preserved): `eng-6d948be4b65c`, `eng-e0c54f72200d` (BAD_JSON — model emitted unescaped quotes), `eng-e9f7df15bc05`, `eng-41caaade2e43` (kvparse: fix did not reject dup keys), `eng-c3d7d847c325`, `eng-a91e9cc1b4fc` (fencing: bool case missed), `eng-201a7aeb8884` (canon: BAD_JSON).
- Result: 2 unassisted successes of 5 tasks (≥2 minimum met); the historical PATCH_EMPTY/BAD_PATCH/PATCH_CONTEXT failure class is gone — rejections are now controlled BAD_JSON/FAILED with full provenance. No manual correction/normalization performed; Vibe authored no target fix.

## Remaining blockers / next executable steps

1. Full Beta regression GREEN on the final tree: 5192 passed / 43 skipped / RC=0 (`full_regression2.rc`). No open test blockers.
2. ACT-03..ACT-07 (Android launcher with restrictive env on child process, session types Linux Shell + OSIRIS Console; runtime interface, not Kotlin port), ACT-08 (16 KB, isolated NDK r28+ evaluation), ACT-09 (candidate APK build; install needs candidate-specific grant), ACT-10 handover.
3. ACT-20..ACT-25 (knowledge retrieval demo, recovery, credential isolation, dual-substrate convergence incl. syncing `tests/test_model_acquisition_policy.py` + updated `test_ollama_bootstrap.py` to Alpha, Kotlin endpoint ACT-24, final regression with frozen manifest + real exit codes).
4. Alpha convergence DONE for the ACT-02A/13/14/15/16 scope (adb push + on-device sha256 verify, all byte-identical to Beta):
   - `osiris_cli/orchestration/task_protocol.py` `b402c395…`, `osiris_cli/engineering_proposal.py` `aaa7c4a7…` (after Android /etc-symlink hardening), `osiris_cli/engineering_lifecycle.py` `a43d357c…`, `tests/test_model_acquisition_policy.py` `3e1fce89…`, `tests/test_ollama_bootstrap.py` `4156d874…`, `tests/test_task_protocol_strict.py` `4e06a3ad…`, `tests/test_engineering_proposal.py` `46ffb702…`, `tests/test_inference_containment_audit.py` `9ef9fb55…`, `tests/test_engineering_lifecycle.py` `47aa9c27…`.
   - Alpha venv also received verified pytest stack (pluggy/iniconfig/_pytest/pytest dist-infos, manifest-verified) so the suite runs in `~/.venvs/osiris-alpha`.

## Session 2 — OSIRIS-VIBE-TAKEOVER-20261214-02 (ACT-03 launcher + ACT-09 candidate)

- B-07 prerequisite re-confirmed from `osiris-terminal/evidence/P1/act02a/alpha/a5_driver_output.txt`
  (`model acquisition disabled` boot line, `ACK` inference, `deny_exit=2`, `STORE_IDENTICAL`, `TAGS_IDENTICAL`).
- **ACT-03 implemented** in `osiris-terminal/upstream/termux-app` (HEAD e634d8f + working-tree changes, 5 modified + 2 new packages):
  - NEW `com.termux.app.osiris.OsirisRuntimeConfig` (pure-JVM validated config from private app storage `osiris/runtime.properties`; confinement under Termux files dir; /sdcard + escape + duplicate-key + empty-allowlist rejection; explicit child env HOME/PREFIX/VIRTUAL_ENV/PATH + OSIRIS_OLLAMA_AUTOPULL=0/AUTOSTART=0/MODELS=llama3.2:3b) and `OsirisSessionLauncher`.
  - `TermuxService.createTermuxSession(ExecutionCommand, HashMap)` overload (existing path delegates with null — Linux Shell unchanged); `TermuxTerminalSessionActivityClient.addNewOsirisSession()`; drawer button `new_osiris_session_button` in `activity_termux.xml` + strings.
  - Tests: `OsirisRuntimeConfigTest` — **18 tests, 0 failures, 1 skipped (POSIX-only on Windows host), GRADLE_RC=0** via `:app:testDebugUnitTest`; main `:app:compileDebugJavaWithJavac` OK.
  - Build method: offline Gradle 7.2 (Windows JDK 11.0.33.1 + isolated SDK `C:\Users\osiri\.osiris-toolchain\android-sdk-p0`) from a throwaway copy at `C:\osiris-vibe-build\termux-app` (Gradle cannot run on UNC; WSL has no native JDK). Build copy only — source of truth is the WSL tree. Robolectric test dep not in any local cache: excluded in the BUILD COPY ONLY (source tree untouched); junit/hamcrest served from a local m2 built out of the WSL gradle cache.
- **ACT-09 candidate built locally, NOT installed** (no candidate-specific grant): APK `termux-app_apt-android-7-debug_arm64-v8a.apk` sha256 `9FD6B22D…CC12B3E`, 35,746,783 bytes, signer `b6da0148…e5e1` (= P0 signer, continuity OK), `zipalign -c -p 4` OK, `:app:assembleDebug` BUILD SUCCESSFUL RC=0. Evidence: `osiris-terminal/artifacts/P1/act09-candidate/CANDIDATE.md`. Acceptance procedure: `osiris-terminal/ACT-03-ACCEPTANCE.md`.
- **ACT-08 quick check on candidate**: all three arm64 libs (`libtermux.so`, `libtermux-bootstrap.so`, `liblocal-socket.so`) have PT_LOAD p_align=4096 → 16 KB NOT satisfied; B-06 remains OPEN (isolated NDK r28+ workstream pending; P0 artifact untouched).
- `osiris-terminal/BLOCKERS.md` B-07 updated to RUNTIME-LEVEL VERIFIED / launcher IMPLEMENTED; `BUILD_STATUS.md` P1 row updated.

### Next executable action
ACT-04/ACT-05 wiring is unchanged Python-side; the blocking item is the **candidate-specific APK install grant** to run `ACT-03-ACCEPTANCE.md` on the Fold. Without it, continue ACT-20/21 (knowledge reuse + recovery tests in osiris-cli) or ACT-24 (Kotlin protocol in osiris-edge-bridge). Do NOT install the candidate without the grant.

## Authorization basis

Operator directive OSIRIS-VIBE-TAKEOVER-20261214-01 (this session) within existing local grants: read-only inspection, local implementation, local tests, existing local model inference (qwen2.5-coder:7b, llama3.2:3b), verified local dependency install, evidence generation, Windows-adb read/exec on RFGLA2L296N. No commits/pushes/deploys/APK installs/model downloads/credential access. `engineering run` used explicit `--authorize vibe-takeover-20261214-act18-*` ids recorded in evidence.
