"""From a request to a checked quantum circuit, written in DNA-Lang.

The gene library here, or a model, proposes an organism. The canonical compiler (dnalang-core) accepts or
rejects it, and an exact, noiseless simulation says what it measures. Nothing here submits to hardware.
"""

from __future__ import annotations

import cmath
import hashlib
import json
import math
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

MAX_QUBITS = 10  # simulated exactly in plain Python
MAX_LIBRARY_QUBITS = 32
MAX_SOURCE = 64 * 1024
AGREES = 0.1  # total variation distance below which two outcome tables count as the same

# New circuits: a model lists steps, and ``express`` writes the DNA-Lang. (Asked for source, a 7B model on this host got 1 of
# 12 circuits right: it invents syntax and forgets to measure.)
DESIGN = """You design quantum circuits. You list steps; code writes them in DNA-Lang, compiles them and simulates the result.

Reply with JSON only, in this order:
- "expect": what the REQUEST wants to read at the end: every result and its chance. Write each result with qubit 0 first.
- "qubits": how many qubits. They are numbered from 0 and all start at 0.
- "steps": the circuit, in order. Each step has "op", "on" (qubit numbers) and "value" ("" if not needed):
  - "x" flips a qubit. "h" makes a 0 read 0 or 1 equally. Also y, z, s, t, sx.
  - "rx", "ry", "rz" rotate one qubit; "value" is the angle, like "pi/2".
  - "chance" makes a fresh qubit read 1 with probability "value", like "0.25".
  - "cx" flips the second qubit in "on" when the first is 1. Also cz, swap.
  - "ghz", "w", "qft" build that state or transform on the qubits listed.
  - "wait" idles one qubit for "value" microseconds. "echo_x" and "echo_y" are decoupling pulses.
Every qubit is measured at the end automatically. Use as few qubits and steps as the REQUEST needs.

Examples:
REQUEST "2 qubits that always read the same, 1 most of the time, 80%" -> {"expect":[{"bits":"00","p":0.2},{"bits":"11","p":0.8}],
"qubits":2,"steps":[{"op":"chance","on":[0],"value":"0.8"},{"op":"cx","on":[0,1],"value":""}]}
REQUEST "set both qubits to 1 and then flip the first back" -> {"expect":[{"bits":"01","p":1}],"qubits":2,
"steps":[{"op":"x","on":[0],"value":""},{"op":"x","on":[1],"value":""},{"op":"x","on":[0],"value":""}]}
REQUEST "ramsey with 3us" -> {"expect":[{"bits":"0","p":1}],"qubits":1,"steps":[{"op":"h","on":[0],"value":""},
{"op":"wait","on":[0],"value":"3"},{"op":"h","on":[0],"value":""}]}"""

_PLAIN_OPS = ("h", "x", "y", "z", "s", "t", "sx")
_TURNS = ("rx", "ry", "rz")
_PAIRS = ("cx", "cz", "swap")
_GENES = ("ghz", "w", "qft")
_BITS = {"type": "array", "maxItems": 16, "items": {
    "type": "object", "required": ["bits", "p"], "additionalProperties": False,
    "properties": {"bits": {"type": "string", "maxLength": 16}, "p": {"type": "number"}}}}
DESIGN_SCHEMA: Dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["expect", "qubits", "steps"],
    "properties": {
        "expect": _BITS, "qubits": {"type": "integer", "minimum": 1, "maximum": MAX_QUBITS},
        "steps": {"type": "array", "maxItems": 60, "items": {
            "type": "object", "additionalProperties": False, "required": ["op", "on", "value"],
            "properties": {
                "op": {"type": "string", "enum": [*_PLAIN_OPS, *_TURNS, *_PAIRS, *_GENES, "chance", "wait", "echo_x", "echo_y"]},
                "on": {"type": "array", "minItems": 1, "maxItems": MAX_QUBITS, "items": {"type": "integer"}},
                "value": {"type": "string", "maxLength": 24}}}}}}

# Repairing a file does need source. The example is compiled by the tests.
WRITE = """You repair quantum circuits written in DNA-Lang. Change as little as possible. A compiler and an exact simulator check your work. This is the whole syntax:

organism Example {
  gene pair() on a, b {
    h a;            // gates: h x y z s t sx
    cx a, b;        // control, then target. also: cz a, b;  swap a, b;
    ry(pi()/3) a;   // rotations: rx ry rz. An angle uses numbers, pi() and + - * /
    wait(2us) a;    // idle time
    echo(X) a;      // decoupling pulse, X or Y
    cleave a -> ca; // measure. Every target name must be different
    cleave b -> cb;
  }
  genome {
    pair() @ [0, 1]; // ports a, b on qubits 0, 1. Every gene listed here runs, in this order
  }
}

Rules:
- Only the gates above. helix, bond, twist, fold and splice are other names for h, cx, rz, ry and rx: keep the file's own names. There is no tdg, sdg, cp or ccx: use rz(-pi()/4) for tdg, and build the others from cx and rz.
- Inside a gene use only its own port names, never q[0]. Every qubit starts at 0. Measure each qubit once, last.
- After ry(a) or rx(a) on a fresh qubit the chance of reading 1 is sin(a/2) squared.
- The first qubit measured is the rightmost bit of a result.

Reply with JSON only:
- "source": the whole repaired organism.
- "say": one short sentence about what you changed."""

SCHEMA: Dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["source", "say"],
    "properties": {"source": {"type": "string", "maxLength": 4000}, "say": {"type": "string", "maxLength": 300}}}
REPLY_TOKENS = 1500


class Rejected(ValueError):
    """The compiler refused the source. The text says why."""


class Unavailable(RuntimeError):
    """The DNA-Lang compiler is not installed."""


@dataclass(frozen=True)
class Checked:
    """An organism the compiler accepted."""

    name: str
    source: str
    qubits: int
    two_qubit: int
    depth: int
    lcid: str
    warnings: Tuple[str, ...]
    outcomes: Optional[Dict[str, float]]  # from exact simulation
    why_not: str = ""  # why there are no outcomes


# ---------------------------------------------------------------- compile and simulate


def check(source: str) -> Checked:
    """Compile ``source`` with dnalang-core and simulate it exactly. Raises Rejected or Unavailable."""
    from osiris_cli.providers import dnalang_tket as canonical

    if len(source) > MAX_SOURCE:
        raise Rejected("the source is too large")
    try:
        org, circuit, lcid = canonical.canonical_circuit(source)
        import dnalang

        warnings = tuple(str(w) for w in dnalang.check(org).warnings)
    except canonical.CanonicalToolchainUnavailable as exc:
        raise Unavailable(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - any failure to compile is a rejection, with its reason
        raise Rejected(str(exc) or type(exc).__name__) from exc
    outcomes, why_not = simulate(circuit)
    return Checked(org.name, source, circuit.n_qubits, circuit.two_qubit_count(), circuit.depth(), lcid, warnings,
                   outcomes, why_not)


_R2 = 1 / math.sqrt(2)
_ONE_QUBIT: Dict[str, Callable[..., Sequence[complex]]] = {  # (u00, u01, u10, u11)
    "h": lambda: (_R2, _R2, _R2, -_R2), "x": lambda: (0, 1, 1, 0), "y": lambda: (0, -1j, 1j, 0),
    "z": lambda: (1, 0, 0, -1), "s": lambda: (1, 0, 0, 1j), "t": lambda: (1, 0, 0, cmath.exp(0.25j * math.pi)),
    "sx": lambda: (0.5 + 0.5j, 0.5 - 0.5j, 0.5 - 0.5j, 0.5 + 0.5j),
    "rx": lambda a: (math.cos(a / 2), -1j * math.sin(a / 2), -1j * math.sin(a / 2), math.cos(a / 2)),
    "ry": lambda a: (math.cos(a / 2), -math.sin(a / 2), math.sin(a / 2), math.cos(a / 2)),
    "rz": lambda a: (cmath.exp(-0.5j * a), 0, 0, cmath.exp(0.5j * a)),
}


def simulate(circuit: Any) -> Tuple[Optional[Dict[str, float]], str]:
    """``({bits: probability}, "")`` without noise, or ``(None, why not)``. Bits read as ``dnalang run`` prints them."""
    n = circuit.n_qubits
    if n > MAX_QUBITS:
        return None, f"{n} qubits is more than the {MAX_QUBITS} OSIRIS simulates exactly"
    state: List[complex] = [0j] * (1 << n)
    state[0] = 1 + 0j
    reads: Dict[int, int] = {}  # classical bit -> qubit
    for op in circuit.ops:
        if op.name in ("barrier", "delay"):
            continue
        if any(q in reads.values() for q in op.qubits):
            return None, "it uses a qubit again after measuring it"
        if op.name == "measure":
            reads[op.cbit] = op.qubits[0]
        elif op.name in _ONE_QUBIT:
            u00, u01, u10, u11 = _ONE_QUBIT[op.name](*op.params)
            bit = 1 << op.qubits[0]
            for i in range(len(state)):
                if not i & bit:
                    a, b = state[i], state[i | bit]
                    state[i], state[i | bit] = u00 * a + u01 * b, u10 * a + u11 * b
        elif op.name in ("cx", "cz", "swap", "rzz"):
            p, q = 1 << op.qubits[0], 1 << op.qubits[1]
            for i in range(len(state)):
                if op.name == "cx" and i & p and not i & q:
                    state[i], state[i | q] = state[i | q], state[i]
                elif op.name == "cz" and i & p and i & q:
                    state[i] = -state[i]
                elif op.name == "swap" and i & p and not i & q:
                    j = (i & ~p) | q
                    state[i], state[j] = state[j], state[i]
                elif op.name == "rzz":
                    state[i] *= cmath.exp((-0.5j if bool(i & p) == bool(i & q) else 0.5j) * op.params[0])
        else:
            return None, f"OSIRIS cannot simulate the gate {op.name}"
    if not reads:
        return None, "it measures nothing"
    table: Dict[str, float] = {}
    for i, amplitude in enumerate(state):
        p = abs(amplitude) ** 2
        if p > 1e-12:
            bits = "".join("1" if c in reads and i >> reads[c] & 1 else "0" for c in reversed(range(circuit.n_cbits)))
            table[bits] = table.get(bits, 0.0) + p
    return table, ""


def distance(a: Dict[str, float], b: Dict[str, float]) -> float:
    """Total variation distance: 0 for the same table, 1 for tables with nothing in common."""
    return sum(abs(a.get(k, 0.0) - b.get(k, 0.0)) for k in set(a) | set(b)) / 2


def parse_repair(text: str) -> Tuple[str, str]:
    """``(source, sentence)`` from a model's reply. Raises ValueError."""
    got = json.loads(text)
    if not isinstance(got, dict) or not isinstance(got.get("source"), str) or not got["source"].strip():
        raise ValueError("no source")
    return got["source"].strip(), str(got.get("say") or "").strip()


# ---------------------------------------------------------------- from a design to DNA-Lang


@dataclass(frozen=True)
class Design:
    qubits: int
    steps: Tuple[Tuple[str, Tuple[int, ...], str], ...]
    expect: Dict[str, float]  # bits as ``dnalang run`` prints them: qubit 0 last


def parse_design(text: str, request: str = "") -> Design:
    """A model's reply. Raises ValueError when it is not a design at all.

    Models are asked for results qubit 0 first. One copied from the request is already as OSIRIS prints it, qubit 0 last."""
    got = json.loads(text)
    if not isinstance(got, dict) or not isinstance(got.get("steps"), list):
        raise ValueError("no steps")
    steps = []
    for step in got["steps"]:
        on = step.get("on") if isinstance(step, dict) else None
        if not isinstance(on, list) or not all(type(q) is int and 0 <= q < MAX_QUBITS for q in on):
            raise ValueError("a step names no qubits")
        steps.append((str(step.get("op", "")), tuple(on), str(step.get("value") or "").strip()))
    asked = got.get("qubits") if type(got.get("qubits")) is int else 1
    qubits = max([min(asked, MAX_QUBITS)] + [q + 1 for _op, on, _v in steps for q in on])
    expect: Dict[str, float] = {}
    rows = [r for r in got.get("expect") or [] if isinstance(r, dict)]
    printed = set(re.findall(r"\b[01]+\b", request))
    turn = 1 if rows and all(r.get("bits") in printed for r in rows) else -1
    for row in rows:
        bits = row.get("bits")
        if isinstance(bits, str) and re.fullmatch(r"[01]+", bits) and len(bits) == qubits and \
                isinstance(row.get("p"), (int, float)) and 0 < row["p"] <= 100:
            expect[bits[::turn]] = expect.get(bits[::turn], 0.0) + float(row["p"])
    total = sum(expect.values())
    return Design(qubits, tuple(steps), {k: v / total for k, v in expect.items()} if total else {})


def _angle(text: str) -> str:
    value = re.sub(r"(\d)\s*(?=pi)", r"\1*", text.lower().replace("\u03c0", "pi").replace("()", ""))
    if not value or len(value) > 24 or not re.fullmatch(r"(?:pi|[\d.+\-*/() ])+", value):
        raise Rejected(f"'{text}' is not an angle; write one like pi/2")
    return value.replace("pi", "pi()")


def _number(text: str, low: float, high: float, what: str) -> float:
    m = re.fullmatch(r"\s*(\d*\.?\d+)\s*(%|us)?\s*", text)
    value = float(m.group(1)) / (100 if m.group(2) == "%" else 1) if m else -1.0
    if not low <= value <= high:
        raise Rejected(f"'{text}' is not {what}")
    return value


def _body(op: str, on: Sequence[int], value: str) -> List[str]:
    q = [f"q{i}" for i in on]
    if len(set(on)) != len(on):
        raise Rejected(f"{op} uses a qubit twice")
    if op in _PAIRS:
        if len(q) != 2:
            raise Rejected(f"{op} needs two qubits")
        return [f"{op} {q[0]}, {q[1]};"]
    if op in _GENES:
        if len(q) < (1 if op == "qft" else 2):
            raise Rejected(f"{op} needs more qubits")
        return _ghz_body(q) if op == "ghz" else _w_body(q) if op == "w" else _qft_body(q)
    if op in _PLAIN_OPS:
        return [f"{op} {x};" for x in q]
    if op in _TURNS:
        return [f"{op}({_angle(value)}) {x};" for x in q]
    if op == "chance":
        p = _number(value, 0, 1, "a probability from 0 to 1")
        return [f"ry({2 * math.asin(math.sqrt(p)):.12f}) {x};" for x in q]
    if op == "wait":
        return [f"wait({_number(value, 0, 1e6, 'a time in microseconds'):.6f}us) {x};" for x in q]
    if op in ("echo_x", "echo_y"):
        return [f"echo({op[-1].upper()}) {x};" for x in q]
    raise Rejected(f"there is no operation called '{op}'")


def express(design: Design, name: str) -> str:
    """The design in DNA-Lang, with every qubit measured. Raises Rejected."""
    return _write(name, design.qubits, [line for step in design.steps for line in _body(*step)])


def prepare(target: Dict[str, float], name: str) -> str:
    """DNA-Lang for a circuit whose results have exactly these probabilities, built qubit by qubit."""
    n = len(next(iter(target)))
    p = [target.get(format(i, f"0{n}b"), 0.0) for i in range(1 << n)]
    body: List[str] = []
    for k in reversed(range(n)):  # qubit k, given the qubits above it
        angles = []
        for high in range(1 << (n - 1 - k)):
            base = high << (k + 1)
            zero, one = sum(p[base:base + (1 << k)]), sum(p[base + (1 << k):base + (2 << k)])
            angles.append(2 * math.atan2(math.sqrt(one), math.sqrt(zero)) if zero + one > 0 else None)
        real = [a for a in angles if a is not None]
        filled = [a if a is not None else real[0] for a in angles]  # a case that cannot occur may turn by anything
        if all(abs(a - filled[0]) < 1e-12 for a in filled):
            body += [f"ry({filled[0]:.12f}) q{k};"] if abs(filled[0]) > 1e-12 else []
            continue
        size = len(filled)
        for i in range(size):  # a rotation chosen by the qubits above, in Gray-code order
            gray, after = i ^ (i >> 1), (i + 1) % size ^ ((i + 1) % size >> 1)
            turn = sum(a * (-1) ** bin(j & gray).count("1") for j, a in enumerate(filled)) / size
            if abs(turn) > 1e-12:
                body.append(f"ry({turn:.12f}) q{k};")
            body.append(f"cx q{k + (gray ^ after).bit_length()}, q{k};")
    return _write(name, n, body)


_NAMING_STOP = frozenset("""a an the of on in with for to from me my us please can could you i we want need and then that this is are it its
 make build write create give get generate prepare design draw show compile simulate run circuit circuits organism quantum which
 where reads read gives give using use qubit qubits dna lang dnalang one two three four five six seven eight nine ten""".split())


def name_for(request: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9]*", request) if w.lower() not in _NAMING_STOP][:3]
    return "".join(w[:1].upper() + w[1:] for w in words)[:40] or "Circuit"


# ---------------------------------------------------------------- the gene library


@dataclass(frozen=True)
class Known:
    kind: str
    source: str
    say: str


def _write(name: str, qubits: int, body: Sequence[str], measured: Optional[int] = None) -> str:
    ports = [f"q{i}" for i in range(qubits)]
    lines = [f"    {line}" for line in body]
    lines += [f"    cleave {p} -> c{i};" for i, p in enumerate(ports[:measured])]
    return "\n".join([f"organism {name} {{", f"  gene {name.lower()}() on {', '.join(ports)} {{"] + lines
                     + ["  }", f"  genome {{ {name.lower()}() @ [{', '.join(str(i) for i in range(qubits))}]; }}", "}"])


def _ghz_body(q: Sequence[str]) -> List[str]:
    return [f"h {q[0]};"] + [f"cx {a}, {b};" for a, b in zip(q, q[1:])]


def _w_body(q: Sequence[str]) -> List[str]:
    body, n = [f"x {q[0]};"], len(q)
    for i, (a, b) in enumerate(zip(q, q[1:])):  # keep 1/(n-i) of the weight on qubit i and pass the rest on
        angle = f"{2 * math.acos(math.sqrt(1 / (n - i))):.12f}"
        body += [f"ry({angle}/2) {b};", f"cx {a}, {b};", f"ry(-{angle}/2) {b};", f"cx {a}, {b};", f"cx {b}, {a};"]
    return body


def _qft_body(q: Sequence[str]) -> List[str]:
    body: List[str] = []
    for j in reversed(range(len(q))):
        body.append(f"h {q[j]};")
        for k in range(j):  # controlled phase pi/2^(j-k), up to a global phase
            angle = f"pi()/{2 ** (j - k + 1)}"
            body += [f"rz({angle}) {q[k]};", f"rz({angle}) {q[j]};", f"cx {q[k]}, {q[j]};", f"rz(-{angle}) {q[j]};",
                     f"cx {q[k]}, {q[j]};"]
    return body + [f"swap {q[i]}, {q[len(q) - 1 - i]};" for i in range(len(q) // 2)]


def _ports(n: int) -> List[str]:
    return [f"q{i}" for i in range(n)]


def _bell(n: int, bits: str) -> Known:
    return Known("bell", _write("Bell", 2, ["h q0;", "cx q0, q1;"]), "Two qubits that always read the same.")


def _ghz(n: int, bits: str) -> Known:
    return Known("ghz", _write(f"GHZ{n}", n, _ghz_body(_ports(n))),
                 f"{n} qubits that all read 0 or all read 1.")


def _w(n: int, bits: str) -> Known:
    return Known("w", _write(f"W{n}", n, _w_body(_ports(n))), f"Exactly one of {n} qubits reads 1, each equally likely.")


def _uniform(n: int, bits: str) -> Known:
    return Known("uniform", _write(f"Uniform{n}", n, [f"h q{i};" for i in range(n)]), "Every result is equally likely.")


def _qft(n: int, bits: str) -> Known:
    return Known("qft", _write(f"QFT{n}", n, _qft_body(_ports(n))),
                 f"The quantum Fourier transform on {n} qubits, starting from all zeros.")


def _bernstein(n: int, bits: str) -> Known:
    n = len(bits)
    body = [f"x q{n};"] + [f"h q{i};" for i in range(n + 1)]
    body += [f"cx q{i}, q{n};" for i, b in enumerate(reversed(bits)) if b == "1"] + [f"h q{i};" for i in range(n)]
    return Known("bernstein", _write("BernsteinVazirani", n + 1, body, n), f"Reads the hidden string {bits} in one query.")


def _ccz(a: str, b: str, c: str) -> List[str]:
    t, tdg = "rz(pi()/4)", "rz(-pi()/4)"
    return [f"cx {b}, {c};", f"{tdg} {c};", f"cx {a}, {c};", f"{t} {c};", f"cx {b}, {c};", f"{tdg} {c};", f"cx {a}, {c};",
            f"{t} {b};", f"{t} {c};", f"cx {a}, {b};", f"{t} {a};", f"{tdg} {b};", f"cx {a}, {b};"]


def _grover(n: int, bits: str) -> Known:
    n = len(bits)
    every = [f"q{i}" for i in range(n)]
    mark = ["cz q0, q1;"] if n == 2 else _ccz(*every)
    flip = [f"x q{i};" for i, b in enumerate(reversed(bits)) if b == "0"]
    body = [f"h {q};" for q in every]
    for _ in range(1 if n == 2 else 2):
        body += flip + mark + flip + [f"h {q};" for q in every] + [f"x {q};" for q in every] + mark
        body += [f"x {q};" for q in every] + [f"h {q};" for q in every]
    return Known("grover", _write("Grover", n, body), f"Searches {2 ** n} items for {bits}.")


def _hahn(n: int, bits: str) -> Known:
    t = bits or "4us"
    body = [x for i in range(n) for x in (f"h q{i};", f"wait({t}/2) q{i};", f"echo(X) q{i};", f"wait({t}/2) q{i};", f"h q{i};")]
    return Known("hahn", _write(f"HahnEcho{n}", n, body), f"A Hahn echo over {t}: one X pulse halfway. Without noise it reads all 0.")


def _ramsey(n: int, bits: str) -> Known:
    t = bits or "4us"
    body = [x for i in range(n) for x in (f"h q{i};", f"wait({t}) q{i};", f"h q{i};")]
    return Known("ramsey", _write(f"Ramsey{n}", n, body), f"A Ramsey sequence with a {t} wait. Without noise it reads all 0.")


def _xy4(n: int, bits: str) -> Known:
    """Staggered XY4x2, as in dnalang-core's examples/dd_staggered_xy4.dna: odd qubits half a slot later."""
    pulses = [f"echo({'XY'[i % 2]}) q;" for i in range(8)]
    even = ["wait(T/16) q;"] + [x for p in pulses for x in (p, "wait(T/8) q;")][:-1] + ["wait(T/16) q;"]
    odd = [x for p in pulses for x in ("wait(T/8) q;", p)]

    def gene(name: str, body: List[str]) -> List[str]:
        return [f"  gene {name}(T: duration) on q {{", "    h q;"] + [f"    {x}" for x in body] + ["    h q;", "    cleave q -> c;", "  }"]

    t = bits or "16us"
    use = [f"    {'xy4_odd' if i % 2 else 'xy4_even'}({t}) @ [{i}];" for i in range(n)]
    lines = [f"organism StaggeredXY4x{n} {{"] + gene("xy4_even", even) + (gene("xy4_odd", odd) if n > 1 else [])
    return Known("xy4", "\n".join(lines + ["  genome {"] + use + ["  }", "}"]),
                 f"Staggered XY4 decoupling over a {t} wait. Without noise every qubit reads 0, so loss of 0s on hardware "
                 "measures what decoupling failed to protect.")


# name pattern, builder, default size, smallest size, the bit string it needs (its allowed lengths; a builder that
# needs none is given the request's duration instead)
_LIBRARY: Tuple[Tuple[str, Callable[[int, str], Known], int, int, Tuple[int, ...]], ...] = (
    (r"bell(?:[- ](?:pair|state))?s?|epr(?:[- ]pair)?", _bell, 2, 2, ()),
    (r"ghz(?:[-_ ]?\d+)?", _ghz, 3, 2, ()),
    (r"w[- ]?states?", _w, 3, 2, ()),
    (r"(?:equal|uniform) superposition", _uniform, 2, 1, ()),
    (r"qft|quantum fourier transform", _qft, 3, 1, ()),
    (r"bernstein[- ]vazirani", _bernstein, 0, 0, tuple(range(1, MAX_LIBRARY_QUBITS))),
    (r"grover(?:'?s)?(?: search| algorithm)?", _grover, 0, 0, (2, 3)),
    (r"hahn[- ]echo(?: sequence)?", _hahn, 1, 1, ()),
    (r"ramsey(?: sequence| experiment)?", _ramsey, 1, 1, ()),
    (r"(?:staggered )?xy-?4(?:[x×]2)?(?: (?:dynamical )?decoupling| dd)?", _xy4, 4, 1, ()),
)
_NUMBERS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten twelve".split())}
_NUMBERS["twelve"] = 12
_SIZE = re.compile(r"\b(\d{1,2}|" + "|".join(_NUMBERS) + r")[- ]?(?:qubits?\b|q\b)|\bghz[-_ ]?(\d{1,2})\b|\bon (\d{1,2})\b(?! ?us)", re.I)
_TIME = re.compile(r"\b(\d+(?:\.\d+)?) ?(ns|us|ms|\u00b5s|microseconds?)(?![a-z])", re.I)
# A request made only of these words and one library name asks for exactly that circuit.
_PLAIN = frozenset("""a an the of on in with for to from me my us please can could you i we want need now it and then that this
 make build write create give generate prepare design draw show compile simulate run test check put do
 circuit circuits organism dna lang dnalang quantum state states pair program gene code source file qubit qubits q chain
 wait idle window long total over per each real device machine backend search searching algorithm hidden secret string marked item finding find using use simple basic new one""".split())


def _size(request: str) -> Optional[int]:
    m = _SIZE.search(request)
    if not m:
        return None
    word = next(g for g in m.groups() if g).lower()
    return _NUMBERS[word] if word in _NUMBERS else int(word)


def known(request: str, previous: str = "") -> Optional[Known]:
    """The library circuit ``request`` asks for, or None when it asks for anything the library does not hold exactly."""
    text = HARDWARE.sub(" ", _FILE.sub(" ", request))
    found = [row for row in _LIBRARY if re.search(rf"\b(?:{row[0]})\b", text, re.I)]
    if not found and previous and _size(text):  # "now make it 5 qubits"
        found = [row for row in _LIBRARY if row[1].__name__ == f"_{previous}"]
    if len(found) != 1:
        return None
    pattern, build, default, smallest, lengths = found[0]
    n = _size(text)
    m = re.search(r"\b[01]{2,}\b", text) if lengths else None
    t = None if lengths else _TIME.search(text)
    rest = re.sub(rf"\b(?:{pattern})\b", " ", _TIME.sub(" ", _SIZE.sub(" ", text)), flags=re.I)
    if m:
        rest = rest.replace(m.group(0), " ")
    if any(w not in _PLAIN for w in re.findall(r"[a-z0-9]+", rest.lower())):
        return None
    if lengths:
        return build(0, m.group(0)) if m and len(m.group(0)) in lengths else None
    size = default if n is None else n
    if not smallest <= size <= MAX_LIBRARY_QUBITS or (build is _bell and size != 2):
        return None
    unit = t.group(2).lower() if t else ""
    return build(size, f"{t.group(1)}{unit if unit in ('ns', 'ms') else 'us'}" if t else "")


# ---------------------------------------------------------------- what the request is about

_FILE = re.compile(r"(?<![\w/.~-])((?:~|\.{1,2})?[\w./-]*\w\.dna)\b")
_CIRCUIT = re.compile(
    r"\b(?:organisms?|dna[- ]?lang|qubits?|bell[- ](?:pair|state)|epr pair|ghz|w[- ]state|qft|quantum (?:fourier|circuit|coin|state|program)|"
    r"grover|bernstein[- ]vazirani|hadamard|superposition|entangle(?:d|ment)?|xy-?4|dynamical decoupling|hahn[- ]echo|ramsey)\b", re.I)
_MAKES = re.compile(r"\b(?:make|build|write|create|give|generate|prepare|design|draw|show|compile|simulate|run|need|want|add|change|put|entangle|"
                    r"synthesi[sz]e|turn|now|get)\b", re.I)
_ON_A_FILE = re.compile(r"\b(?:check|compile|verify|validate|lcid|explain|describe|simulate|run|test|show|what|fix|repair|debug|lint)\b", re.I)
_EXPLAINS = re.compile(r"^\s*(?:what|why|when|who|where|which|explain|is|are|does|do|did|was|were|tell me|roughly|"
                       r"how (?:many|much|does|is|are|long|often|fast)|(?:can|could|should|would|will) (?!you\b|we\b|i\b))\b", re.I)
_OTHER_WORK = re.compile(r"\b(?:commit|push|pull|merge|rebase|branch|git|pytest|tests?|suite|readme|docs?|paper|issue|pr)\b", re.I)
_REPAIR = re.compile(r"\b(?:fix|repair|debug)\b", re.I)
_RUNS = re.compile(r"\b(?:run|simulate|test)\b", re.I)
HARDWARE = re.compile(r"\b(?:ibm\w*|hardware|qpu|quantinuum|ionq|bluequbit|real (?:device|machine)|quantum computer)\b", re.I)


def wanted(request: str) -> bool:
    """Whether the operator wants a quantum circuit written, checked or run."""
    if _FILE.search(request):
        return bool(_ON_A_FILE.search(request)) and not re.search(r"\b(?:git|commit|delete|remove|rename|move|copy)\b", request, re.I)
    return bool(_CIRCUIT.search(request) and _MAKES.search(request)) and not _EXPLAINS.match(request) \
        and not _OTHER_WORK.search(request)


_STEPS = re.compile(r"\b(?:hadamard|pauli|gates?|rotat\w+|cnot|cx|cz|swap|flip\w*|then|phase|sequence|interferomet\w+|echo|ramsey|"
                    r"entangle\w*|bell|ghz|qft|fourier|decoupling|[xyzhst] (?:on|gate))\b", re.I)


_OUTCOME = re.compile(r"\b(?:reads?|measures?|odds|chances?|probabilit\w+|percent|half|quarters?|thirds?|equal(?:ly)?|often|time|coins?|"
                      r"random\w*|likely|never|always)\b|%", re.I)


def gives_outcome(request: str) -> bool:
    """Whether the request says what the circuit should read. If not, a model's guess at that proves nothing."""
    return bool(_OUTCOME.search(request))


_QUANTUM = re.compile(
    r"\b(?:quantum|qubits?|qiskit|entangle\w*|superposition|hadamard|toffoli|cnots?|cz gate|[xyzst] gates?|swap gate|bloch|ket|unitary|"
    r"pauli|clifford|grover|shor|qft|vqe|qaoa|chsh|bell (?:pair|state|inequality)|ghz|surface code|stabili[sz]er|logical qubit|"
    r"decoheren\w+|dephasing|decoupling|hahn echo|cpmg|xy-?4|t1|t2|eigen(?:value|state|vector)s?|density matrix|(?:pure|mixed) state|"
    r"hamiltonian|transpil\w+|randomi[sz]ed benchmarking|heron|dna[- ]?lang|organisms?|lcid)\b|\|[01+\-]+[>\u27e9]", re.I)


def about_quantum(request: str) -> bool:
    return bool(_QUANTUM.search(request))


def gives_steps(request: str) -> bool:
    """Whether the request says how the circuit works, not just what it should read."""
    return bool(_STEPS.search(request))


def wants_repair(request: str) -> bool:
    return bool(_REPAIR.search(request))


def wants_run(request: str) -> bool:
    return bool(_RUNS.search(request))


def file_in(text: str, cwd: Optional[str]) -> Optional[Path]:
    """The .dna file ``text`` names, if it is there."""
    m = _FILE.search(text)
    if not m:
        return None
    path = Path(os.path.expanduser(m.group(1)))
    if not path.is_absolute():
        if not cwd:
            return None
        path = Path(cwd) / path
    try:
        path = path.resolve()
        return path if path.suffix == ".dna" and path.is_file() and path.stat().st_size <= MAX_SOURCE else None
    except OSError:
        return None


def broken_file(command: str, cwd: Optional[str]) -> Optional[Path]:
    """The .dna file a ``dnalang`` command was given, if the compiler rejects it."""
    path = file_in(command, cwd) if re.match(r"\s*(?:\S*/)?dnalang\s", command) else None
    try:
        if path:
            check(path.read_text(encoding="utf-8", errors="replace"))
    except Rejected:
        return path
    except (Unavailable, OSError):
        pass
    return None


# ---------------------------------------------------------------- what the operator sees


def _chance(p: float) -> str:
    return f"{100 * p:.0f}%" if p >= 0.995 or abs(100 * p - round(100 * p)) < 0.05 else f"{100 * p:.1f}%"


def outcome_line(table: Dict[str, float], limit: int = 6) -> str:
    rows = sorted(table.items(), key=lambda kv: (-round(kv[1], 9), kv[0]))
    if len(rows) > limit and rows[0][1] - rows[-1][1] < 1e-9:
        return f"all {len(rows)} results equally likely, {_chance(rows[0][1])} each"
    line = ", ".join(f"{bits} {_chance(p)}" for bits, p in rows[:limit] if p >= 0.0005)
    return line + (f", and {len(rows) - limit} more" if len(rows) > limit else "")


def report(made: Checked, say: str = "", *, show_source: bool = True, hardware: bool = False) -> str:
    size = f"{made.qubits} qubit{'s' if made.qubits != 1 else ''}, {made.two_qubit} two-qubit gate{'s' if made.two_qubit != 1 else ''}"
    out = [f"**{made.name}**: {size}, depth {made.depth}." + (f" {say}" if say else "")]
    out.append(f"- Exact simulation, no noise: {outcome_line(made.outcomes)}" if made.outcomes is not None
               else f"- Not simulated: {made.why_not}.")
    out.append(f"- Compiler: accepted. LCID {made.lcid[:16]}")
    out += [f"- Warning: {w}" for w in made.warnings[:3]]
    if hardware:
        out.append("- OSIRIS does not submit to quantum hardware from the terminal. That needs your approval of the provider, "
                   "backend, shots and budget.")
    if show_source:
        out.append(f"```dna\n{made.source.strip()}\n```")
    return "\n".join(out)


def save(made: Checked) -> Path:
    """Keep the organism in OSIRIS's own directory, under a name that changes with its content."""
    home = Path(os.environ.get("OSIRIS_HOME") or os.path.join(os.path.expanduser("~"), ".osiris")) / "organisms"
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = made.source.strip() + "\n"
    slug = re.sub(r"[^a-z0-9]+", "-", made.name.lower()).strip("-")[:40] or "organism"
    path = home / f"{slug}-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:8]}.dna"
    if not path.exists():
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_bytes(text.encode("utf-8"))
        os.replace(tmp, path)
    return path


def shown_path(path: Path) -> str:
    home = os.path.expanduser("~")
    text = str(path)
    return "~" + text[len(home):] if text.startswith(home + os.sep) and shlex.quote(text) == text else shlex.quote(text)


def run_command(path: Path, find: Callable[[str], Optional[str]]) -> str:
    """The command that runs ``path`` in dnalang's simulator, or "" when dnalang has no program here."""
    program = "dnalang" if find("dnalang") else ""
    beside = Path(sys.executable).parent / "dnalang"
    if not program and beside.is_file():
        program = shown_path(beside)
    return f"{program} run {shown_path(path)} --shots 1024" if program else ""
