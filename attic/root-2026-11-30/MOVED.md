# Root Tidy Audit — 2026-11-30 (`attic/root-2026-11-30/`)

Top-level files at the repository root were audited against:
- `osiris_cli/` (and the `osiris/` package re-export shims)
- `tests/` (including `tests/test_packaging.py`, `tests/test_claims.py`, and policy fixtures)
- `pyproject.toml` (`[project.scripts]` entry points and `[tool.setuptools] py-modules`)
- `.github/workflows/`
- `docs/`, `papers/`, `experiments/`
- `.zenodo.json` and `CITATION.cff`

Only top-level files with **zero** imports or references across all of the above (and not standard root metadata/configuration files such as `README.md`, `LICENSE`, `pyproject.toml`, `.zenodo.json`, `CITATION.cff`, `.gitignore`, `CLAUDE.md`, `GEMINI.md`, `AGENTS.md`, `POLICY.md`, `requirements.txt`) were moved with `git mv`.

## Moved Files

| Old Path | New Path | Reason |
|---|---|---|
| `.gcloudignore` | `attic/root-2026-11-30/.gcloudignore` | Unreferenced across `osiris_cli/`, `tests/`, `pyproject.toml`, `.github/workflows`, `docs/`, `papers/`, `experiments/`, `.zenodo.json`, and `CITATION.cff`; legacy Cloud Build ignore file. |
| `OSIRIS_README.md` | `attic/root-2026-11-30/OSIRIS_README.md` | Unreferenced by `osiris_cli/`, `tests/`, `pyproject.toml`, `.github/workflows`, `docs/`, `papers/`, `experiments/`, `.zenodo.json`, and `CITATION.cff`; superseded by canonical `README.md`. |
| `RELEASE_NOTES_v6.2.0.md` | `attic/root-2026-11-30/RELEASE_NOTES_v6.2.0.md` | Unreferenced across all code, tests, workflows, docs, papers, experiments, and metadata (`RELEASE_NOTES_v4.5.2.md` is kept at root because `osiris_cli/claims.py` and `osiris_cli/train.py` reference it). |
| `RELEASE_NOTES_v6.2.1.md` | `attic/root-2026-11-30/RELEASE_NOTES_v6.2.1.md` | Unreferenced across all code, tests, workflows, docs, papers, experiments, and metadata. |
| `RELEASE_NOTES_v6.2.2.md` | `attic/root-2026-11-30/RELEASE_NOTES_v6.2.2.md` | Unreferenced across all code, tests, workflows, docs, papers, experiments, and metadata. |
| `RELEASE_NOTES_v6.2.3.md` | `attic/root-2026-11-30/RELEASE_NOTES_v6.2.3.md` | Unreferenced across all code, tests, workflows, docs, papers, experiments, and metadata. |
| `RELEASE_NOTES_v6.2.4.md` | `attic/root-2026-11-30/RELEASE_NOTES_v6.2.4.md` | Unreferenced across all code, tests, workflows, docs, papers, experiments, and metadata. |
| `RELEASE_NOTES_v6.2.5.md` | `attic/root-2026-11-30/RELEASE_NOTES_v6.2.5.md` | Unreferenced across all code, tests, workflows, docs, papers, experiments, and metadata. |
| `REVIEWER_REBUTTAL.md` | `attic/root-2026-11-30/REVIEWER_REBUTTAL.md` | Unreferenced across `osiris_cli/`, `tests/`, `pyproject.toml`, `.github/workflows`, `docs/`, `papers/`, `experiments/`, `.zenodo.json`, and `CITATION.cff`; standalone legacy rebuttal draft. |
| `osiris_torsion_core.pyx` | `attic/root-2026-11-30/osiris_torsion_core.pyx` | Unreferenced in `pyproject.toml` build config, `osiris_cli/`, `tests/`, `.github/workflows`, `docs/`, `papers/`, `experiments/`, `.zenodo.json`, and `CITATION.cff` (`osiris_torsion_core_py.py` is the packaged pure-Python implementation in `py-modules`). |
| `paper.md` | `attic/root-2026-11-30/paper.md` | Unreferenced across `osiris_cli/`, `tests/`, `pyproject.toml`, `.github/workflows`, `docs/`, `papers/`, `experiments/`, `.zenodo.json`, and `CITATION.cff`; legacy root manuscript draft superseded by `papers/`. |
