# Incomplete invocations

## 2026-12-12 shard-07 (Phase 5)

- Command: `xargs -a /tmp/shard07.txt python -m pytest -q -p no:cacheprovider`
- Outcome: **cancelled by a server restart after the tool's 1,700 s timeout**; it is not a
  pass and its duration is not included in any total.
- Recovery: the shard was split into shard-07a (22 files) and shard-07b (21 files) for
  Phase 5; both completed.
- Phase 6 pre-split shard-07 into 07a/07b (21/21 files); both completed in 24.24 s and
  28.92 s.

No failing assertion was observed in the cancelled invocation before it was killed; the
absence of a failure in a killed run is not evidence of a pass.
