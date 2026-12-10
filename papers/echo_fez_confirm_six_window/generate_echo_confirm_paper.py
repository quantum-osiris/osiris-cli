#!/usr/bin/env python3
"""Build the OSIRIS-ECHO-FEZ-CONFIRM paper from echo_confirm_numbers.json.

One content source feeds four outputs, so they cannot drift apart:
  - echo_fez_confirm_six_window.pdf  (papers/_pdf_preprint_renderer.py, deterministic PDF 1.4)
  - echo_fez_confirm_six_window.tex  (LaTeX source of the same text; figures included as PDF)
  - fig1_*/fig2_* as .pdf and .svg
  - zenodo_metadata.json             (deposition metadata read by publish_echo_confirm_to_zenodo.py)
and SHA256SUMS.txt locks the paper files and the source data, with repo-relative paths.

Every number comes from echo_confirm_numbers.json, which compute_echo_confirm_numbers.py recomputes from
the committed raw counts. Run that first:

    python papers/echo_fez_confirm_six_window/compute_echo_confirm_numbers.py
    python papers/echo_fez_confirm_six_window/generate_echo_confirm_paper.py [--doi 10.5281/zenodo.N]
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from papers._pdf_preprint_renderer import PreprintDocument, VectorCanvas, pdf_sanitize  # noqa: E402

CONF = ROOT / "experiments" / "echo_fez_confirmatory"
PARENT = ROOT / "experiments" / "echo_fez_staged"
NUMBERS = HERE / "echo_confirm_numbers.json"
STEM = "echo_fez_confirm_six_window"
FIG1 = "fig1_echo_confirm_rank_correlations"
FIG2 = "fig2_echo_confirm_per_placement"
DATE_LONG = "December 8, 2026"
DATE_ISO = "2026-12-08"
AUTHOR = "Devin Phillip Davis"
AFFILIATION = "Agile Defense Systems LLC"
TITLE = ("A 16-CZ echo probe ranked qubit placements modestly better than fresh calibration data: "
         "a preregistered six-window test on one IBM Heron r2 processor")

SOURCE_ARTIFACTS: List[Path] = (
    [CONF / "PRE_REGISTRATION.md", CONF / "run_echo_confirmatory.py", CONF / "confirmatory_results.json"]
    + [CONF / "windows" / f"W{w}" / name for w in range(1, 7)
       for name in ("calibration_snapshot.json", "raw_counts.json.gz", "window_record.json")]
    + [PARENT / "PRE_REGISTRATION.md", PARENT / "stage_and_harvest_echo_fez.py",
       PARENT / "echo_fez_staged_circuits.qpy", PARENT / "echo_fez_staging_manifest.json",
       PARENT / "physical_echo_fez_results.json"]
)

# Okabe-Ito colours; every series also has its own marker shape.
ECHO, FRESH, FROZEN, TOPO = "#0072B2", "#D55E00", "#CC79A7", "#009E73"
AXIS, GRID, MUTED = "#334155", "#e2e8f0", "#64748b"

REFS: Dict[str, str] = {
    "murali2019": "P. Murali, J. M. Baker, A. Javadi-Abhari, F. T. Chong and M. Martonosi, 'Noise-adaptive compiler "
                  "mappings for Noisy Intermediate-Scale Quantum computers,' in Proc. ASPLOS '19, pp. 1015-1029 (2019), "
                  "doi:10.1145/3297858.3304075.",
    "tannu2019": "S. S. Tannu and M. K. Qureshi, 'Not all qubits are created equal: a case for variability-aware "
                 "policies for NISQ-era quantum computers,' in Proc. ASPLOS '19, pp. 987-999 (2019), "
                 "doi:10.1145/3297858.3304007.",
    "nation2023": "P. D. Nation and M. Treinish, 'Suppressing quantum circuit errors due to system variability,' "
                  "PRX Quantum 4, 010327 (2023), doi:10.1103/PRXQuantum.4.010327.",
    "klimov2018": "P. V. Klimov et al., 'Fluctuations of energy-relaxation times in superconducting qubits,' "
                  "Phys. Rev. Lett. 121, 090502 (2018), doi:10.1103/PhysRevLett.121.090502.",
    "burnett2019": "J. J. Burnett, A. Bengtsson, M. Scigliuzzo, D. Niepce, M. Kudra, P. Delsing and J. Bylander, "
                   "'Decoherence benchmarking of superconducting qubits,' npj Quantum Inf. 5, 54 (2019), "
                   "doi:10.1038/s41534-019-0168-5.",
    "tmap02": "D. P. Davis, 'Same gate count, half the fidelity: a preregistered decomposition of layout, routing and "
              "optimisation-level effects on a 40-qubit circuit on ibm_marrakesh,' Zenodo (2026), "
              "doi:10.5281/zenodo.24406426.",
    "tmap04": "D. P. Davis, 'A per-job readout probe rescues qubit selection on one IBM Heron r2 processor and hurts "
              "it on another: a preregistered three-device test,' Zenodo (2026), doi:10.5281/zenodo.24407001.",
    "nosek2018": "B. A. Nosek, C. R. Ebersole, A. C. DeHaven and D. T. Mellor, 'The preregistration revolution,' "
                 "Proc. Natl. Acad. Sci. USA 115, 2600-2606 (2018), doi:10.1073/pnas.1708274114.",
    "spearman1904": "C. Spearman, 'The proof and measurement of association between two things,' Am. J. Psychol. 15, "
                    "72-101 (1904), doi:10.2307/1412159.",
    "efron1979": "B. Efron, 'Bootstrap methods: another look at the jackknife,' Ann. Statist. 7, 1-26 (1979), "
                 "doi:10.1214/aos/1176344552.",
    "chamberland2020": "C. Chamberland, G. Zhu, T. J. Yoder, J. B. Hertzberg and A. W. Cross, 'Topological and "
                       "subsystem codes on low-degree graphs with flag qubits,' Phys. Rev. X 10, 011022 (2020), "
                       "doi:10.1103/PhysRevX.10.011022.",
    "proctor2022": "T. Proctor, K. Rudinger, K. Young, E. Nielsen and R. Blume-Kohout, 'Measuring the capabilities "
                   "of quantum computers,' Nat. Phys. 18, 75-79 (2022), doi:10.1038/s41567-021-01409-7.",
    "qiskit2024": "A. Javadi-Abhari et al., 'Quantum computing with Qiskit,' arXiv:2405.08810 (2024).",
    "efron1993": "B. Efron and R. J. Tibshirani, An Introduction to the Bootstrap (Chapman & Hall, New York, 1993).",
}

# Inline symbols: (PDF text, LaTeX, HTML).
SYM: Dict[str, Tuple[str, str, str]] = {
    "rho_echo": ("rho_echo", r"$\rho_{\mathrm{echo}}$", "&rho;<sub>echo</sub>"),
    "rho_C1": ("rho_C1", r"$\rho_{C1}$", "&rho;<sub>C1</sub>"),
    "rho_C2": ("rho_C2", r"$\rho_{C2}$", "&rho;<sub>C2</sub>"),
    "rho_C3": ("rho_C3", r"$\rho_{C3}$", "&rho;<sub>C3</sub>"),
    "rho_Xw": ("rho_X,w", r"$\rho_{X,w}$", "&rho;<sub>X,w</sub>"),
    "Delta_w": ("Delta_w", r"$\Delta_w$", "&Delta;<sub>w</sub>"),
    "Dbar": ("mean Delta", r"$\bar{\Delta}$", "mean &Delta;"),
    "d_z": ("d_z", r"$d_z$", "d<sub>z</sub>"),
    "ket0": ("|00000>", r"$|00000\rangle$", "|00000&rang;"),
}
TOKEN = re.compile(r"«([^»]+)»")
_TEX_CHARS = {
    "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_", "{": r"\{",
    "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}", "<": r"$<$", ">": r"$>$", "|": r"$|$",
    "−": "$-$", "×": r"$\times$", "≥": r"$\geq$", "≤": r"$\leq$", "±": r"$\pm$", "—": "---", "–": "--",
    "ρ": r"$\rho$", "Δ": r"$\Delta$", "≈": r"$\approx$", "→": r"$\rightarrow$", "’": "'", "‘": "`",
    "“": "``", "”": "''", "·": r"$\cdot$", "…": r"\ldots{}",
}


class Cites:
    def __init__(self, order: Sequence[str]) -> None:
        unknown = [k for k in order if k not in REFS]
        unused = [k for k in REFS if k not in order]
        if unknown or unused:
            raise SystemExit(f"citation mismatch: unknown {unknown}, never cited {unused}")
        self.order = list(order)

    def num(self, key: str) -> int:
        return self.order.index(key) + 1


def _tex_plain(s: str) -> str:
    return "".join(_TEX_CHARS.get(ch, ch) for ch in s)


def pdf_text(s: str, cites: Cites) -> str:
    def rep(m: re.Match) -> str:
        t = m.group(1)
        if t.startswith("cite:"):
            return "[" + ", ".join(str(cites.num(k)) for k in t[5:].split(",")) + "]"
        if t.startswith("tt:"):
            return t[3:]
        return SYM[t][0]
    return pdf_sanitize(TOKEN.sub(rep, s))


def tex_text(s: str) -> str:
    out: List[str] = []
    pos = 0
    for m in TOKEN.finditer(s):
        out.append(_tex_plain(s[pos:m.start()]))
        t = m.group(1)
        if t.startswith("cite:"):
            out.append(r"\cite{" + t[5:] + "}")
        elif t.startswith("tt:"):
            out.append(r"\texttt{" + _tex_plain(t[3:]) + "}")
        else:
            out.append(SYM[t][1])
        pos = m.end()
    out.append(_tex_plain(s[pos:]))
    res = "".join(out)
    if not res.isascii():
        raise SystemExit(f"non-ASCII left in LaTeX output: {res!r}")
    return res


def html_text(s: str) -> str:
    out: List[str] = []
    pos = 0
    for m in TOKEN.finditer(s):
        out.append(html.escape(s[pos:m.start()], quote=False))
        t = m.group(1)
        if t.startswith("tt:"):
            out.append("<code>" + html.escape(t[3:], quote=False) + "</code>")
        elif t.startswith("cite:"):
            raise SystemExit("citations are not allowed in the Zenodo description")
        else:
            out.append(SYM[t][2])
        pos = m.end()
    out.append(html.escape(s[pos:], quote=False))
    return "".join(out)


def collect_cites(obj: Any, acc: List[str]) -> None:
    if isinstance(obj, str):
        for m in TOKEN.finditer(obj):
            if m.group(1).startswith("cite:"):
                for k in m.group(1)[5:].split(","):
                    if k not in acc:
                        acc.append(k)
    elif isinstance(obj, dict):
        for v in obj.values():
            collect_cites(v, acc)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            collect_cites(v, acc)


def f3(x: float) -> str:
    return f"{x:.3f}"


def s3(x: float) -> str:
    return ("+" if x >= 0 else "−") + f"{abs(x):.3f}"


def ci(pair: Sequence[float]) -> str:
    return f"[{s3(pair[0])}, {s3(pair[1])}]"


def pf(p: float) -> str:
    return f"{p:.2g}"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- figures

def _marker(c: VectorCanvas, shape: str, x: float, y: float, col: str) -> None:
    if shape == "circle":
        c.circle(x, y, 3.0, fill=col, stroke=col, lw=0.8)
    elif shape == "square":
        c.rect(x - 2.8, y - 2.8, 5.6, 5.6, fill=col, stroke=col, lw=0.8)
    elif shape == "diamond":
        c.polyline([(x, y - 3.9), (x + 3.9, y), (x, y + 3.9), (x - 3.9, y), (x, y - 3.9)], color=col, lw=1.3)
    elif shape == "triangle":
        c.polyline([(x, y - 3.9), (x + 3.7, y + 2.9), (x - 3.7, y + 2.9), (x, y - 3.9)], color=col, lw=1.3)
    else:
        raise ValueError(shape)


def build_fig1(rows: Sequence[Dict[str, Any]], prim: Dict[str, Any], sec: Dict[str, Any]) -> VectorCanvas:
    w, h = 576.0, 262.0
    c = VectorCanvas(w, h)
    c.text(w / 2, 15, "OSIRIS-ECHO-FEZ-CONFIRM on ibm_fez: six preregistered calibration windows",
           size=9.2, bold=True, anchor="middle")

    ax, ay, aw, ah = 52.0, 44.0, 222.0, 150.0
    c.text(ax - 30, ay - 8, "(a) Spearman rho(score, held-out fidelity), 10 placements", size=7.6, bold=True)
    c.rect(ax, ay, aw, ah, fill="#ffffff", stroke=AXIS, lw=0.8)

    def ya(v: float) -> float:
        return ay + (1.0 - v) * ah

    for v in (0.0, 0.25, 0.5, 0.75, 1.0):
        if 0.0 < v < 1.0:
            c.line(ax, ya(v), ax + aw, ya(v), color=GRID, lw=0.6)
        c.text(ax - 5, ya(v) + 2.5, f"{v:.2f}", size=6.6, anchor="end", mono=True, color=AXIS)
    xs = [ax + (i + 0.5) * aw / 6 for i in range(6)]
    for i, x in enumerate(xs):
        c.text(x, ay + ah + 11, f"W{i + 1}", size=7.0, anchor="middle", color=AXIS)
    series = [("spearman_echo", ECHO, "circle", "Echo probe"),
              ("spearman_fresh_calibration", FRESH, "square", "C1 fresh calibration"),
              ("spearman_frozen_calibration", FROZEN, "diamond", "C2 frozen calibration"),
              ("spearman_topology", TOPO, "triangle", "C3 topology")]
    for key, col, shape, _ in series:
        pts = [(x, ya(r[key])) for x, r in zip(xs, rows)]
        c.polyline(pts, color=col, lw=0.7)
        for x, y in pts:
            _marker(c, shape, x, y, col)
    for j, (_, col, shape, label) in enumerate(series):
        lx = ax + (j % 2) * 116
        ly = ay + ah + 27 + (j // 2) * 12
        _marker(c, shape, lx + 4, ly - 2.5, col)
        c.text(lx + 12, ly, label, size=6.8, color=AXIS)

    bx, by, bw, bh = 340.0, 44.0, 222.0, 150.0
    lo_v, hi_v = -0.25, 0.35

    def yb(v: float) -> float:
        return by + (hi_v - v) / (hi_v - lo_v) * bh

    c.text(bx - 30, by - 8, "(b) Delta_w = rho_echo - best comparator, per window and mean", size=7.6, bold=True)
    c.rect(bx, by, bw, bh, fill="#ffffff", stroke=AXIS, lw=0.8)
    for v in (-0.2, -0.1, 0.0, 0.1, 0.2, 0.3):
        c.line(bx, yb(v), bx + bw, yb(v), color=("#94a3b8" if v == 0.0 else GRID), lw=(1.0 if v == 0.0 else 0.6))
        c.text(bx - 5, yb(v) + 2.5, "0.0" if v == 0.0 else f"{v:+.1f}", size=6.6, anchor="end", mono=True, color=AXIS)
    wx = [bx + 14 + i * 25 for i in range(6)]
    c.line(bx + 163, by, bx + 163, by + bh, color="#cbd5e1", lw=0.6, dashed=True)
    for i, x in enumerate(wx):
        c.text(x, by + bh + 11, f"W{i + 1}", size=7.0, anchor="middle", color=AXIS)
        _marker(c, "circle", x - 4, yb(rows[i]["delta_primary"]), ECHO)
        _marker(c, "diamond", x + 4, yb(rows[i]["delta_secondary"]), FROZEN)
    mp, ms = bx + 182, bx + 207
    c.text((mp + ms) / 2 + 3, by + bh + 11, "mean", size=7.0, anchor="middle", color=AXIS)

    def bar(x: float, lo: float, hi: float, col: str, dashed: bool = False) -> None:
        c.line(x, yb(lo), x, yb(hi), color=col, lw=1.1, dashed=dashed)
        c.line(x - 2.6, yb(lo), x + 2.6, yb(lo), color=col, lw=1.0)
        c.line(x - 2.6, yb(hi), x + 2.6, yb(hi), color=col, lw=1.0)

    pb = prim["preregistered_seeded_bootstrap"]
    sb = sec["preregistered_seeded_bootstrap"]
    bar(mp, pb["ci95"][0], pb["ci95"][1], ECHO)
    bar(mp + 8, prim["posthoc_student_t_ci95"][0], prim["posthoc_student_t_ci95"][1], ECHO, dashed=True)
    _marker(c, "circle", mp, yb(pb["mean_delta"]), ECHO)
    bar(ms, sb["ci95"][0], sb["ci95"][1], FROZEN)
    _marker(c, "diamond", ms, yb(sb["mean_delta"]), FROZEN)
    legend = [("circle", ECHO, "vs max(C1, C3): primary, preregistered"),
              ("diamond", FROZEN, "vs C2 frozen calibration: secondary, descriptive")]
    for j, (shape, col, label) in enumerate(legend):
        ly = by + bh + 27 + j * 12
        _marker(c, shape, bx + 4, ly - 2.5, col)
        c.text(bx + 12, ly, label, size=6.8, color=AXIS)
    c.text(bx, by + bh + 51, "Mean bars: solid = 95% bootstrap CI (prereg.), dashed = Student-t (post hoc)",
           size=6.4, color=MUTED)
    return c


def build_fig2(rows: Sequence[Dict[str, Any]]) -> VectorCanvas:
    w, h = 576.0, 312.0
    c = VectorCanvas(w, h)
    c.text(w / 2, 15, "Echo return (x) against held-out fidelity (y) for the 10 placements in each window",
           size=9.2, bold=True, anchor="middle")
    pw, ph = 140.0, 92.0
    xmax, ymax = 0.9, 0.8
    for k, r in enumerate(rows):
        px = 58.0 + (k % 3) * 180.0
        py = 44.0 + (k // 3) * 138.0
        c.text(px, py - 7, f"{r['window']}   rho_echo = {r['spearman_echo']:.3f}", size=7.4, bold=True, color=AXIS)
        c.rect(px, py, pw, ph, fill="#ffffff", stroke=AXIS, lw=0.8)
        for v in (0.0, 0.3, 0.6, 0.9):
            x = px + v / xmax * pw
            if 0.0 < v < xmax:
                c.line(x, py, x, py + ph, color=GRID, lw=0.5)
            c.text(x, py + ph + 9, f"{v:.1f}", size=6.2, anchor="middle", mono=True, color=AXIS)
        for v in (0.0, 0.4, 0.8):
            y = py + (1.0 - v / ymax) * ph
            if 0.0 < v < ymax:
                c.line(px, y, px + pw, y, color=GRID, lw=0.5)
            c.text(px - 4, y + 2.2, f"{v:.1f}", size=6.2, anchor="end", mono=True, color=AXIS)
        c.text(px + pw / 2, py + ph + 19, "echo return", size=6.4, anchor="middle", color=MUTED)
        for p in r["placements"]:
            x = px + min(p["echo_probe_16cz"], xmax) / xmax * pw
            y = py + (1.0 - min(p["heldout_composite"], ymax) / ymax) * ph
            c.circle(x, y, 2.5, fill=ECHO, stroke="#ffffff", lw=0.4)
    return c


# ---------------------------------------------------------------- content

def build_content(nums: Dict[str, Any], manifest: Dict[str, Any], doi: Optional[str]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    rows = nums["windows"]
    agg = nums["aggregate"]
    prim = agg["primary_vs_fresh_calibration"]
    sec = agg["secondary_vs_frozen_calibration"]
    pb, sb = prim["preregistered_seeded_bootstrap"], sec["preregistered_seeded_bootstrap"]
    if pb["verdict"] != "SUPPORTED" or sb["verdict"] != "INCONCLUSIVE":
        raise SystemExit(f"the text below assumes primary SUPPORTED / secondary INCONCLUSIVE, got {pb['verdict']} / {sb['verdict']}")
    if not all(r["spearman_fresh_calibration"] > r["spearman_topology"] for r in rows):
        raise SystemExit("the text assumes fresh calibration is the stronger primary comparator in every window")
    p1, p2 = nums["pilots_excluded"]
    prereg = nums["preregistration_md_sha256"]
    qpy = nums["qpy_sha256"]
    subs = [dt.datetime.fromisoformat(r["submitted_utc"]) for r in rows]
    span_days = (subs[-1] - subs[0]).total_seconds() / 86400.0
    gaps = [r["hours_since_previous_window"] for r in rows if r["hours_since_previous_window"] is not None]
    staged = dt.datetime.fromisoformat(manifest["staged_utc"].replace("Z", "+00:00"))
    ages = [(s - staged).total_seconds() / 86400.0 for s in subs]
    loo = prim["posthoc_leave_one_window_out_means"]
    echo_best = sum(r["posthoc_top1_regret_echo"] == 0 for r in rows)
    fresh_best = sum(r["posthoc_top1_regret_fresh_calibration"] == 0 for r in rows)
    idr = [r["mean_identity_return"] for r in rows]
    ovr = [r["mean_overrot_return"] for r in rows]
    ech = [r["mean_echo_return"] for r in rows]
    lo_echo = min(rows, key=lambda r: r["spearman_echo"])
    hi_echo = max(rows, key=lambda r: r["spearman_echo"])
    neg = [r for r in rows if r["delta_primary"] <= 0]
    n_cells = len(rows) * len(rows[0]["placements"])
    archive = (f"Zenodo, doi:{doi}" if doi else "Zenodo (DOI assigned on publication)")
    tot_shots = agg["total_shots"]

    abstract = (
        "Qubit placements on superconducting processors are usually chosen from the provider's published calibration "
        "data, which is measured hours before a job runs and can miss faults that matter for a given circuit. We "
        "preregistered a test of a cheap alternative: a 16-CZ echo circuit run on every candidate placement inside the same job. On the "
        "156-qubit IBM Heron r2 processor ibm_fez we ran one frozen bundle of 240 circuits (10 vertex-disjoint five-qubit "
        "placements × 8 circuits × 3 interleaved blocks, 256 shots each) in each of six calibration windows over "
        f"{span_days:.1f} days ({len(rows)} jobs, {tot_shots:,} shots, {agg['total_qpu_charge_time_seconds']} s of QPU "
        "time). In each window we ranked the placements by echo return, by a calibration score computed from properties "
        "fetched just before submission, and by a topology score, and measured each ranking by its Spearman correlation "
        "with mean success on three held-out workloads. The echo ranking's correlation averaged "
        f"{f3(agg['mean_spearman_echo'])}, against {f3(agg['mean_spearman_fresh_calibration'])} for fresh calibration "
        f"and {f3(agg['mean_spearman_topology'])} for topology. The preregistered primary statistic, the mean over "
        "windows of «rho_echo» − max(«rho_C1», «rho_C3»), was "
        f"{s3(pb['mean_delta'])} with a 95% percentile-bootstrap interval of {ci(pb['ci95'])}, which meets the "
        f"preregistered criterion for SUPPORTED; the echo ranking led in {pb['sign_test_positive']} of {len(rows)} "
        f"windows (exact sign test p = {pf(pb['sign_test_p_two_sided'])}). The support is fragile: a Student-t interval, "
        f"which was not preregistered, is {ci(prim['posthoc_student_t_ci95'])}, and against the calibration snapshot "
        f"frozen at staging, which out-ranked the fresh snapshot in {agg['n_windows_frozen_beats_fresh_calibration']} "
        f"of {len(rows)} windows, the same statistic was {s3(sb['mean_delta'])} {ci(sb['ci95'])}, inconclusive. The "
        "data are consistent with a modest advantage for the echo probe on this one device and say nothing yet about "
        "other processors."
    )

    meta = {
        "title": TITLE,
        "abstract": abstract,
        "metadata_rows": [
            ("Protocol", f"OSIRIS-ECHO-FEZ-CONFIRM | preregistration sha256 {prereg[:16]}... | parent OSIRIS-ECHO-FEZ"),
            ("Hardware", f"ibm_fez (IBM Heron r2, 156 qubits) | {len(rows)} jobs x 240 PUBs x 256 shots = {tot_shots:,} shots | "
                         f"{agg['total_qpu_charge_time_seconds']} s QPU"),
            ("Execution", f"PHYSICAL_QPU, all jobs DONE | raw counts, no mitigation | circuits: QPY sha256 {qpy[:16]}..."),
            ("Archive", archive),
        ],
    }

    B: List[Dict[str, Any]] = []

    def section(title: str, numbered: bool = True) -> None:
        B.append({"kind": "section", "title": title, "numbered": numbered})

    def subsection(title: str) -> None:
        B.append({"kind": "subsection", "title": title})

    def para(text: str, lead: Optional[str] = None) -> None:
        B.append({"kind": "para", "text": text, "lead": lead})

    def bullets(items: Sequence[Tuple[Optional[str], str]]) -> None:
        B.append({"kind": "bullets", "items": list(items)})

    def equation(pdf_lines: Sequence[str], tex: str) -> None:
        B.append({"kind": "equation", "pdf": list(pdf_lines), "tex": tex})

    B.append({"kind": "callout", "title": "Preregistered result and its limits", "tone": "warn", "items": [
        f"Primary (echo vs. the better of fresh calibration C1 and topology C3): «Dbar» = {s3(pb['mean_delta'])}, 95% "
        f"bootstrap CI {ci(pb['ci95'])}, so SUPPORTED under the preregistered rule.",
        f"Secondary (vs. the frozen staging calibration C2, descriptive): «Dbar» = {s3(sb['mean_delta'])}, CI "
        f"{ci(sb['ci95'])}, INCONCLUSIVE. Sign tests: {pb['sign_test_positive']}/6 positive (p = "
        f"{pf(pb['sign_test_p_two_sided'])}) and {sb['sign_test_positive']}/6 (p = {pf(sb['sign_test_p_two_sided'])}).",
        f"Post hoc: a Student-t 95% interval for the primary mean, {ci(prim['posthoc_student_t_ci95'])}, includes zero; "
        f"exact Wilcoxon signed-rank p = {pf(prim['posthoc_wilcoxon_signed_rank_exact_two_sided_p'])}. Leaving out any "
        f"one window gives a primary mean between {s3(min(loo))} and {s3(max(loo))}.",
        "Scope: one processor, one set of 10 placements, one calibration formula, six windows in "
        f"{span_days:.1f} days.",
    ]})

    section("Introduction")
    para("Compilers and users choose which physical qubits run a circuit largely from calibration data: the gate and "
         "readout error rates that the provider measures and publishes «cite:murali2019,tannu2019,nation2023». These "
         "numbers are averages measured at one time, while qubit properties fluctuate over minutes to hours "
         "«cite:klimov2018,burnett2019», so a ranking built from them can be stale when a job runs. Our earlier "
         "preregistered studies found that moving a 40-qubit circuit between calibration-ranked paths with the same gate "
         "count could halve its fidelity «cite:tmap02», and that replacing published readout errors with a per-job "
         "readout probe helped qubit selection on ibm_marrakesh but hurt it on ibm_fez «cite:tmap04».")
    para("Here we test a different probe. Instead of measuring readout alone, a short 16-CZ echo circuit exercises the "
         "CZ couplings, single-qubit gates and readout that a workload will use, on the same qubits and in the same "
         "job. An exploratory pilot on ibm_fez gave mixed single-window results: in one window the echo ranking trailed "
         f"a calibration ranking ({s3(p1['delta'])}), in another it led ({s3(p2['delta'])}) (Table 3). Single windows "
         "cannot separate a real advantage from window-to-window variation, so we preregistered a confirmatory test over "
         "six calibration windows with the decision rule fixed in advance «cite:nosek2018». This paper reports that test "
         "in full, including the analyses that weaken its conclusion.")
    para("Across independent calibration windows, does the 16-CZ echo probe rank 10 disjoint five-qubit placements by "
         "held-out performance better than the comparators do?", lead="Question.")

    section("Hypotheses and decision rule")
    para("For window w, let «rho_Xw» be the Spearman rank correlation «cite:spearman1904» across the 10 placements "
         "between scorer X and the held-out fidelity defined in Section 3. The primary endpoint is")
    equation(["Delta_w = rho_echo,w - max( rho_C1,w , rho_C3,w )"],
             r"\Delta_w = \rho_{\mathrm{echo},w} - \max\left(\rho_{C1,w},\, \rho_{C3,w}\right)")
    para("where C1 is the fresh-calibration score and C3 the topology score (Section 3.4). The test statistic is the mean "
         "over the six windows,")
    equation(["mean Delta = (1/6) * sum_{w=1..6} Delta_w"], r"\bar{\Delta} = \frac{1}{6}\sum_{w=1}^{6} \Delta_w")
    para("with a 95% percentile bootstrap interval over windows «cite:efron1979» (10,000 resamples, seed 20261130).")
    bullets([
        ("H0.", "The echo probe ranks no better than the best comparator: «Dbar» ≤ 0."),
        ("H1.", "The echo probe ranks better: «Dbar» > 0."),
        ("Decision rule.", "SUPPORTED if the interval's lower bound is above 0, REFUTED if its upper bound is below 0, "
                           "INCONCLUSIVE otherwise. The rule is not applied to fewer than six windows."),
        ("Secondary, descriptive.", "The same statistic against C2 (frozen calibration), an exact two-sided sign test on "
                                    "the six «Delta_w», and a SPAM-normalised echo score labelled post hoc."),
    ])
    para(f"The preregistration (sha256 {prereg[:16]}...) was committed at 2026-11-30 14:48:44 UTC, before W1 was "
         "submitted at 14:48:57 UTC, and its hash is recorded in all six window records. The number of windows, the "
         "comparators, the score formula and the decision rule were not changed afterwards. Two pilot windows that "
         "motivated the test are excluded from it.")

    section("Design")
    subsection("Device and placements")
    para("All jobs ran on «tt:ibm_fez», a 156-qubit IBM Heron r2 processor with heavy-hex connectivity "
         "«cite:chamberland2020». The candidates are 10 vertex-disjoint five-qubit subgraphs (50 distinct transmons), each "
         "a four-qubit chain with one branch, so each contains four CZ couplings. Table 2 lists them.")
    subsection("Circuits")
    para("Each placement runs eight circuits. All were compiled once to the ibm_fez instruction set and frozen in a QPY "
         f"bundle (sha256 {qpy[:16]}...) that every window reused unchanged.")
    bullets([
        ("Echo probe (16 CZ).", "A stabilizer-reflected circuit whose ideal output is «ket0»; its success probability is "
                                "the placement's echo return."),
        ("Identity control (0 CZ).", "Prepares and measures «ket0»: a readout baseline."),
        ("Over-rotation control.", "The same echo built with a deliberate 0.16 rad coherent over-rotation (RZ and RX), "
                                   "a positive control that should return less than the echo."),
        ("Held-out workloads.", "Never used to build any score: a 30-CZ five-qubit random Clifford circuit, a 24-CZ "
                                "non-Clifford mirror-type circuit with a single target output «cite:proctor2022», and a "
                                "72-CZ permutation circuit (inversion in the binary tetrahedral group) run on three inputs."),
    ])
    subsection("Schedule and execution")
    para("The 80 circuits (10 placements × 8) are repeated in 3 temporally interleaved, randomised blocks at 256 shots "
         "per circuit: 240 circuits and 61,440 shots per job, 768 shots per (placement, circuit) cell. Jobs ran through "
         "the Qiskit Runtime SamplerV2 primitive «cite:qiskit2024» with default options. Counts were analysed raw, "
         "with no readout mitigation and no postselection.")
    subsection("Scores and held-out fidelity")
    para("A cell's success probability is the fraction of its 768 shots that return the circuit's ideal output. A "
         "placement's held-out fidelity is the mean of three numbers: the Clifford success, the mirror success, and the "
         "mean success over the three permutation inputs. The four scorers are:")
    bullets([
        ("Echo.", "The placement's echo return in the same job."),
        ("C1, fresh calibration (primary comparator).", "The score in Eq. (3), from ibm_fez properties fetched "
                                                        "immediately before submission and stored with the window."),
        ("C2, frozen calibration (secondary).", f"The same formula from the staging snapshot of "
                                                f"{staged.strftime('%Y-%m-%d')}, {min(ages):.0f} to {max(ages):.0f} days "
                                                "old at the six windows."),
        ("C3, topology.", "A connectivity-degree score per placement, fixed at staging."),
    ])
    equation(["s_cal = -( 16 * mean eps_CZ + 5 * mean eps_RO + 20 * mean eps_SX )"],
             r"s_{\mathrm{cal}} = -\left(16\,\bar{\epsilon}_{\mathrm{CZ}} + 5\,\bar{\epsilon}_{\mathrm{RO}}"
             r" + 20\,\bar{\epsilon}_{\mathrm{SX}}\right)")
    para("Here the CZ error is averaged over the placement's four couplings and the readout and SX errors over its five "
         "qubits. The weights were fixed by the parent protocol before any data were taken and were not tuned.")
    subsection("Windows and gates")
    para("The six windows W1-W6 were fixed in advance, with no optional stopping. A window could be submitted only if "
         "the backend's calibration timestamp differed from every earlier window and at least 12 h had passed since "
         "the previous submission; both gates were enforced in code, as was a per-window operator approval string tied "
         f"to the bundle hash. The windows were submitted between {subs[0].strftime('%Y-%m-%d')} and "
         f"{subs[-1].strftime('%Y-%m-%d')}, {min(gaps):.1f} to {max(gaps):.1f} h apart (Table 1). Each job used "
         f"{rows[0]['qpu_charge_time_seconds']} s of QPU time; no job failed and none was resubmitted. All six jobs ran "
         "under the same IBM Quantum Platform open-plan account and instance. The API key was replaced before W6; a "
         "read-only check before submission confirmed that the account and instance were unchanged. The pilot windows "
         "ran under a different account.")

    section("Results")
    subsection("Primary endpoint")
    t1_rows = []
    for r in rows:
        cal = dt.datetime.fromisoformat(r["calibration_last_update"]).astimezone(dt.timezone.utc)
        t1_rows.append([r["window"], f"«tt:{r['job_id']}»", cal.strftime("%m-%d %H:%M"), f3(r["spearman_echo"]),
                        f3(r["spearman_fresh_calibration"]), f3(r["spearman_frozen_calibration"]),
                        f3(r["spearman_topology"]), s3(r["delta_primary"]), s3(r["delta_secondary"])])
    t1_rows.append(["Mean", "", "", f3(agg["mean_spearman_echo"]), f3(agg["mean_spearman_fresh_calibration"]),
                    f3(agg["mean_spearman_frozen_calibration"]), f3(agg["mean_spearman_topology"]),
                    s3(pb["mean_delta"]), s3(sb["mean_delta"])])
    B.append({"kind": "table",
              "caption": "Per-window results. Calibration is the backend's properties timestamp at submission (UTC, "
                         "2026). Spearman correlations are across the 10 placements against held-out fidelity. "
                         "«Delta_w» is Eq. (1); the last column replaces C1 by the frozen calibration C2.",
              "headers": ["Window", "IBM job ID", "Calibration", "«rho_echo»", "«rho_C1» fresh", "«rho_C2» frozen",
                          "«rho_C3» topo.", "«Delta_w»", "«Delta_w» vs C2"],
              "rows": t1_rows, "widths": [36, 112, 62, 44, 50, 52, 48, 46, 56], "mono": [False, True] + [False] * 7,
              "aligns": ["left", "left", "left"] + ["right"] * 6, "spec": "lllrrrrrr", "rule_before_last": True})
    para(f"The echo ranking's correlation with held-out fidelity ranged from {f3(lo_echo['spearman_echo'])} "
         f"({lo_echo['window']}) to {f3(hi_echo['spearman_echo'])} ({hi_echo['window']}), mean "
         f"{f3(agg['mean_spearman_echo'])}. Fresh calibration averaged {f3(agg['mean_spearman_fresh_calibration'])} and "
         f"topology {f3(agg['mean_spearman_topology'])}. Fresh calibration scored above topology in every window, "
         "so «Delta_w» is the echo-minus-fresh-calibration difference throughout (Table 1, Figure 1).")
    para(f"The primary statistic is «Dbar» = {s3(pb['mean_delta'])}, with a 95% percentile bootstrap interval of "
         f"{ci(pb['ci95'])} under the preregistered seed. Enumerating all 6^6 = "
         f"{prim['exact_bootstrap']['n_resamples']:,} equally likely resamples gives {ci(prim['exact_bootstrap']['ci95'])}. "
         "The lower bound is above zero, so under the preregistered rule the result is SUPPORTED. The echo ranking led "
         f"in {pb['sign_test_positive']} of {len(rows)} windows; the exception, "
         + ", ".join(f"{r['window']}, had «Delta_w» = {s3(r['delta_primary'])}" for r in neg)
         + f". The exact sign test, which is descriptive, gives p = {pf(pb['sign_test_p_two_sided'])}. The "
         f"standardised effect is «d_z» = {prim['standardized_mean_dz']:.2f} (mean over standard deviation of the six "
         "«Delta_w»).")
    B.append({"kind": "figure", "stem": FIG1, "build": "fig1",
              "caption": "Ranking quality per window. (a) Spearman correlation across the 10 placements between each "
                         "score and held-out fidelity: echo return (blue filled circles), fresh calibration C1 "
                         "(vermillion squares), frozen calibration C2 (purple open diamonds) and topology C3 (green open "
                         "triangles). (b) «Delta_w» against the primary comparator (blue circles) and against frozen "
                         "calibration (purple diamonds). At right, the means with their preregistered 95% percentile "
                         "bootstrap intervals (solid) and, for the primary mean, a post-hoc Student-t interval "
                         "(dashed). Pilot windows are excluded."})
    subsection("Secondary comparison")
    para(f"Against the frozen calibration the echo ranking led in {agg['n_windows_echo_beats_frozen_calibration']} of "
         f"{len(rows)} windows, with «Dbar» = {s3(sb['mean_delta'])} and interval {ci(sb['ci95'])}: inconclusive "
         f"(sign test p = {pf(sb['sign_test_p_two_sided'])}). The frozen snapshot ranked the placements better than "
         f"the fresh one in {agg['n_windows_frozen_beats_fresh_calibration']} of {len(rows)} windows (mean "
         f"{f3(agg['mean_spearman_frozen_calibration'])} against {f3(agg['mean_spearman_fresh_calibration'])}), although "
         "the preregistration expected fresh calibration to be the stronger comparator.")
    subsection("Controls")
    para(f"Window-mean identity returns were {f3(min(idr))} to {f3(max(idr))}. The over-rotation control returned less "
         f"than the echo probe in {agg['n_windows_overrot_below_echo']} of {len(rows)} windows (window means "
         f"{f3(min(ovr))} to {f3(max(ovr))}, against {f3(min(ech))} to {f3(max(ech))} for the echo), as a positive "
         f"control should. Across the {n_cells} placement-windows, echo returns ranged from "
         f"{f3(agg['range_echo_probe_16cz'][0])} to {f3(agg['range_echo_probe_16cz'][1])} and held-out fidelities from "
         f"{f3(agg['range_heldout_composite'][0])} to {f3(agg['range_heldout_composite'][1])}; Figure 2 shows each "
         "window.")
    B.append({"kind": "figure", "stem": FIG2, "build": "fig2",
              "caption": "Echo return against held-out fidelity for each placement, one panel per window. Each point is "
                         "one placement (768 shots per cell for each circuit). Panel titles give the window and "
                         "«rho_echo»."})
    per = {}
    for r in rows:
        for p in r["placements"]:
            per.setdefault(p["placement_id"], []).append(p)
    t2_rows = []
    for pid in sorted(per):
        ps = per[pid]
        t2_rows.append([str(pid), "[" + ", ".join(str(q) for q in ps[0]["physical_qubits"]) + "]",
                        f3(sum(p["echo_probe_16cz"] for p in ps) / len(ps)),
                        f3(sum(p["heldout_composite"] for p in ps) / len(ps)),
                        s3(sum(p["fresh_calibration_rank_score"] for p in ps) / len(ps)),
                        f"{ps[0]['topology_degree_score']:.2f}".replace("-", "−")])
    B.append({"kind": "table",
              "caption": "The 10 placements, with means over the six windows of echo return, held-out fidelity and "
                         "fresh calibration score (Eq. 3), and the fixed topology score.",
              "headers": ["Placement", "Physical qubits", "Echo return", "Held-out fidelity", "Fresh cal. score",
                          "Topology score"],
              "rows": t2_rows, "widths": [56, 130, 70, 86, 84, 80], "mono": [False, True, False, False, False, False],
              "aligns": ["left", "left", "right", "right", "right", "right"], "spec": "llrrrr"})
    subsection("Post-hoc analyses")
    para("None of the following was preregistered; they bear on how much weight the primary verdict can carry.")
    bullets([
        ("Interval method.", "With six windows, percentile bootstrap intervals tend to be too narrow «cite:efron1993». "
                             f"A Student-t 95% interval for the primary mean is {ci(prim['posthoc_student_t_ci95'])}, "
                             "which includes zero, and an exact Wilcoxon signed-rank test gives p = "
                             f"{pf(prim['posthoc_wilcoxon_signed_rank_exact_two_sided_p'])}. The preregistered verdict "
                             "stands, but it depends on the interval method chosen in advance."),
        ("Leave one window out.", f"Dropping any single window leaves the primary mean between {s3(min(loo))} and "
                                  f"{s3(max(loo))}."),
        ("SPAM-normalised echo.", "Dividing each placement's echo return by its identity-control return gives a mean "
                                  f"correlation of {f3(agg['mean_posthoc_spearman_spam_normalized_echo'])}, close to the "
                                  f"raw echo's {f3(agg['mean_spearman_echo'])}. This suggests that readout differences "
                                  "alone do not explain the echo ranking."),
        ("Choosing one placement.", "Picking the top-ranked placement, the echo choice fell on average "
                                    f"{f3(agg['mean_posthoc_top1_regret_echo'])} below the window's best held-out "
                                    "fidelity, the fresh-calibration choice "
                                    f"{f3(agg['mean_posthoc_top1_regret_fresh_calibration'])} below and the topology "
                                    f"choice {f3(agg['mean_posthoc_top1_regret_topology'])} below. The echo probe picked "
                                    f"the best placement in {echo_best} of {len(rows)} windows, fresh calibration in "
                                    f"{fresh_best}."),
    ])
    subsection("Pilot windows (excluded)")
    B.append({"kind": "table",
              "caption": "Pilot windows that motivated the test. They are excluded from every statistic above. P1 was "
                         "scored against the staging calibration; the P2 values are those recorded in the "
                         "preregistration.",
              "headers": ["Window", "IBM job ID", "«rho_echo»", "«rho_C2» (staging cal.)", "«rho_echo» − «rho_C2»"],
              "rows": [[p["window"], f"«tt:{p['job_id']}»", f"{p['spearman_echo']:.4f}",
                        f"{p['spearman_frozen_calibration']:.4f}", s3(p["delta"])] for p in (p1, p2)],
              "widths": [52, 130, 80, 120, 110], "mono": [False, True, False, False, False],
              "aligns": ["left", "left", "right", "right", "right"], "spec": "llrrr"})

    section("Discussion")
    subsection("What the result means")
    para("Under its preregistered rule, the test supports this statement: on ibm_fez, over these "
         f"{span_days:.1f} days, a 16-CZ echo probe run inside the job ranked these 10 placements by held-out "
         "performance better than a score built from calibration data fetched just before the job. The gain is "
         f"moderate (mean Spearman difference {s3(pb['mean_delta'])}) and appeared in {pb['sign_test_positive']} of "
         f"{len(rows)} windows. For the practical task of picking one placement, the echo probe's choice was the best "
         f"available in {echo_best} windows, fresh calibration's in {fresh_best}.")
    subsection("What it does not mean")
    bullets([
        ("Not a general result.", "One processor, one set of 10 placements and one calibration formula were tested. On "
                                  "this same processor a different, readout-only probe lost to calibration data in our "
                                  "earlier study «cite:tmap04»."),
        ("Not a robust margin.", f"The interval's lower bound ({s3(pb['ci95'][0])}) is close to zero, the sign test is "
                                 "not significant, and a t interval that was not preregistered includes zero."),
        ("Not echo against calibration as such.", "The older, frozen snapshot ranked the placements better than the "
                                                  f"fresh one in {agg['n_windows_frozen_beats_fresh_calibration']} of "
                                                  f"{len(rows)} windows, and against it the echo advantage was "
                                                  "inconclusive. Part of the primary result may reflect a weak fresh "
                                                  "snapshot in these windows rather than a strong probe."),
        ("Not prediction of a later job.", "The echo and held-out circuits ran in the same job on the same qubits, "
                                           "interleaved in blocks. That is how the probe is meant to be used, but both "
                                           "see the same transient faults during the job. The test measures in-job "
                                           "ranking, not prediction of a later job."),
        ("Not free.", "The probe used one eighth of each job's shots here, and its cost grows with the number of "
                      "candidates. Calibration data costs nothing to read."),
        ("Not fully independent windows.", "The windows share the device and the placements. Persistent differences in "
                                           "qubit quality could make the ranking easier to recover in every window, and "
                                           "the bootstrap treats the windows as exchangeable."),
    ])

    section("Conclusion")
    para(f"Six preregistered windows on ibm_fez met the preregistered criterion for an echo-probe advantage over fresh "
         f"calibration data in ranking qubit placements («Dbar» = {s3(pb['mean_delta'])}, 95% bootstrap interval "
         f"{ci(pb['ci95'])}). The advantage is modest, depends on the interval method, and is inconclusive against an "
         "older calibration snapshot. A useful next test would repeat the protocol on other Heron r2 processors and run "
         "the echo probe in a separate, earlier job, to test prediction rather than in-job ranking.")

    section("Data availability", numbered=False)
    para("Raw counts (gzipped JSON with SHA-256), calibration snapshots and window records for W1-W6 are in "
         "«tt:experiments/echo_fez_confirmatory/windows/» of the osiris-cli repository, with the runner, the "
         "preregistration and the frozen circuit bundle; the same files are in the archive record. "
         "«tt:compute_echo_confirm_numbers.py» recomputes every number in this paper from the raw counts and checks it "
         "against the stored window records; «tt:generate_echo_confirm_paper.py» produces this PDF, its LaTeX source and "
         f"the figures. IBM job IDs are in Table 1. Archive: {archive}.")
    section("Acknowledgements", numbered=False)
    para("We acknowledge the use of IBM Quantum services; the views expressed are the author's and do not reflect the "
         "official policy or position of IBM or the IBM Quantum team. The analysis scripts and a first draft of this "
         "text were prepared with the help of Claude (Anthropic), an AI model; every number is produced by the scripts "
         "named above from the raw counts.")
    return meta, B


# ---------------------------------------------------------------- emitters

def emit_pdf(meta: Dict[str, Any], blocks: Sequence[Dict[str, Any]], cites: Cites,
             figs: Dict[str, VectorCanvas]) -> bytes:
    doc = PreprintDocument(
        short_title="Echo-probe placement ranking on ibm_fez: six-window confirmatory test",
        manuscript_id="OSIRIS-ECHO-FEZ-CONFIRM",
        execution_tier="HARDWARE_ATTESTED",
        footer_left="ibm_fez, 6 jobs (W1-W6)  |  OSIRIS-ECHO-FEZ-CONFIRM  |  PHYSICAL_QPU data",
    )
    doc.add_title_block(title=pdf_text(meta["title"], cites), author=AUTHOR, affiliation=AFFILIATION,
                        date_str=DATE_LONG,
                        metadata_rows=[(k, pdf_text(v, cites)) for k, v in meta["metadata_rows"]],
                        abstract=pdf_text(meta["abstract"], cites))
    sec_n = sub_n = eq_n = tab_n = 0
    for b in blocks:
        k = b["kind"]
        if k == "section":
            if b["numbered"]:
                sec_n += 1
                sub_n = 0
                doc.add_section(f"{sec_n}. {pdf_text(b['title'], cites)}")
            else:
                doc.add_section(pdf_text(b["title"], cites))
        elif k == "subsection":
            sub_n += 1
            doc.add_subsection(f"{sec_n}.{sub_n} {pdf_text(b['title'], cites)}")
        elif k == "para":
            doc.add_paragraph(pdf_text(b["text"], cites), lead_in=pdf_text(b["lead"], cites) if b["lead"] else None)
        elif k == "bullets":
            doc.add_bullets([(pdf_text(lead, cites) if lead else None, pdf_text(t, cites)) for lead, t in b["items"]])
        elif k == "equation":
            eq_n += 1
            doc.add_equation(b["pdf"], eq_num=str(eq_n))
        elif k == "table":
            tab_n += 1
            doc.add_table(f"Table {tab_n}. " + pdf_text(b["caption"], cites), [pdf_text(h, cites) for h in b["headers"]],
                          [[pdf_text(cell, cites) for cell in row] for row in b["rows"]], col_widths=b["widths"],
                          alignments=b["aligns"], mono_cols=b["mono"])
        elif k == "figure":
            doc.add_figure(figs[b["build"]], pdf_text(b["caption"], cites))
        elif k == "callout":
            doc.add_callout_box(pdf_text(b["title"], cites).upper(), [pdf_text(i, cites) for i in b["items"]],
                                tone=b["tone"])
        else:
            raise ValueError(k)
    doc.add_references([f"[{i}] {pdf_text(REFS[key], cites)}" for i, key in enumerate(cites.order, 1)])
    return doc.to_pdf_bytes()


def emit_tex(meta: Dict[str, Any], blocks: Sequence[Dict[str, Any]], cites: Cites) -> str:
    L = [
        r"% Generated by generate_echo_confirm_paper.py from echo_confirm_numbers.json. Do not edit by hand.",
        r"\documentclass[11pt]{article}",
        r"\usepackage[margin=1in]{geometry}",
        r"\usepackage{amsmath,amssymb}",
        r"\usepackage{booktabs}",
        r"\usepackage{graphicx}",
        r"\usepackage[hidelinks]{hyperref}",
        "",
        r"\title{\bfseries " + tex_text(meta["title"]) + "}",
        r"\author{" + tex_text(AUTHOR) + r"\\ \small " + tex_text(AFFILIATION) + "}",
        r"\date{" + DATE_LONG + "}",
        "",
        r"\begin{document}",
        r"\maketitle",
        r"\begin{abstract}",
        tex_text(meta["abstract"]),
        r"\end{abstract}",
        "",
        r"\noindent\small " + r" \\ ".join(r"\textbf{" + tex_text(k) + ":} " + tex_text(v)
                                           for k, v in meta["metadata_rows"]) + r"\normalsize",
        "",
    ]
    for b in blocks:
        k = b["kind"]
        if k == "section":
            L.append(("\\section{" if b["numbered"] else "\\section*{") + tex_text(b["title"]) + "}")
        elif k == "subsection":
            L.append(r"\subsection{" + tex_text(b["title"]) + "}")
        elif k == "para":
            lead = (r"\textbf{" + tex_text(b["lead"]) + "} ") if b["lead"] else ""
            L += [lead + tex_text(b["text"]), ""]
        elif k == "bullets":
            L.append(r"\begin{itemize}")
            for lead, t in b["items"]:
                L.append(r"\item " + ((r"\textbf{" + tex_text(lead) + "} ") if lead else "") + tex_text(t))
            L += [r"\end{itemize}", ""]
        elif k == "equation":
            L += [r"\begin{equation}", b["tex"], r"\end{equation}"]
        elif k == "table":
            body = [" & ".join(tex_text(cell) for cell in row) + r" \\" for row in b["rows"]]
            if b.get("rule_before_last"):
                body.insert(len(body) - 1, r"\midrule")
            L += [r"\begin{table}[htbp]", r"\centering", r"\small", r"\setlength{\tabcolsep}{4pt}",
                  r"\caption{" + tex_text(b["caption"]) + "}",
                  r"\begin{tabular}{" + b["spec"] + "}", r"\toprule",
                  " & ".join(tex_text(h) for h in b["headers"]) + r" \\", r"\midrule", *body, r"\bottomrule",
                  r"\end{tabular}", r"\end{table}", ""]
        elif k == "figure":
            L += [r"\begin{figure}[htbp]", r"\centering", r"\includegraphics[width=\linewidth]{" + b["stem"] + ".pdf}",
                  r"\caption{" + tex_text(b["caption"]) + "}", r"\end{figure}", ""]
        elif k == "callout":
            L += [r"\begin{center}", r"\fbox{\begin{minipage}{0.94\linewidth}\small",
                  r"\textbf{" + tex_text(b["title"]) + "}", r"\begin{itemize}"]
            L += [r"\item " + tex_text(i) for i in b["items"]]
            L += [r"\end{itemize}", r"\end{minipage}}", r"\end{center}", ""]
        else:
            raise ValueError(k)
    L.append(r"\begin{thebibliography}{99}")
    L += [r"\bibitem{" + key + "} " + tex_text(REFS[key]) for key in cites.order]
    L += [r"\end{thebibliography}", r"\end{document}", ""]
    return "\n".join(L)


def zenodo_metadata(meta: Dict[str, Any], nums: Dict[str, Any], doi: Optional[str]) -> Dict[str, Any]:
    rows = nums["windows"]
    jobs = ", ".join(f"{r['window']} <code>{r['job_id']}</code>" for r in rows)
    desc = ("<p>" + html_text(meta["abstract"]) + "</p>"
            "<p><strong>Data in this record:</strong> raw counts, calibration snapshots and window records for all six "
            f"windows ({jobs}); the preregistration; the frozen QPY circuit bundle (sha256 <code>{nums['qpy_sha256']}"
            "</code>); the runner; and the scripts that recompute every number in the paper from the raw counts and "
            "regenerate the PDF, LaTeX source and figures. <code>SHA256SUMS.txt</code> lists the files with their "
            "repository paths.</p>"
            "<p>Execution class: PHYSICAL_QPU (all six jobs DONE on <code>ibm_fez</code>); analysis is classical "
            "post-processing of unmitigated counts. Drafting and analysis code were assisted by Claude (Anthropic), an "
            "AI model.</p>")
    return {
        "title": meta["title"],
        "upload_type": "publication",
        "publication_type": "preprint",
        "publication_date": DATE_ISO,
        "creators": [{"name": "Davis, Devin Phillip", "affiliation": AFFILIATION}],
        "description": desc,
        "access_right": "open",
        "license": "cc-by-4.0",
        "version": "1.0.0",
        "language": "eng",
        "keywords": ["superconducting qubits", "IBM Heron r2", "ibm_fez", "qubit placement", "layout selection",
                     "echo benchmark", "calibration data", "preregistration", "confirmatory test",
                     "Spearman rank correlation", "OSIRIS-ECHO-FEZ-CONFIRM"],
        "related_identifiers": [
            {"identifier": "10.5281/zenodo.24407001", "relation": "references", "scheme": "doi"},
            {"identifier": "10.5281/zenodo.24406426", "relation": "references", "scheme": "doi"},
        ],
        "prereserve_doi": doi is None,
    }


def generate(doi: Optional[str]) -> Dict[str, str]:
    if not NUMBERS.is_file():
        raise SystemExit(f"{NUMBERS.name} is missing; run compute_echo_confirm_numbers.py first")
    nums = json.loads(NUMBERS.read_text(encoding="utf-8"))
    if nums.get("schema") != "osiris.echo_fez_confirm.paper_numbers/1":
        raise SystemExit("unexpected numbers schema")
    if nums["preregistration_md_sha256"] != _sha256(CONF / "PRE_REGISTRATION.md"):
        raise SystemExit("numbers file is stale: preregistration hash differs")
    if nums["aggregate"]["confirmatory_results_sha256"] != _sha256(CONF / "confirmatory_results.json"):
        raise SystemExit("numbers file is stale: confirmatory_results.json differs; rerun the compute script")
    manifest = json.loads((PARENT / "echo_fez_staging_manifest.json").read_text(encoding="utf-8"))
    meta, blocks = build_content(nums, manifest, doi)
    order: List[str] = []
    collect_cites([meta["abstract"], blocks], order)
    cites = Cites(order)

    agg = nums["aggregate"]
    figs = {"fig1": build_fig1(nums["windows"], agg["primary_vs_fresh_calibration"],
                               agg["secondary_vs_frozen_calibration"]),
            "fig2": build_fig2(nums["windows"])}
    figs["fig1"].save(HERE / FIG1)
    figs["fig2"].save(HERE / FIG2)
    (HERE / f"{STEM}.pdf").write_bytes(emit_pdf(meta, blocks, cites, figs))
    (HERE / f"{STEM}.tex").write_text(emit_tex(meta, blocks, cites), encoding="utf-8", newline="\n")
    zen = zenodo_metadata(meta, nums, doi)
    (HERE / "zenodo_metadata.json").write_text(json.dumps(zen, indent=2, ensure_ascii=False) + "\n",
                                               encoding="utf-8", newline="\n")

    excluded = {"SHA256SUMS.txt", "zenodo_receipt.json"}
    paper_files = sorted(p for p in HERE.iterdir() if p.is_file() and p.name not in excluded)
    lines = [f"{_sha256(p)}  {p.relative_to(ROOT).as_posix()}" for p in paper_files + SOURCE_ARTIFACTS]
    (HERE / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return {p.name: _sha256(p) for p in paper_files}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--doi", help="archive DOI to print in the paper (e.g. the Zenodo prereserved DOI)")
    args = ap.parse_args()
    if args.doi and not re.fullmatch(r"10\.5281/zenodo\.\d+", args.doi):
        raise SystemExit("--doi must look like 10.5281/zenodo.<digits>")
    out = generate(args.doi)
    for name, sha in out.items():
        print(f"{sha[:16]}  {name}")


if __name__ == "__main__":
    main()
