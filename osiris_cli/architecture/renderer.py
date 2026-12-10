"""Verification-aware Cartographer: manifest builder and JSON / SVG / HTML renderers.

The manifest (`osiris.architecture_manifest.v1`) joins the as-built L0-L8 layer table
(`._core`) with every architecture node the other tracks declare (layer nodes from
`evidence_resolver`, seam contracts from `seam_contracts`, substrate/sync nodes from
`substrate_topology`), each resolved by `evidence_resolver.resolve_all` to one status:
V verified, I implemented, P proposed, B blocked, U unknown. The renderers only draw
what the resolver decided; nothing here upgrades a status.

Determinism: the hashed payload carries no wall-clock time and no machine path, every
list is in a fixed order, and `manifest_sha256` is SHA-256 over the RFC 8785 canonical
bytes of the payload (`_shared.sha256_canonical`, fail-closed without rfc8785).
`verify_manifest` recomputes it.

The track modules are imported lazily (inside functions) so this file loads even when a
track is absent, and so tests can inject fakes through `sys.modules`.
"""

from __future__ import annotations

import argparse
import dataclasses
import fnmatch
import importlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, TextIO, Tuple, Union

from . import _core
from ._shared import is_hex64, sha256_canonical

MANIFEST_SCHEMA = "osiris.architecture_manifest.v1"
DEFAULT_RECEIPTS = "artifacts/architecture_test_receipts.json"
DEFAULT_OUT_STEM = "artifacts/architecture_manifest"

WHITE = "#FFFFFF"
SLATE = "#1E293B"
EMERALD = "#065F46"
BLUE = "#2563EB"
TEAL = "#0D9488"
MUTED = "#64748B"

_STATUS_WORDS = {"V": "verified", "I": "implemented", "P": "proposed", "B": "blocked", "U": "unknown"}

FORMATS: Tuple[str, ...] = ("json", "svg", "html")
LAYER_LANES: Tuple[str, ...] = ("L0", "L1", "L2", "L3", "L4", "L5", "L6", "L7", "L8")
EXTRA_LANES: Tuple[str, ...] = ("SEAM", "SUBSTRATE", "SYNC")
LANES: Tuple[str, ...] = LAYER_LANES + EXTRA_LANES

FALLBACK_CONTROL_WORDING = ("Deterministic Artifact Binding: RFC 8785 canonical JSON (JCS) "
                            "serialized to UTF-8 bytes and hashed with SHA-256")

# Gate-0 secret filename patterns: an export is never written under one of these names.
SECRET_NAME_PATTERNS: Tuple[str, ...] = (
    ".env", ".env.*", "*.env", "*.env.*", "*apikey*", "*api_key*", "*credential*", "*secret*",
    "*token*", "id_rsa*", "id_ed25519*", "*.pem", "*.key", ".netrc", ".git-credentials",
)

_TRACKS = {
    "evidence_resolver": "osiris_cli.architecture.evidence_resolver",
    "seam_contracts": "osiris_cli.architecture.seam_contracts",
    "substrate_topology": "osiris_cli.architecture.substrate_topology",
}

ReceiptsArg = Union[None, str, Path, Mapping[str, Any]]


# ── helpers ──────────────────────────────────────────────────────────────────

def _track(name: str):
    """Import one track module lazily (sys.modules first, so tests can inject fakes)."""
    return importlib.import_module(_TRACKS[name])


def default_repo_root() -> Path:
    """The checkout this package lives in: osiris_cli/architecture/renderer.py -> repo root."""
    return Path(__file__).resolve().parents[2]


def is_secret_filename(path: Union[str, Path]) -> bool:
    """True when the file name matches a Gate-0 secret pattern (case-insensitive)."""
    name = Path(path).name.lower()
    return any(fnmatch.fnmatchcase(name, pat) for pat in SECRET_NAME_PATTERNS)


def _jsonable(obj: Any) -> Any:
    """Normalize to plain JSON types (tuples -> lists, Paths -> POSIX str, dataclasses -> dicts)."""
    if isinstance(obj, Mapping):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted((_jsonable(v) for v in obj), key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(obj, Path):
        return obj.as_posix()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _jsonable(dataclasses.asdict(obj))
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return _jsonable(to_dict())
    return str(obj)


def _receipt_dict(receipt: Any) -> Dict[str, Any]:
    if isinstance(receipt, Mapping):
        return dict(_jsonable(receipt))
    to_dict = getattr(receipt, "to_dict", None)
    if callable(to_dict):
        return dict(_jsonable(to_dict()))
    if dataclasses.is_dataclass(receipt) and not isinstance(receipt, type):
        return dict(_jsonable(dataclasses.asdict(receipt)))
    if hasattr(receipt, "__dict__"):
        return dict(_jsonable({k: v for k, v in vars(receipt).items() if not k.startswith("_")}))
    raise TypeError(f"unsupported receipt type: {type(receipt).__name__}")


def receipts_summary(receipts: Optional[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """test_path -> {receipt_sha256, collected, passed, failed, exit_code}, keys sorted."""
    out: Dict[str, Dict[str, Any]] = {}
    for test_path in sorted((receipts or {}).keys()):
        rec = _receipt_dict(receipts[test_path])
        digest = rec.get("receipt_sha256")
        if not is_hex64(digest):
            digest = sha256_canonical({k: v for k, v in rec.items() if k != "receipt_sha256"})
        out[str(test_path)] = {
            "receipt_sha256": digest,
            "collected": rec.get("collected"),
            "passed": rec.get("passed"),
            "failed": rec.get("failed"),
            "exit_code": rec.get("exit_code"),
        }
    return out


def _load_receipts(receipts: ReceiptsArg, repo_root: Path) -> Optional[Mapping[str, Any]]:
    if receipts is None:
        default = repo_root / DEFAULT_RECEIPTS
        if not default.is_file():
            return None
        return _track("evidence_resolver").load_receipts(default)
    if isinstance(receipts, (str, Path)):
        path = Path(receipts)
        if not path.is_file():
            raise FileNotFoundError(f"receipts file not found: {path}")
        if is_secret_filename(path):
            raise ValueError(f"refusing to read a secret-pattern file name: {path.name}")
        return _track("evidence_resolver").load_receipts(path)
    if isinstance(receipts, Mapping):
        return receipts
    raise TypeError("receipts must be None, a path, or a mapping of test_path -> receipt")


def all_node_specs(repo_root: Path) -> List[Dict[str, Any]]:
    """Layer + seam + topology NodeSpecs from the three tracks, unresolved."""
    er = _track("evidence_resolver")
    sc = _track("seam_contracts")
    st = _track("substrate_topology")
    specs: List[Dict[str, Any]] = []
    specs.extend(dict(s) for s in er.layer_nodes(repo_root))
    specs.extend(dict(s) for s in sc.seam_nodes())
    specs.extend(dict(s) for s in st.topology_nodes(repo_root))
    return specs


def _layer_rows() -> List[Dict[str, Any]]:
    return [{
        "key": layer.key,
        "name": layer.name,
        "built": [{"what": what, "where": where} for what, where in layer.built],
        "missing": list(layer.missing),
    } for layer in _core.LAYERS]


def _subsystem_rows() -> List[Dict[str, Any]]:
    return [{
        "name": name,
        "built": [{"what": what, "where": where} for what, where in built],
        "missing": list(missing),
    } for name, built, missing in _core.SUBSYSTEMS]


# ── manifest ─────────────────────────────────────────────────────────────────

def build_architecture_manifest(repo_root: Optional[Union[str, Path]] = None, receipts: ReceiptsArg = None,
                                commit_sha: Optional[str] = None, probe: bool = True,
                                git_runner: Any = None) -> Dict[str, Any]:
    """Build the `osiris.architecture_manifest.v1` dict, digest included."""
    root = Path(repo_root).resolve() if repo_root is not None else default_repo_root()
    er = _track("evidence_resolver")
    sc = _track("seam_contracts")
    st = _track("substrate_topology")

    receipt_map = _load_receipts(receipts, root)
    if commit_sha is None:
        commit_sha = er.git_commit_sha(root, runner=git_runner)

    specs = all_node_specs(root)
    resolved = er.resolve_all(specs, root, commit_sha=commit_sha, receipts=receipt_map, git_runner=git_runner)
    nodes = sorted((_jsonable(n) for n in resolved), key=lambda n: str(n.get("node_id", "")))

    payload: Dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "principle": _core.PRINCIPLE,
        "control_wording": getattr(er, "CONTROL_WORDING", FALLBACK_CONTROL_WORDING),
        "status_legend": _jsonable(getattr(er, "STATUS_LEGEND", {})),
        "commit_sha": commit_sha,
        "claims_registered": er.claims_register_count(),
        "layers": _layer_rows(),
        "subsystems": _subsystem_rows(),
        "trust_boundaries": _jsonable(er.trust_boundaries(root)),
        "nodes": nodes,
        "node_count": len(nodes),
        "status_counts": _jsonable(er.status_counts(resolved)),
        "seam_audit": _jsonable(sc.audit_seams(root)),
        "substrate": _jsonable(st.substrate_snapshot(root, probe=probe)),
        "receipts": receipts_summary(receipt_map),
    }
    payload = _jsonable(payload)
    manifest = dict(payload)
    manifest["manifest_sha256"] = sha256_canonical(payload)
    return manifest


def verify_manifest(manifest: Mapping[str, Any]) -> bool:
    """Recompute manifest_sha256 over everything else; False on mismatch or malformed input."""
    try:
        claimed = manifest.get("manifest_sha256")
        if not is_hex64(claimed) or manifest.get("schema") != MANIFEST_SCHEMA:
            return False
        payload = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
        return sha256_canonical(payload) == claimed
    except Exception:  # noqa: BLE001 - any failure to recompute is a failed verification
        return False


# ── shared text helpers ──────────────────────────────────────────────────────

def _clean(text: Any) -> str:
    """Drop characters XML 1.0 cannot carry; CR/LF/TAB become spaces (LF-only output)."""
    s = str(text)
    return "".join(" " if ch in "\t\r\n" else ch for ch in s
                   if ch in "\t\r\n" or (ord(ch) >= 0x20 and ch not in "\ufffe\uffff"))


def _x(text: Any) -> str:
    """XML/HTML escape for text and double-quoted attributes."""
    return (_clean(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


def _short(text: Any, limit: int) -> str:
    s = _clean(text)
    return s if len(s) <= limit else s[:max(1, limit - 1)] + "…"


def _lanes_for(manifest: Mapping[str, Any]) -> List[str]:
    seen = {str(n.get("layer", "")) for n in manifest.get("nodes", [])}
    extra = sorted(lay for lay in seen if lay and lay not in LANES)
    return list(LANES) + extra


def _nodes_by_lane(manifest: Mapping[str, Any]) -> Dict[str, List[Mapping[str, Any]]]:
    by: Dict[str, List[Mapping[str, Any]]] = {lane: [] for lane in _lanes_for(manifest)}
    for node in manifest.get("nodes", []):
        by.setdefault(str(node.get("layer", "")), []).append(node)
    for lane in by:
        by[lane].sort(key=lambda n: str(n.get("node_id", "")))
    return by


def _lane_title(manifest: Mapping[str, Any], lane: str) -> str:
    for layer in manifest.get("layers", []):
        if layer.get("key") == lane:
            return f"{lane} {layer.get('name', '')}"
    return lane


def _src_sym(node: Mapping[str, Any]) -> str:
    src, sym = str(node.get("source_path") or ""), str(node.get("symbol") or "")
    if src and sym:
        return f"{src}:{sym}"
    return src or sym or "-"


def _zone_lane(zone: Any) -> Optional[str]:
    head = str(zone or "").split(" ", 1)[0].upper()
    return head if head in LANES else None


# ── renderers ────────────────────────────────────────────────────────────────

def render_json(manifest: Mapping[str, Any]) -> str:
    return json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


_COL_W, _GAP, _MARGIN = 236, 24, 24
_HEAD_Y, _HEAD_H = 132, 40
_BOX_H, _BOX_GAP = 50, 8


def _svg(manifest: Mapping[str, Any], standalone: bool) -> str:
    lanes = _lanes_for(manifest)
    by_lane = _nodes_by_lane(manifest)
    tallest = max([len(v) for v in by_lane.values()] + [1])
    width = _MARGIN * 2 + len(lanes) * _COL_W + (len(lanes) - 1) * _GAP
    nodes_top = _HEAD_Y + _HEAD_H + 16
    subsystems = list(manifest.get("subsystems", []))
    sub_lines = sum(1 + len(s.get("built", [])) for s in subsystems)
    sub_top = nodes_top + tallest * (_BOX_H + _BOX_GAP) + 32
    height = sub_top + 24 + sub_lines * 16 + _MARGIN
    col_x = {lane: _MARGIN + i * (_COL_W + _GAP) for i, lane in enumerate(lanes)}
    sha = str(manifest.get("manifest_sha256", ""))

    out: List[str] = []
    if standalone:
        out.append('<?xml version="1.0" encoding="UTF-8"?>')
        out.append(f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
                   f'viewBox="0 0 {width} {height}" role="img" font-family="DejaVu Sans, Arial, sans-serif">')
    else:
        out.append(f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" '
                   f'font-family="DejaVu Sans, Arial, sans-serif">')
    out.append("<title>OSIRIS verification-aware architecture map</title>")
    out.append(f"<desc>schema {_x(manifest.get('schema', ''))}; manifest_sha256 {_x(sha)}; "
               f"commit {_x(manifest.get('commit_sha', ''))}</desc>")
    out.append(f'<metadata id="osiris-manifest-digest" data-manifest-sha256="{_x(sha)}">{_x(sha)}</metadata>')
    out.append(f'<rect x="0" y="0" width="{width}" height="{height}" fill="{WHITE}"/>')

    counts = manifest.get("status_counts", {}) or {}
    count_line = "  ".join(f"[{k}] {counts.get(k, 0)}" for k in ("V", "I", "P", "B", "U"))
    out.append(f'<text x="{_MARGIN}" y="30" font-size="18" font-weight="bold" fill="{SLATE}">'
               f'OSIRIS architecture · {_x(manifest.get("principle", ""))}</text>')
    out.append(f'<text x="{_MARGIN}" y="52" font-size="12" fill="{SLATE}">'
               f'{_x(manifest.get("control_wording", ""))}</text>')
    out.append(f'<text x="{_MARGIN}" y="72" font-size="12" fill="{SLATE}">commit {_x(manifest.get("commit_sha", ""))}'
               f' · manifest_sha256 {_x(sha)}</text>')
    out.append(f'<text x="{_MARGIN}" y="92" font-size="12" fill="{SLATE}">{_x(count_line)}'
               f' · claims registered {_x(manifest.get("claims_registered", ""))}</text>')

    # status legend: emerald fill is reserved for [V]; [B]/[U] boxes are dashed
    out.append('<g id="status-legend" font-size="11">')
    for i, code in enumerate(("V", "I", "P", "B", "U")):
        lx = _MARGIN + i * 92
        fill = EMERALD if code == "V" else WHITE
        dash = ' stroke-dasharray="4 3"' if code in ("B", "U") else ""
        out.append(f'<rect x="{lx}" y="102" width="14" height="14" rx="2" fill="{fill}" '
                   f'stroke="{EMERALD if code == "V" else SLATE}"{dash}/>')
        out.append(f'<text x="{lx + 20}" y="113" fill="{SLATE}">[{code}] {_x(_STATUS_WORDS[code])}</text>')
    out.append("</g>")

    # pipeline flow: L0 -> L1 -> ... -> L8, cubic Beziers between adjacent layer headers
    cy = _HEAD_Y + _HEAD_H // 2
    out.append(f'<g id="pipeline-flow" fill="none" stroke="{BLUE}" stroke-width="2">')
    for a, b in zip(LAYER_LANES, LAYER_LANES[1:]):
        x1, x2 = col_x[a] + _COL_W, col_x[b]
        mid = (x1 + x2) // 2
        out.append(f'<path class="flow" data-from="{a}" data-to="{b}" '
                   f'd="M {x1} {cy} C {mid} {cy - 14} {mid} {cy + 14} {x2} {cy}"/>')
    out.append("</g>")

    # trust boundaries: teal, dashed, arched above the headers
    out.append(f'<g id="trust-boundaries" fill="none" stroke="{TEAL}" stroke-width="3" stroke-dasharray="8 4">')
    for i, tb in enumerate(manifest.get("trust_boundaries", []) or []):
        a, b = _zone_lane(tb.get("from_zone")), _zone_lane(tb.get("to_zone"))
        if a is None or b is None or a not in col_x or b not in col_x:
            continue
        x1, x2 = col_x[a] + _COL_W // 2, col_x[b] + _COL_W // 2
        top = _HEAD_Y - 18 - 8 * (i % 3)
        out.append(f'<path class="trust-boundary" id="{_x(tb.get("id", f"tb{i}"))}" '
                   f'd="M {x1} {_HEAD_Y} C {x1} {top - 10} {x2} {top - 10} {x2} {_HEAD_Y}">'
                   f'<title>{_x(tb.get("id", ""))}: {_x(tb.get("from_zone", ""))} → '
                   f'{_x(tb.get("to_zone", ""))}</title></path>')
        out.append(f'<text x="{(x1 + x2) // 2}" y="{top - 4}" font-size="11" text-anchor="middle" '
                   f'fill="{TEAL}" stroke="none">{_x(tb.get("id", ""))}: {_x(tb.get("from_zone", ""))} → '
                   f'{_x(tb.get("to_zone", ""))}</text>')
    out.append("</g>")

    for lane in lanes:
        x = col_x[lane]
        out.append(f'<g class="lane" data-lane="{_x(lane)}">')
        out.append(f'<rect x="{x}" y="{_HEAD_Y}" width="{_COL_W}" height="{_HEAD_H}" rx="6" '
                   f'fill="{SLATE}" stroke="{SLATE}"/>')
        out.append(f'<text x="{x + _COL_W // 2}" y="{_HEAD_Y + 25}" font-size="13" font-weight="bold" '
                   f'text-anchor="middle" fill="{WHITE}">{_x(_short(_lane_title(manifest, lane), 30))}</text>')
        for j, node in enumerate(by_lane.get(lane, [])):
            y = nodes_top + j * (_BOX_H + _BOX_GAP)
            status = str(node.get("status", "U"))
            verified = status == "V"
            fill = EMERALD if verified else WHITE
            ink = WHITE if verified else SLATE
            dash = ' stroke-dasharray="4 3"' if status in ("B", "U") else ""
            out.append(f'<g class="node" data-node-id="{_x(node.get("node_id", ""))}" data-status="{_x(status)}">')
            out.append(f'<title>{_x(node.get("node_id", ""))} [{_x(status)}] {_x(_src_sym(node))} · '
                       f'{_x(node.get("title", ""))}</title>')
            out.append(f'<rect x="{x}" y="{y}" width="{_COL_W}" height="{_BOX_H}" rx="5" fill="{fill}" '
                       f'stroke="{EMERALD if verified else SLATE}" stroke-width="1.5"{dash}/>')
            out.append(f'<text x="{x + 8}" y="{y + 19}" font-size="11" font-weight="bold" fill="{ink}">'
                       f'[{_x(status)}] {_x(_short(node.get("node_id", ""), 30))}</text>')
            out.append(f'<text x="{x + 8}" y="{y + 37}" font-size="10" fill="{ink}">'
                       f'{_x(_short(_src_sym(node), 38))}</text>')
            out.append("</g>")
        out.append("</g>")

    y = sub_top
    out.append(f'<g id="subsystems" font-size="11" fill="{SLATE}">')
    out.append(f'<text x="{_MARGIN}" y="{y}" font-size="13" font-weight="bold">Subsystems</text>')
    y += 20
    for sub in subsystems:
        out.append(f'<text x="{_MARGIN}" y="{y}" font-weight="bold">{_x(sub.get("name", ""))}</text>')
        y += 16
        for item in sub.get("built", []):
            out.append(f'<text x="{_MARGIN + 16}" y="{y}">{_x(item.get("what", ""))} -- '
                       f'{_x(item.get("where", ""))}</text>')
            y += 16
    out.append("</g>")
    out.append("</svg>")
    return "\n".join(out) + "\n"


def render_svg(manifest: Mapping[str, Any]) -> str:
    """Standalone, deterministic SVG of the lanes, node statuses and trust boundaries."""
    return _svg(manifest, standalone=True)


_CSS = f"""
body {{ background: {WHITE}; color: {SLATE}; font-family: DejaVu Sans, Arial, sans-serif; margin: 24px; }}
h1 {{ font-size: 20px; margin: 0 0 8px 0; }}
code, .mono {{ font-family: DejaVu Sans Mono, monospace; font-size: 12px; }}
details {{ border: 1px solid {SLATE}; border-radius: 6px; margin: 8px 0; padding: 4px 10px; }}
summary {{ cursor: pointer; font-weight: bold; padding: 4px 0; }}
table {{ border-collapse: collapse; width: 100%; font-size: 12px; margin: 6px 0; }}
th, td {{ border: 1px solid #CBD5E1; padding: 3px 6px; text-align: left; vertical-align: top; }}
th {{ background: {SLATE}; color: {WHITE}; }}
.st {{ font-weight: bold; font-family: DejaVu Sans Mono, monospace; }}
.st-V {{ background: {EMERALD}; color: {WHITE}; }}
.diagram {{ overflow-x: auto; border: 1px solid {SLATE}; border-radius: 6px; margin: 12px 0; }}
.flow-key {{ color: {BLUE}; }} .trust-key {{ color: {TEAL}; }}
""".strip()


def _html_table(headers: Sequence[str], rows: Iterable[Sequence[str]], raw_cols: Sequence[int] = ()) -> str:
    out = ["<table>", "<tr>" + "".join(f"<th>{_x(h)}</th>" for h in headers) + "</tr>"]
    for row in rows:
        cells = [cell if i in raw_cols else _x(cell) for i, cell in enumerate(row)]
        out.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    out.append("</table>")
    return "\n".join(out)


def render_html(manifest: Mapping[str, Any]) -> str:
    """Self-contained HTML: collapsible lanes, inline SVG connectors, embedded manifest JSON."""
    sha = str(manifest.get("manifest_sha256", ""))
    counts = manifest.get("status_counts", {}) or {}
    legend = manifest.get("status_legend", {}) or {}
    parts: List[str] = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        f'<meta name="osiris-manifest-sha256" content="{_x(sha)}">',
        "<title>OSIRIS verification-aware architecture</title>",
        f"<style>\n{_CSS}\n</style>",
        "</head>",
        "<body>",
        "<h1>OSIRIS verification-aware architecture</h1>",
        f"<p>{_x(manifest.get('principle', ''))}</p>",
        f"<p><strong>{_x(manifest.get('control_wording', ''))}</strong></p>",
        f'<p class="mono">schema {_x(manifest.get("schema", ""))} · commit {_x(manifest.get("commit_sha", ""))}'
        f" · manifest_sha256 {_x(sha)} · claims registered {_x(manifest.get('claims_registered', ''))}</p>",
    ]
    parts.append(_html_table(["status", "meaning", "nodes"],
                             [(f"[{k}]", str(legend.get(k, "")) if isinstance(legend, Mapping) else "",
                               str(counts.get(k, 0))) for k in ("V", "I", "P", "B", "U")]))
    parts.append(f'<p><span class="flow-key">━ pipeline flow ({BLUE})</span> · '
                 f'<span class="trust-key">┅ evidence / trust boundary ({TEAL})</span></p>')
    parts.append('<div class="diagram">')
    parts.append(_svg(manifest, standalone=False).rstrip("\n"))
    parts.append("</div>")

    tbs = manifest.get("trust_boundaries", []) or []
    parts.append("<details open>")
    parts.append(f"<summary>Trust boundaries ({len(tbs)})</summary>")
    parts.append(_html_table(["id", "from", "to", "detail"], [
        (str(tb.get("id", "")), str(tb.get("from_zone", "")), str(tb.get("to_zone", "")),
         json.dumps({k: v for k, v in tb.items() if k not in ("id", "from_zone", "to_zone")},
                    sort_keys=True, ensure_ascii=False))
        for tb in tbs]))
    parts.append("</details>")

    by_lane = _nodes_by_lane(manifest)
    layer_meta = {ly.get("key"): ly for ly in manifest.get("layers", [])}
    for lane in _lanes_for(manifest):
        nodes = by_lane.get(lane, [])
        lane_counts = {k: sum(1 for n in nodes if n.get("status") == k) for k in ("V", "I", "P", "B", "U")}
        tally = " ".join(f"[{k}]{v}" for k, v in lane_counts.items() if v)
        parts.append(f'<details data-lane="{_x(lane)}">')
        parts.append(f"<summary>{_x(_lane_title(manifest, lane))} · {len(nodes)} node(s) {_x(tally)}</summary>")
        rows = []
        for n in nodes:
            status = str(n.get("status", "U"))
            reasons = n.get("status_reasons") or []
            if not isinstance(reasons, list):
                reasons = [reasons]
            rows.append((f'<span class="st st-{_x(status)}">[{_x(status)}]</span>',
                         str(n.get("node_id", "")), _src_sym(n), str(n.get("test_path") or "-"),
                         "; ".join(str(r) for r in reasons), str(n.get("evidence_sha256") or "-")))
        parts.append(_html_table(["status", "node", "source:symbol", "test", "reasons", "evidence_sha256"],
                                 rows, raw_cols=(0,)))
        meta = layer_meta.get(lane)
        if meta:
            built = [(b.get("what", ""), b.get("where", "")) for b in meta.get("built", [])]
            built += [("not built: " + str(m), "") for m in meta.get("missing", [])]
            parts.append(_html_table(["as built", "where"], built))
        parts.append("</details>")

    parts.append("<details>")
    parts.append("<summary>Subsystems</summary>")
    for sub in manifest.get("subsystems", []):
        parts.append(f"<h3>{_x(sub.get('name', ''))}</h3>")
        parts.append(_html_table(["as built", "where"],
                                 [(b.get("what", ""), b.get("where", "")) for b in sub.get("built", [])]))
    parts.append("</details>")

    audit = manifest.get("seam_audit", []) or []
    parts.append("<details>")
    parts.append(f"<summary>Seam audit ({len(audit)} finding(s))</summary>")
    parts.append("<ul>" + "".join(f"<li>{_x(a)}</li>" for a in audit) + "</ul>" if audit
                 else "<p>no seam findings</p>")
    parts.append("</details>")

    receipts = manifest.get("receipts", {}) or {}
    parts.append("<details>")
    parts.append(f"<summary>Test receipts ({len(receipts)})</summary>")
    parts.append(_html_table(["test", "collected", "passed", "failed", "exit", "receipt_sha256"], [
        (tp, str(r.get("collected")), str(r.get("passed")), str(r.get("failed")), str(r.get("exit_code")),
         str(r.get("receipt_sha256"))) for tp, r in sorted(receipts.items())]))
    parts.append("</details>")

    parts.append("<details>")
    parts.append("<summary>Substrate snapshot</summary>")
    parts.append('<pre class="mono">' + _x_pre(json.dumps(manifest.get("substrate", {}), indent=2,
                                                          sort_keys=True, ensure_ascii=False)) + "</pre>")
    parts.append("</details>")

    embedded = json.dumps(manifest, sort_keys=True, ensure_ascii=False).replace("<", "\\u003c")
    parts.append(f'<script type="application/json" id="osiris-manifest">{embedded}</script>')
    parts.append("</body>")
    parts.append("</html>")
    return "\n".join(parts) + "\n"


def _x_pre(text: str) -> str:
    """Escape for <pre>, keeping line breaks."""
    return "\n".join(_x(line) for line in text.split("\n"))


_RENDERERS = {"json": render_json, "svg": render_svg, "html": render_html}


# ── export ───────────────────────────────────────────────────────────────────

def export_architecture(fmt: str, out: Optional[Union[str, Path]] = None,
                        repo_root: Optional[Union[str, Path]] = None, receipts: ReceiptsArg = None,
                        probe: bool = True, manifest: Optional[Mapping[str, Any]] = None) -> Path:
    """Write the manifest as json | svg | html (UTF-8, LF only) and return the path."""
    fmt = str(fmt).lower()
    if fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}; choose one of {', '.join(FORMATS)}")
    root = Path(repo_root).resolve() if repo_root is not None else default_repo_root()
    path = Path(out) if out is not None else root / f"{DEFAULT_OUT_STEM}.{fmt}"
    if is_secret_filename(path):
        raise ValueError(f"refusing to write to a secret-pattern file name: {path.name}")
    if manifest is None:
        manifest = build_architecture_manifest(repo_root=root, receipts=receipts, probe=probe)
    text = _RENDERERS[fmt](manifest).replace("\r\n", "\n").replace("\r", "\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


# ── CLI ──────────────────────────────────────────────────────────────────────

class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    """argparse that raises instead of exiting, so the REPL never sys.exit()s."""

    def __init__(self, *args: Any, out_stream: Optional[TextIO] = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._out_stream = out_stream

    def error(self, message: str):
        raise _UsageError(f"{self.prog}: error: {message}")

    def exit(self, status: int = 0, message: Optional[str] = None):
        if message:
            self._print_message(message, self._out_stream)
        raise SystemExit(status)

    def _print_message(self, message: str, file: Optional[TextIO] = None) -> None:
        if message:
            (self._out_stream or file or sys.stdout).write(message)


def _make_parser(out_stream: Optional[TextIO], allow_run_tests: bool) -> _Parser:
    p = _Parser(prog="osiris architecture", allow_abbrev=False, out_stream=out_stream,
                description="Verification-aware architecture map: status table, or a JSON/SVG/HTML manifest.")
    p.add_argument("--export", action="append", default=[], metavar="{json,svg,html}",
                   help="format(s) to write; repeat or comma-separate")
    p.add_argument("--out", default=None, help="output path (only with a single --export format)")
    p.add_argument("--receipts", default=None, help=f"test receipts JSON (default {DEFAULT_RECEIPTS} if present)")
    p.add_argument("--no-probe", action="store_true", help="do not probe the live substrate")
    p.add_argument("--repo-root", default=None, help="checkout to map (default: this package's repo)")
    if allow_run_tests:
        p.add_argument("--run-tests", action="store_true",
                       help="run each node's test file with this interpreter and record receipts first")
    return p


def _formats(values: Sequence[str]) -> List[str]:
    fmts: List[str] = []
    for value in values:
        for f in str(value).split(","):
            f = f.strip().lower()
            if not f:
                continue
            if f not in FORMATS:
                raise _UsageError(f"osiris architecture: error: unknown format {f!r} (choose json, svg, html)")
            if f not in fmts:
                fmts.append(f)
    return fmts


def _status_table(manifest: Mapping[str, Any]) -> List[str]:
    lines = [f"{'node':<44} {'st':<4} source:symbol"]
    for node in manifest.get("nodes", []):
        lines.append(f"{_short(node.get('node_id', ''), 44):<44} [{_clean(node.get('status', 'U'))}]  "
                     f"{_short(_src_sym(node), 48)}")
    counts = manifest.get("status_counts", {}) or {}
    lines.append("")
    lines.append("status: " + "  ".join(f"[{k}] {counts.get(k, 0)}" for k in ("V", "I", "P", "B", "U")))
    return lines


def architecture_cli(argv: Sequence[str], out_stream: Optional[TextIO] = None, allow_run_tests: bool = True) -> int:
    """`osiris architecture [--export json,svg,html] [--out PATH] [--receipts PATH] [--no-probe] [--run-tests]`.

    Returns 0 on success, 2 on a usage error, 1 when the manifest cannot be built.
    `allow_run_tests=False` (the REPL) does not register --run-tests at all.
    """
    out = out_stream if out_stream is not None else sys.stdout

    def say(line: str = "") -> None:
        out.write(line + "\n")

    parser = _make_parser(out, allow_run_tests)
    try:
        args = parser.parse_args(list(argv))
        fmts = _formats(args.export)
        if args.out is not None and len(fmts) != 1:
            raise _UsageError("osiris architecture: error: --out needs exactly one --export format")
    except _UsageError as e:
        say(str(e))
        say(parser.format_usage().rstrip("\n"))
        return 2
    except SystemExit as e:  # --help
        return int(e.code or 0) if isinstance(e.code, int) else 0

    root = Path(args.repo_root).resolve() if args.repo_root else default_repo_root()
    probe = not args.no_probe
    receipts: ReceiptsArg = args.receipts
    if receipts is not None and is_secret_filename(receipts):
        say(f"osiris architecture: error: refusing secret-pattern receipts file name: {Path(receipts).name}")
        return 2

    try:
        if allow_run_tests and getattr(args, "run_tests", False):
            er = _track("evidence_resolver")
            commit = er.git_commit_sha(root)
            test_paths = sorted({str(s.get("test_path") or "") for s in all_node_specs(root)} - {""})
            present = [t for t in test_paths if (root / t).is_file()]
            for t in sorted(set(test_paths) - set(present)):
                say(f"  test file missing, not run: {t}")
            say(f"running {len(present)} test file(s) with {Path(sys.executable).name} ...")
            run = er.run_test_receipts(present, root, python=sys.executable, commit_sha=commit)
            receipts_path = Path(args.receipts) if args.receipts else root / DEFAULT_RECEIPTS
            receipts_path.parent.mkdir(parents=True, exist_ok=True)
            er.write_receipts(run, receipts_path)
            say(f"wrote {receipts_path}")
            receipts = run
            manifest = build_architecture_manifest(repo_root=root, receipts=receipts, commit_sha=commit, probe=probe)
        else:
            manifest = build_architecture_manifest(repo_root=root, receipts=receipts, probe=probe)
    except FileNotFoundError as e:
        say(f"osiris architecture: error: {e}")
        return 2
    except (RuntimeError, ImportError, OSError, ValueError, TypeError) as e:
        say(f"osiris architecture: cannot build manifest: {type(e).__name__}: {e}")
        return 1

    if not fmts:
        for line in _status_table(manifest):
            say(line)
        say(f"manifest_sha256 {manifest['manifest_sha256']}")
        return 0

    for f in fmts:
        try:
            path = export_architecture(f, out=args.out, repo_root=root, manifest=manifest)
        except ValueError as e:
            say(f"osiris architecture: error: {e}")
            return 2
        say(f"wrote {path}")
    say(f"manifest_sha256 {manifest['manifest_sha256']}")
    return 0


__all__ = [
    "MANIFEST_SCHEMA", "DEFAULT_RECEIPTS", "WHITE", "SLATE", "EMERALD", "BLUE", "TEAL", "FORMATS", "LANES",
    "build_architecture_manifest", "verify_manifest", "render_json", "render_svg", "render_html",
    "export_architecture", "architecture_cli", "receipts_summary", "all_node_specs", "is_secret_filename",
    "default_repo_root",
]
