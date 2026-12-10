#!/usr/bin/env python3
"""
dna_lang.py -- DNA::}AI{::Lang v0.1: a declarative language for OSIRIS
organism definitions and metamorphosis (change) proposals, compiled to
canonical DNA-IR with a SHA-256 content ID.

    python3 dna_lang.py validate  FILE [--json] [--require-canonical]
    python3 dna_lang.py compile   FILE [-o OUT] [--json]
    python3 dna_lang.py hash      FILE [--json]
    python3 dna_lang.py inspect   FILE [--json]
    python3 dna_lang.py decompile FILE [-o OUT] [--json]
    python3 dna_lang.py diff      OLD NEW [--json]
    python3 dna_lang.py explain   [RULE] [--json]
    python3 dna_lang.py spec      [--json]

FILE is .dna source, or compiled DNA-IR if it ends in .json. Exit codes:
0 valid, 1 invalid (diagnostics printed), 2 usage or I/O error.

What 0.1 does: parse, check structure and semantics against a pinned spec,
canonicalize (RFC 8785 JCS over a JSON subset: objects, arrays, strings,
integers, booleans), and hash. The compiled file's bytes ARE the canonical
bytes, so `sha256sum organism.dna.json` equals the content ID (write the
file with `compile -o OUT`, or redirect stdout: the trailing newline is only
added when stdout is a terminal).

What 0.1 deliberately does not do: execute anything, sign anything, touch
the network, resolve dna:sha256 references against an artifact store (they
are format-checked only), support imports, or grant authority. A document
only declares requests and requirements. Trusted OSIRIS code decides what
happens to it. The language reference is docs/dnalang/DNA_LANG_SPEC.md.

Stdlib only, so it runs on bare Termux.
"""
import argparse
import difflib
import hashlib
import json
import os
import re
import sys
import textwrap
import unicodedata

LANG_VERSION = "dna-lang/0.1"
IR_VERSION = "dna-ir/0.1"

MAX_SOURCE_BYTES = 256 * 1024
MAX_IR_BYTES = 1024 * 1024
MAX_DEPTH = 6
MAX_LIST = 256
MAX_STRING = 8192
MAX_NAME = 128
MAX_COLLECTION = 64
MAX_INT = 2 ** 53 - 1  # largest integer every JCS/IEEE-754 consumer agrees on

NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*\Z")
REF_RE = re.compile(r"dna:sha256:[0-9a-f]{64}\Z")
URN_RE = re.compile(r"urn:[a-z0-9][a-z0-9-]{0,31}:[A-Za-z0-9()+,\-.:=@;$_!*'%/?#]+\Z")
# Trojan Source (CVE-2021-42574): bidi controls make text render differently
# from its bytes, so a reviewer could approve something other than what is hashed.
BIDI = set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f")

# Escapes the lexer recognizes only to say why the text rules refuse them.
_ESCAPE_HINTS = {
    "n": 'newlines need a """...""" string',
    "t": "tab characters are not allowed in DNA-Lang text",
    "u": "write the character itself; 0.1 does not combine \\u surrogate pairs",
}

# Keys that are never part of the language, rejected with a specific rule so
# the author learns why, not just "unknown field".
AUTHORITY_WORDS = {"grant", "grants", "trust", "trusted", "approve", "approved",
                   "approval", "signature", "signed", "sign", "authorize",
                   "authorized", "self_grant", "apply_now",
                   "apply_without_confirmation", "sudo", "root", "privileged"}
EXEC_WORDS = {"shell", "exec", "execute", "run", "command", "cmd", "script",
              "python", "eval", "native", "binary", "code", "payload", "http",
              "url", "fetch", "download", "upload", "socket", "network_allow"}
IMPORT_WORDS = {"import", "include", "use", "require_file", "extends"}


class Diag:
    """One diagnostic. rule is a stable ID listed in RULES below and in
    docs/dnalang/DNA_LANG_SPEC.md."""

    def __init__(self, rule, msg, path=(), pos=None, hint=None):
        self.rule, self.msg, self.path, self.pos, self.hint = rule, msg, tuple(path), pos, hint

    def as_dict(self):
        d = {"rule": self.rule, "message": self.msg, "path": "/" + "/".join(map(str, self.path))}
        if self.pos:
            d["line"], d["col"] = self.pos
        if self.hint:
            d["hint"] = self.hint
        return d

    def __str__(self):
        where = f"{self.pos[0]}:{self.pos[1]}: " if self.pos else ""
        s = f"{where}{self.rule}: {self.msg} (at {self.as_dict()['path']})"
        return s + (f"\n    hint: {self.hint}" if self.hint else "")


class Invalid(Exception):
    def __init__(self, diags):
        super().__init__("; ".join(str(d) for d in diags))
        self.diags = diags


# Every rule the compiler and its tools can emit. IDs are stable: a rule is
# never renamed or reused. `dna_lang.py explain` prints this table, and
# tests/test_dna_lang_tooling.py checks that the rules the code emits, this
# table and docs/dnalang/DNA_LANG_SPEC.md list the same IDs.
RULES = {
    "DNA-E-SYNTAX": dict(
        layers=["structural"], title="not DNA-Lang syntax",
        summary="An unexpected character (a non-ASCII letter outside quotes included), an "
                "unterminated string, an invalid escape, a bare word where a value belongs, a field "
                "written as a block or a block as a field, or a .json file that is not JSON.",
        fix="Follow the grammar: `key value` fields (no colon), `key [NAME] { ... }` blocks, and "
            "double-quoted strings for every text value."),
    "DNA-E-TEXT": dict(
        layers=["structural", "type"], title="text breaks the text rules",
        summary="A bidirectional control (Trojan Source); a control character (any tab, or a newline "
                "anywhere except free text written as a triple-quoted string); a surrogate; text that "
                "is not Unicode NFC; a bare carriage return; or a source file that is not UTF-8.",
        fix="Use a triple-quoted string for multi-line text, write non-ASCII characters directly "
            "rather than as surrogate escapes, remove tabs and bidi controls, and save the file as "
            "NFC-normalized UTF-8 with LF line endings."),
    "DNA-E-LIMIT": dict(
        layers=["structural", "type"], title="a size limit was exceeded",
        summary="Source over 256 KiB, DNA-IR over 1 MiB, text over 8192 characters, an identifier "
                "over 128 characters, a list over 256 items, nesting deeper than 6, more than 64 "
                "blocks of one kind, or an integer outside +/-(2^53-1).",
        fix="Shorten or split the content; integers must stay within +/-9007199254740991."),
    "DNA-E-TYPE": dict(
        layers=["structural", "type"], title="a value has the wrong type",
        summary="A fraction, exponent or leading zero; null; a nested list; a string where an "
                "integer belongs or the reverse; a boolean as an integer; a malformed URN or name; "
                "a value where a block belongs; or a non-integer number in DNA-IR.",
        fix="Use the type section 4 gives the field, and omit optional fields instead of writing "
            "null."),
    "DNA-E-VERSION": dict(
        layers=["type"], title="a version constant does not match",
        summary="schema_version, kind, spec_hash or meta.schema differs from what this compiler "
                "implements (dna-ir/0.1, organism_definition, the pinned spec hash, dna-lang/0.1).",
        fix="Write meta { schema \"dna-lang/0.1\" ... } and recompile the source with this "
            "compiler."),
    "DNA-E-UNKNOWN": dict(
        layers=["structural", "type"], title="unknown field, block or key",
        summary="A field, block or top-level key that the spec does not define.",
        fix="Fix the spelling (the diagnostic suggests the closest name) or remove it; 0.1 has no "
            "extension fields."),
    "DNA-E-DUP": dict(
        layers=["structural", "type"], title="something appears twice",
        summary="A repeated field, unnamed block, named block, JSON object key, or entry in a "
                "set-valued list.",
        fix="Keep one copy."),
    "DNA-E-NAME": dict(
        layers=["structural"], title="block name missing or not allowed",
        summary="A capability, evidence or metamorphosis block without a name, or any other block "
                "with one.",
        fix="Write `capability NAME { ... }` but `meta { ... }`."),
    "DNA-E-MISSING": dict(
        layers=["type"], title="a required field or block is missing",
        summary="A required field or block is absent, or a list has fewer items than its minimum.",
        fix="Add it; section 4 lists what each block requires."),
    "DNA-E-RANGE": dict(
        layers=["type"], title="an integer is out of range",
        summary="An integer outside the field's range, such as a negative generation or "
                "wall_seconds above 86400.",
        fix="Use a value inside the range section 4 gives."),
    "DNA-E-ENUM": dict(
        layers=["type"], title="not one of the allowed values",
        summary="A value that is not one of the field's enumerated values.",
        fix="Use one of the listed values; the diagnostic suggests the closest one."),
    "DNA-E-REF": dict(
        layers=["type"], title="malformed reference",
        summary="A reference that is not dna:sha256: followed by 64 lowercase hex digits.",
        fix="Use a content ID as printed by `dna_lang.py hash`."),
    "DNA-E-PATH": dict(
        layers=["type"], title="path is not workspace-relative POSIX",
        summary="A path that is empty or over 256 characters, starts with / or ~, contains \\ or :, "
                "or has an empty, . or .. segment.",
        fix="Write paths relative to the workspace root, such as src/module."),
    "DNA-E-CANONICAL": dict(
        layers=["type"], title="DNA-IR not in canonical form",
        summary="A set-valued list in DNA-IR that is not sorted, so the file was edited by hand; "
                "or, with validate --require-canonical, a .json file whose bytes are not the "
                "canonical encoding.",
        fix="Rewrite the file with `dna_lang.py compile -o`."),
    "DNA-E-WEAKEN": dict(
        layers=["type"], title="a promotion gate is not true",
        summary="A promotion requirement set to anything other than true.",
        fix="Promotion gates can only be true; a document cannot switch them off."),
    "DNA-E-AUTHORITY": dict(
        layers=["structural", "type", "semantic"], title="the document claims authority",
        summary="A reserved authority word (grant, approve, sudo and the like) used as a key, an "
                "execution capability held by model_adapter, or controlled_write without "
                "operator_plus_runtime authority.",
        fix="A document can only request: remove the key, or request an authority that policy "
            "outside the document can grant."),
    "DNA-E-EXEC": dict(
        layers=["structural", "type"], title="the document embeds execution",
        summary="A reserved execution or network word (shell, exec, url, download and the like) "
                "used as a key.",
        fix="Reference a fixed verification profile instead of embedding commands or URLs."),
    "DNA-E-IMPORT": dict(
        layers=["structural", "type"], title="imports are not supported",
        summary="A reserved import word (import, include, use, require_file, extends) used as a "
                "key.",
        fix="Refer to other artifacts by dna:sha256: content ID."),
    "DNA-E-CYCLE": dict(
        layers=["semantic"], title="a genome is its own parent",
        summary="identity.genome_ref equals identity.parent_genome_ref.",
        fix="Point parent_genome_ref at the previous generation's genome."),
    "DNA-E-LINEAGE": dict(
        layers=["semantic"], title="inconsistent lineage",
        summary="parent_genome_ref without genome_ref, a metamorphosis without identity.genome_ref, "
                "a metamorphosis parent other than genome_ref, or a target_generation other than "
                "generation + 1.",
        fix="A proposal derives from the organism's current genome and targets the next "
            "generation."),
    "DNA-E-CONFLICT": dict(
        layers=["semantic"], title="both required and prohibited",
        summary="The same name in both constraints.require and constraints.prohibit.",
        fix="Remove it from one of the two lists."),
    "DNA-E-SCOPE": dict(
        layers=["semantic"], title="path outside the allowed scope",
        summary="An allowed root inside a protected path, or a mutation path outside every allowed "
                "root or overlapping a protected path.",
        fix="Keep mutation paths inside allowed_roots and clear of protected_paths."),
    "DNA-E-UNBOUNDED": dict(
        layers=["semantic"], title="execution without limits",
        summary="An execution capability without a limits block.",
        fix="Add limits { wall_seconds N memory_mb N network \"deny\" native_execution "
            "\"deny\" }."),
    "DNA-E-EVIDENCE": dict(
        layers=["semantic"], title="verified observation without refs",
        summary="A verified_observation evidence block with no refs.",
        fix="Link at least one artifact by content ID, or declare the evidence as a hypothesis."),
    "DNA-E-SOURCE": dict(
        layers=["tooling"], title="no exact .dna source form",
        summary="decompile only: valid DNA-IR that .dna source cannot reproduce exactly "
                "(multi-line text with a leading newline, trailing whitespace, a shared indent or "
                "three double quotes; a named block called true, false or null; or source over "
                "256 KiB).",
        fix="Keep the compiled .json as the artifact; its content ID is unaffected."),
}


# ---------------------------------------------------------------- the spec
# Field types: (kind, options). Every field is required unless opt=True.

def F(kind, opt=False, **kw):
    return dict(kind=kind, opt=opt, **kw)


STR = F("str")
OPT_STR = F("str", opt=True)
REF = F("ref")
OPT_REF = F("ref", opt=True)


def SET(item, opt=False, min_items=0):
    """Unordered, duplicate-free list; canonical form is sorted."""
    return F("list", opt=opt, item=item, set=True, min=min_items)


def SEQ(item, opt=False, min_items=0):
    """Ordered list; source order is kept and is part of the content ID."""
    return F("list", opt=opt, item=item, set=False, min=min_items)


def ENUM(*values, opt=False):
    return F("enum", opt=opt, values=list(values))


TRUE = F("true")  # a requirement that exists only as `true`; it cannot be weakened

SPEC = {
    "meta": dict(named=False, fields={
        "schema": F("const", value=LANG_VERSION),
        "title": STR,
        "description": OPT_STR,
    }),
    "identity": dict(named=False, fields={
        "organism_id": F("urn"),
        "species": F("name"),
        "generation": F("int", min=0, max=MAX_INT),
        "genome_ref": OPT_REF,
        "parent_genome_ref": OPT_REF,
    }),
    "intent": dict(named=False, fields={
        "objective": STR,
        "success": SEQ(STR, opt=True),
    }),
    "constraints": dict(named=False, fields={
        "require": SET(F("name")),
        "prohibit": SET(F("name")),
        "allowed_roots": SET(F("path"), min_items=1),
        "protected_paths": SET(F("path"), opt=True),
    }),
    "capability": dict(named=True, ir_key="capabilities", fields={
        "class": ENUM("read_only", "proposal", "execution", "append_only", "controlled_write"),
        "authority": ENUM("model_adapter", "trusted_runtime", "sandbox_only", "operator_plus_runtime"),
        "description": OPT_STR,
        "profile": F("name", opt=True),
    }, blocks={
        "limits": dict(named=False, opt=True, fields={
            "wall_seconds": F("int", min=1, max=86400),
            "memory_mb": F("int", min=1, max=65536),
            "network": ENUM("deny"),
            "native_execution": ENUM("deny"),
        }),
    }),
    "evidence": dict(named=True, ir_key="evidence", fields={
        "kind": ENUM("verified_observation", "hypothesis", "failure_pattern",
                     "operator_preference", "untrusted_reference"),
        "statement": STR,
        "refs": SET(REF),
    }),
    "metamorphosis": dict(named=True, ir_key="metamorphoses", fields={
        "parent": REF,
        "target_generation": F("int", min=1, max=MAX_INT),
        "objective": STR,
        "rationale": OPT_STR,
    }, blocks={
        "mutation": dict(named=False, fields={
            "kind": ENUM("source_patch", "prompt_strategy", "config"),
            "patch_ref": REF,
            "allowed_paths": SET(F("path"), min_items=1),
        }),
        "verification": dict(named=False, fields={
            "required_profiles": SET(F("name"), min_items=1),
            "reject_on": SET(F("name"), opt=True),
        }),
        "promotion": dict(named=False, fields={
            "require_operator_approval": TRUE,
            "require_sandbox_pass": TRUE,
            "require_base_hash_match": TRUE,
            "require_ledger_attestation": TRUE,
        }),
    }),
}
TOP_UNNAMED = [k for k, v in SPEC.items() if not v["named"]]
TOP_NAMED = {k: v["ir_key"] for k, v in SPEC.items() if v["named"]}


# ------------------------------------------------------ canonical JSON (JCS)

def _jcs_str(s):
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif o < 0x20:
            out.append({8: "\\b", 9: "\\t", 10: "\\n", 12: "\\f", 13: "\\r"}.get(o, "\\u%04x" % o))
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def canonicalize(v):
    """RFC 8785 serialization for the DNA-IR value domain. Floats are not in
    the domain (JCS number formatting is the error-prone part and DNA-IR has
    no need for it), so they are refused rather than approximated."""
    if v is True:
        return "true"
    if v is False:
        return "false"
    if v is None:
        return "null"
    if isinstance(v, int):
        if abs(v) > MAX_INT:
            raise ValueError("integer outside the IEEE-754 exact range")
        return str(v)
    if isinstance(v, str):
        return _jcs_str(v)
    if isinstance(v, list):
        return "[" + ",".join(canonicalize(x) for x in v) + "]"
    if isinstance(v, dict):
        if not all(isinstance(k, str) for k in v):
            raise ValueError("object keys must be strings")
        # JCS orders keys by UTF-16 code units, not code points.
        keys = sorted(v, key=lambda k: k.encode("utf-16-be"))
        return "{" + ",".join(_jcs_str(k) + ":" + canonicalize(v[k]) for k in keys) + "}"
    raise ValueError(f"{type(v).__name__} is not in the DNA-IR value domain")


def canonical_bytes(v):
    return canonicalize(v).encode("utf-8")


def content_id(v):
    return "dna:sha256:" + hashlib.sha256(canonical_bytes(v)).hexdigest()


def spec_document():
    """The object SPEC_HASH covers: SPEC_HASH is "sha256:" + the SHA-256 of
    its canonical bytes. `dna_lang.py spec` prints exactly those bytes, so the
    hash can be checked without trusting this module."""
    return {"lang": LANG_VERSION, "ir": IR_VERSION, "spec": SPEC}


SPEC_HASH = "sha256:" + hashlib.sha256(canonical_bytes(spec_document())).hexdigest()


# ------------------------------------------------------------------- lexer

class Tok:
    __slots__ = ("kind", "val", "pos")

    def __init__(self, kind, val, pos):
        self.kind, self.val, self.pos = kind, val, pos


def _check_text(s, pos, path, multiline=False):
    if len(s) > MAX_STRING:
        raise Invalid([Diag("DNA-E-LIMIT", f"string longer than {MAX_STRING} characters", path, pos)])
    for ch in s:
        if ch in BIDI:
            raise Invalid([Diag("DNA-E-TEXT", f"bidirectional control U+{ord(ch):04X} in text", path, pos,
                                "these make text display differently from what is hashed")])
        if (ord(ch) < 0x20 and not (multiline and ch == "\n")) or ord(ch) == 0x7f:
            raise Invalid([Diag("DNA-E-TEXT", f"control character U+{ord(ch):04X} in text", path, pos)])
        if 0xD800 <= ord(ch) <= 0xDFFF:
            raise Invalid([Diag("DNA-E-TEXT", "unpaired surrogate in text", path, pos)])
    if not unicodedata.is_normalized("NFC", s):
        raise Invalid([Diag("DNA-E-TEXT", "text is not Unicode NFC-normalized", path, pos,
                            "visually identical text must hash identically; normalize to NFC")])


def lex(src):
    toks, i, line, col, n = [], 0, 1, 1, len(src)

    def adv(k):
        nonlocal i, line, col
        for ch in src[i:i + k]:
            if ch == "\n":
                line, col = line + 1, 1
            else:
                col += 1
        i += k

    while i < n:
        c, pos = src[i], (line, col)
        if c in " \t\n":
            adv(1)
        elif src.startswith("//", i):
            j = src.find("\n", i)
            adv((n if j < 0 else j) - i)
        elif c in "{}[],":
            toks.append(Tok(c, c, pos))
            adv(1)
        elif src.startswith('"""', i):
            j = src.find('"""', i + 3)
            if j < 0:
                raise Invalid([Diag("DNA-E-SYNTAX", "unterminated \"\"\" string", pos=pos)])
            raw = src[i + 3:j]
            text = textwrap.dedent(raw.lstrip("\n").rstrip())
            text = "\n".join(ln.rstrip() for ln in text.split("\n"))
            _check_text(text, pos, (), multiline=True)
            toks.append(Tok("str", text, pos))
            adv(j + 3 - i)
        elif c == '"':
            j, buf, escape_diag = i + 1, [], None
            while True:
                if j >= n or src[j] == "\n":
                    raise Invalid([Diag("DNA-E-SYNTAX", "unterminated string", pos=pos,
                                        hint='use """...""" for multi-line text')])
                ch = src[j]
                if ch == '"':
                    break
                if ch == "\\":
                    e = src[j + 1:j + 2]
                    simple = {'"': '"', "\\": "\\", "n": "\n", "t": "\t", "/": "/"}
                    if e in simple:
                        if e in _ESCAPE_HINTS and escape_diag is None:
                            escape_diag = Diag("DNA-E-TEXT", f"\\{e} escape in a single-line string",
                                               pos=pos, hint=_ESCAPE_HINTS[e])
                        buf.append(simple[e])
                        j += 2
                        continue
                    if e == "u" and re.fullmatch(r"[0-9A-Fa-f]{4}", src[j + 2:j + 6]):
                        cp = int(src[j + 2:j + 6], 16)
                        if 0xD800 <= cp <= 0xDFFF and escape_diag is None:
                            escape_diag = Diag("DNA-E-TEXT", f"surrogate escape \\u{src[j + 2:j + 6]}",
                                               pos=pos, hint=_ESCAPE_HINTS["u"])
                        buf.append(chr(cp))
                        j += 6
                        continue
                    raise Invalid([Diag("DNA-E-SYNTAX", f"invalid escape \\{e}", pos=pos)])
                buf.append(ch)
                j += 1
            text = "".join(buf)
            if escape_diag is not None and len(text) <= MAX_STRING:
                # _check_text would refuse this text under the same rule; this
                # message names the escape that put the character there.
                raise Invalid([escape_diag])
            _check_text(text, pos, ())
            toks.append(Tok("str", text, pos))
            adv(j + 1 - i)
        elif c == "-" or c.isdigit():
            m = re.compile(r"-?(0|[1-9][0-9]*)").match(src, i)
            if not m:
                raise Invalid([Diag("DNA-E-SYNTAX", "malformed integer", pos=pos)])
            end = m.end()
            if end < n and (src[end] in ".eE" or src[end].isdigit()):
                raise Invalid([Diag("DNA-E-TYPE", "only integers are allowed (no fractions, exponents "
                                    "or leading zeros)", pos=pos)])
            if len(m.group().lstrip("-")) > len(str(MAX_INT)):
                # More digits than MAX_INT is out of range already; checking
                # first keeps int() from hitting Python's digit limit and crashing.
                raise Invalid([Diag("DNA-E-LIMIT", "integer outside the IEEE-754 exact range", pos=pos)])
            val = int(m.group())
            if abs(val) > MAX_INT:
                raise Invalid([Diag("DNA-E-LIMIT", "integer outside the IEEE-754 exact range", pos=pos)])
            toks.append(Tok("int", val, pos))
            adv(end - i)
        elif "A" <= c <= "Z" or "a" <= c <= "z" or c == "_":
            m = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*").match(src, i)
            word = m.group()
            if len(word) > MAX_NAME:
                raise Invalid([Diag("DNA-E-LIMIT", f"identifier longer than {MAX_NAME}", pos=pos)])
            toks.append(Tok("ident", word, pos))
            adv(len(word))
        else:
            hint = ("identifiers are ASCII (letters, digits, _ . -); quote other text"
                    if c.isalpha() else None)
            raise Invalid([Diag("DNA-E-SYNTAX", f"unexpected character {c!r}", pos=pos, hint=hint)])
    toks.append(Tok("eof", None, (line, col)))
    return toks


# ------------------------------------------------------------------ parser
# document := "organism" NAME "{" entry* "}"
# entry    := IDENT [NAME] "{" entry* "}"  |  IDENT value
# value    := STRING | INT | true | false | "[" [scalar ("," scalar)* [","]] "]"

class Block:
    def __init__(self, kind, name, entries, pos):
        self.kind, self.name, self.entries, self.pos = kind, name, entries, pos


class Field:
    def __init__(self, key, value, pos):
        self.key, self.value, self.pos = key, value, pos


class Parser:
    def __init__(self, toks):
        self.t, self.i = toks, 0

    def peek(self, k=0):
        return self.t[min(self.i + k, len(self.t) - 1)]

    def take(self, kind, what):
        tok = self.peek()
        if tok.kind != kind:
            got = "end of file" if tok.kind == "eof" else repr(tok.val)
            raise Invalid([Diag("DNA-E-SYNTAX", f"expected {what}, got {got}", pos=tok.pos)])
        self.i += 1
        return tok

    def document(self):
        head = self.take("ident", "'organism'")
        if head.val != "organism":
            raise Invalid([Diag("DNA-E-SYNTAX", "a document must start with 'organism NAME {'", pos=head.pos)])
        name = self.take("ident", "organism name")
        self.take("{", "'{'")
        entries = self.entries(1)
        self.take("}", "'}'")
        self.take("eof", "end of file")
        return Block("organism", name.val, entries, head.pos)

    def entries(self, depth):
        if depth > MAX_DEPTH:
            raise Invalid([Diag("DNA-E-LIMIT", f"nesting deeper than {MAX_DEPTH}", pos=self.peek().pos)])
        out = []
        while self.peek().kind == "ident":
            key = self.take("ident", "field or block name")
            nxt, nxt2 = self.peek(), self.peek(1)
            if nxt.kind == "{" or (nxt.kind == "ident" and nxt2.kind == "{"
                                   and nxt.val not in ("true", "false", "null")):
                name = self.take("ident", "block name").val if nxt.kind == "ident" else None
                self.take("{", "'{'")
                body = self.entries(depth + 1)
                self.take("}", "'}'")
                out.append(Block(key.val, name, body, key.pos))
            else:
                out.append(Field(key.val, self.value(), key.pos))
        return out

    def scalar(self):
        tok = self.peek()
        if tok.kind in ("str", "int"):
            self.i += 1
            return tok.val
        if tok.kind == "ident" and tok.val in ("true", "false"):
            self.i += 1
            return tok.val == "true"
        if tok.kind == "ident" and tok.val == "null":
            raise Invalid([Diag("DNA-E-TYPE", "null is not a DNA-Lang value; omit optional fields instead",
                                pos=tok.pos)])
        if tok.kind == "ident":
            raise Invalid([Diag("DNA-E-SYNTAX", f"bare word {tok.val!r} where a value was expected",
                                pos=tok.pos, hint=f'quote it: "{tok.val}"')])
        if tok.kind == "[":
            raise Invalid([Diag("DNA-E-TYPE", "nested lists are not allowed", pos=tok.pos)])
        got = "end of file" if tok.kind == "eof" else repr(tok.val)
        raise Invalid([Diag("DNA-E-SYNTAX", f"expected a value, got {got}", pos=tok.pos)])

    def value(self):
        if self.peek().kind != "[":
            return self.scalar()
        start = self.take("[", "'['")
        items = []
        while self.peek().kind != "]":
            items.append(self.scalar())
            if len(items) > MAX_LIST:
                raise Invalid([Diag("DNA-E-LIMIT", f"list longer than {MAX_LIST}", pos=start.pos)])
            if self.peek().kind == ",":
                self.i += 1
            elif self.peek().kind != "]":
                self.take(",", "',' or ']'")
        self.take("]", "']'")
        return items


# ---------------------------------------------------------------- lowering
# AST -> IR-shaped dict, plus a path -> (line, col) map for diagnostics.
# Structural and semantic checking happens once, in validate_ir(), which is
# also what compiled .json input goes through.

def _refuse_word(key, path, pos):
    low = key.lower()
    if low in AUTHORITY_WORDS:
        return Diag("DNA-E-AUTHORITY", f"'{key}' would let the document claim authority",
                    path, pos, "a document can only request; policy outside the document grants")
    if low in EXEC_WORDS:
        return Diag("DNA-E-EXEC", f"'{key}' would embed execution or network access",
                    path, pos, "DNA-Lang is declarative; reference fixed verification profiles instead")
    if low in IMPORT_WORDS:
        return Diag("DNA-E-IMPORT", f"'{key}': imports are not supported in {LANG_VERSION}", path, pos)
    return None


def _lower(entries, spec, path, posmap, diags):
    out = {}
    fields, blocks = spec.get("fields", {}), spec.get("blocks", {})
    for e in entries:
        is_block = isinstance(e, Block)
        key = e.kind if is_block else e.key
        target = TOP_NAMED.get(key) if spec is ROOT_SPEC else None
        p = path + ((target, e.name) if target and is_block and e.name else (key,))
        posmap.setdefault(p, e.pos)
        bad = _refuse_word(key, p, e.pos)
        if bad:
            diags.append(bad)
            continue
        if is_block:
            sub = SPEC.get(key) if spec is ROOT_SPEC else blocks.get(key)
            if sub is None:
                if key in fields:
                    diags.append(Diag("DNA-E-SYNTAX", f"'{key}' is a field, not a block", p, e.pos))
                else:
                    diags.append(_unknown(key, fields, blocks, spec, p, e.pos))
                continue
            if sub["named"] and not e.name:
                diags.append(Diag("DNA-E-NAME", f"'{key}' blocks need a name: {key} NAME {{ ... }}", p, e.pos))
                continue
            if not sub["named"] and e.name:
                diags.append(Diag("DNA-E-NAME", f"'{key}' blocks take no name", p, e.pos))
                continue
            body = _lower(e.entries, sub, p, posmap, diags)
            if sub["named"]:
                coll = out.setdefault(sub["ir_key"], {})
                if e.name in coll:
                    diags.append(Diag("DNA-E-DUP", f"duplicate {key} '{e.name}'", p, e.pos))
                coll[e.name] = body
            elif key in out:
                diags.append(Diag("DNA-E-DUP", f"duplicate '{key}' block", p, e.pos))
            else:
                out[key] = body
        else:
            if key not in fields:
                if key in blocks or (spec is ROOT_SPEC and key in SPEC):
                    diags.append(Diag("DNA-E-SYNTAX", f"'{key}' is a block: {key} {{ ... }}", p, e.pos))
                else:
                    diags.append(_unknown(key, fields, blocks, spec, p, e.pos))
                continue
            if key in out:
                diags.append(Diag("DNA-E-DUP", f"duplicate field '{key}'", p, e.pos))
                continue
            v = e.value
            if isinstance(v, list) and fields[key].get("set") and \
                    all(isinstance(x, str) for x in v):
                v = sorted(v, key=lambda s: s.encode("utf-16-be"))
            out[key] = v
    return out


ROOT_SPEC = {"fields": {}, "blocks": {}}


def _unknown(key, fields, blocks, spec, path, pos):
    known = list(fields) + list(blocks) + (list(SPEC) if spec is ROOT_SPEC else [])
    close = difflib.get_close_matches(key, known, n=1)
    return Diag("DNA-E-UNKNOWN", f"unknown field or block '{key}'", path, pos,
                f"did you mean '{close[0]}'?" if close else f"allowed here: {', '.join(sorted(known))}")


def lower(doc):
    posmap, diags = {(): doc.pos}, []
    body = _lower(doc.entries, ROOT_SPEC, (), posmap, diags)
    if diags:
        raise Invalid(diags)
    ir = {"schema_version": IR_VERSION, "kind": "organism_definition",
          "name": doc.name, "spec_hash": SPEC_HASH}
    for k in TOP_UNNAMED:
        if k in body:
            ir[k] = body[k]
    for ir_key in TOP_NAMED.values():
        ir[ir_key] = body.get(ir_key, {})
    return ir, posmap


# -------------------------------------------------------------- validation

def _check_path(s):
    if not s or len(s) > 256:
        return "path must be 1-256 characters"
    if s.startswith(("/", "~")) or "\\" in s or ":" in s:
        return "paths are workspace-relative POSIX paths (no leading / or ~, no \\ or :)"
    for seg in s.split("/"):
        if seg in ("", ".", ".."):
            return "path segments may not be empty, '.' or '..'"
    return None


def _check_value(v, t, path, pos, diags):
    k = t["kind"]

    def bad(msg, rule="DNA-E-TYPE", hint=None):
        diags.append(Diag(rule, msg, path, pos(path), hint))

    if k == "list":
        if not isinstance(v, list):
            return bad("expected a list [ ... ]")
        if len(v) > MAX_LIST:
            return bad(f"list longer than {MAX_LIST}", "DNA-E-LIMIT")
        if len(v) < t["min"]:
            return bad(f"needs at least {t['min']} item(s)", "DNA-E-MISSING")
        for idx, x in enumerate(v):
            _check_value(x, t["item"], path + (idx,), lambda _p: pos(path), diags)
        if t["set"] and all(isinstance(x, str) for x in v):
            if len(set(v)) != len(v):
                dup = sorted({x for x in v if v.count(x) > 1})
                bad(f"duplicate entries {dup}", "DNA-E-DUP")
            elif v != sorted(v, key=lambda s: s.encode("utf-16-be")):
                bad("set-valued list is not in canonical (sorted) order", "DNA-E-CANONICAL",
                    "compiled DNA-IR must be emitted by the compiler, not hand-edited")
        return
    if k == "true":
        if v is not True:
            return bad("this requirement can only be `true`", "DNA-E-WEAKEN",
                       "promotion gates cannot be switched off from a document")
        return
    if k == "int":
        if not isinstance(v, int) or isinstance(v, bool):
            return bad("expected an integer")
        if not t["min"] <= v <= t["max"]:
            return bad(f"must be between {t['min']} and {t['max']}", "DNA-E-RANGE")
        return
    if not isinstance(v, str):
        return bad("expected a string" if k in ("str", "path") else f"expected a quoted {k}")
    try:
        _check_text(v, pos(path), path, multiline=(k == "str"))
    except Invalid as e:
        diags.extend(e.diags)
        return
    if k == "const" and v != t["value"]:
        bad(f"must be \"{t['value']}\"", "DNA-E-VERSION",
            f"this compiler implements {LANG_VERSION} only")
    elif k == "enum" and v not in t["values"]:
        close = difflib.get_close_matches(v, t["values"], n=1)
        bad(f"\"{v}\" is not one of {t['values']}", "DNA-E-ENUM",
            f"did you mean \"{close[0]}\"?" if close else None)
    elif k == "ref" and not REF_RE.match(v):
        bad("expected dna:sha256:<64 lowercase hex>", "DNA-E-REF")
    elif k == "urn" and not URN_RE.match(v):
        bad("expected a URN, e.g. urn:osiris:organism:<uuid>", "DNA-E-TYPE")
    elif k == "name" and not (NAME_RE.match(v) and len(v) <= MAX_NAME):
        bad("expected a name: letters, digits, _ . - (starting with a letter or _)", "DNA-E-TYPE")
    elif k == "path":
        err = _check_path(v)
        if err:
            bad(err, "DNA-E-PATH")


def _check_obj(obj, spec, path, pos, diags):
    if not isinstance(obj, dict):
        diags.append(Diag("DNA-E-TYPE", "expected a block/object", path, pos(path)))
        return
    fields, blocks = spec.get("fields", {}), spec.get("blocks", {})
    for key in obj:
        if key not in fields and key not in blocks:
            diags.append(_refuse_word(key, path + (key,), pos(path))
                         or _unknown(key, fields, blocks, spec, path + (key,), pos(path)))
    for key, t in fields.items():
        if key in obj:
            _check_value(obj[key], t, path + (key,), pos, diags)
        elif not t["opt"]:
            diags.append(Diag("DNA-E-MISSING", f"missing required field '{key}'", path, pos(path)))
    for key, sub in blocks.items():
        if key in obj:
            _check_obj(obj[key], sub, path + (key,), pos, diags)
        elif not sub.get("opt"):
            diags.append(Diag("DNA-E-MISSING", f"missing required block '{key}'", path, pos(path)))


def _under(p, root):
    return p == root or p.startswith(root + "/")


def _semantics(ir, pos, diags):
    def d(rule, msg, path, hint=None):
        diags.append(Diag(rule, msg, path, pos(path), hint))

    ident, cons = ir["identity"], ir["constraints"]
    genome, parent = ident.get("genome_ref"), ident.get("parent_genome_ref")
    if genome and genome == parent:
        d("DNA-E-CYCLE", "genome_ref equals parent_genome_ref (a genome cannot be its own parent)",
          ("identity", "parent_genome_ref"))
    if parent and not genome:
        d("DNA-E-LINEAGE", "parent_genome_ref given without genome_ref", ("identity",))

    both = sorted(set(cons["require"]) & set(cons["prohibit"]))
    if both:
        d("DNA-E-CONFLICT", f"both required and prohibited: {both}", ("constraints",))
    protected = cons.get("protected_paths", [])
    for root in cons["allowed_roots"]:
        for pp in protected:
            if _under(root, pp):
                d("DNA-E-SCOPE", f"allowed root '{root}' is inside protected path '{pp}'",
                  ("constraints", "allowed_roots"))

    for name, cap in ir["capabilities"].items():
        p = ("capabilities", name)
        if cap["class"] == "execution" and "limits" not in cap:
            d("DNA-E-UNBOUNDED", "execution capability without a limits block", p,
              "declare wall_seconds, memory_mb, network \"deny\", native_execution \"deny\"")
        if cap["class"] == "execution" and cap["authority"] == "model_adapter":
            d("DNA-E-AUTHORITY", "a model adapter cannot hold execution authority", p + ("authority",))
        if cap["class"] == "controlled_write" and cap["authority"] != "operator_plus_runtime":
            d("DNA-E-AUTHORITY", "controlled_write requires authority \"operator_plus_runtime\"",
              p + ("authority",))

    for name, ev in ir["evidence"].items():
        if ev["kind"] == "verified_observation" and not ev["refs"]:
            d("DNA-E-EVIDENCE", "verified_observation with no evidence refs", ("evidence", name, "refs"),
              "link at least one artifact hash, or declare it as a hypothesis")

    for name, mm in ir["metamorphoses"].items():
        p = ("metamorphoses", name)
        if not genome:
            d("DNA-E-LINEAGE", "a metamorphosis needs identity.genome_ref to derive from", p)
        elif mm["parent"] != genome:
            d("DNA-E-LINEAGE", "parent does not match identity.genome_ref", p + ("parent",),
              "a proposal must derive from the organism's current genome")
        if mm["target_generation"] != ident["generation"] + 1:
            d("DNA-E-LINEAGE", f"target_generation must be {ident['generation'] + 1} "
              f"(current generation + 1)", p + ("target_generation",))
        for path_ in mm["mutation"]["allowed_paths"]:
            where = p + ("mutation", "allowed_paths")
            if not any(_under(path_, r) for r in cons["allowed_roots"]):
                d("DNA-E-SCOPE", f"'{path_}' is outside every allowed root {cons['allowed_roots']}", where)
            hit = [pp for pp in protected if _under(path_, pp) or _under(pp, path_)]
            if hit:
                d("DNA-E-SCOPE", f"'{path_}' overlaps protected path {hit}", where)


def validate_ir(ir, posmap=None):
    """Raises Invalid with every diagnostic found, or returns ir unchanged."""
    posmap = posmap or {}

    def pos(path):
        while path not in posmap and path:
            path = path[:-1]
        return posmap.get(path)

    diags = []
    if not isinstance(ir, dict):
        raise Invalid([Diag("DNA-E-TYPE", "DNA-IR must be a JSON object")])
    top = {"schema_version", "kind", "name", "spec_hash", *TOP_UNNAMED, *TOP_NAMED.values()}
    for key in ir:
        if key not in top:
            diags.append(_refuse_word(key, (key,), None) or Diag("DNA-E-UNKNOWN", f"unknown top-level key '{key}'", (key,)))
    if ir.get("schema_version") != IR_VERSION:
        diags.append(Diag("DNA-E-VERSION", f"schema_version must be \"{IR_VERSION}\"", ("schema_version",)))
    if ir.get("kind") != "organism_definition":
        diags.append(Diag("DNA-E-VERSION", "kind must be \"organism_definition\"", ("kind",)))
    if ir.get("spec_hash") != SPEC_HASH:
        diags.append(Diag("DNA-E-VERSION", "spec_hash does not match this compiler's pinned spec",
                          ("spec_hash",), hint="recompile the source with this compiler"))
    name = ir.get("name")
    if not (isinstance(name, str) and NAME_RE.match(name) and len(name) <= MAX_NAME):
        diags.append(Diag("DNA-E-TYPE", "organism name must be a name", ("name",), pos(())))
    for k in TOP_UNNAMED:
        if k not in ir:
            diags.append(Diag("DNA-E-MISSING", f"missing required block '{k}'", (), pos(())))
        else:
            _check_obj(ir[k], SPEC[k], (k,), pos, diags)
    for kind, ir_key in TOP_NAMED.items():
        coll = ir.get(ir_key)
        if not isinstance(coll, dict):
            diags.append(Diag("DNA-E-TYPE", f"'{ir_key}' must be an object", (ir_key,)))
            continue
        if len(coll) > MAX_COLLECTION:
            diags.append(Diag("DNA-E-LIMIT", f"more than {MAX_COLLECTION} {kind} blocks", (ir_key,)))
        for nm, obj in coll.items():
            if not (NAME_RE.match(nm) and len(nm) <= MAX_NAME):
                diags.append(Diag("DNA-E-TYPE", f"bad {kind} name {nm!r}", (ir_key, nm), pos((ir_key, nm))))
            _check_obj(obj, SPEC[kind], (ir_key, nm), pos, diags)
    if not diags:
        _semantics(ir, pos, diags)
    if diags:
        raise Invalid(diags)
    return ir


# ------------------------------------------------------------ entry points

def compile_source(src):
    """.dna text -> validated DNA-IR dict. Raises Invalid."""
    if len(src.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise Invalid([Diag("DNA-E-LIMIT", f"source larger than {MAX_SOURCE_BYTES} bytes")])
    if src.startswith("\ufeff"):
        src = src[1:]
    src = src.replace("\r\n", "\n")
    if "\r" in src:
        raise Invalid([Diag("DNA-E-TEXT", "bare carriage return in source")])
    ir, posmap = lower(Parser(lex(src)).document())
    return validate_ir(ir, posmap)


def _no_dup_keys(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise Invalid([Diag("DNA-E-DUP", f"duplicate JSON key '{k}'")])
        out[k] = v
    return out


def _no_float(s):
    raise Invalid([Diag("DNA-E-TYPE", f"non-integer number {s} in DNA-IR")])


def _json_int(s):
    """parse_int hook: the .dna lexer's integer rule, applied to compiled JSON,
    so both inputs refuse the same integers with the same diagnostic. The
    length test comes first so int() never meets Python's digit limit."""
    if len(s.lstrip("-")) <= len(str(MAX_INT)):
        v = int(s)
        if abs(v) <= MAX_INT:
            return v
    raise Invalid([Diag("DNA-E-LIMIT", "integer outside the IEEE-754 exact range")])


def load_ir(data):
    """Compiled DNA-IR bytes -> validated dict. Raises Invalid."""
    if len(data) > MAX_IR_BYTES:
        raise Invalid([Diag("DNA-E-LIMIT", f"DNA-IR larger than {MAX_IR_BYTES} bytes")])
    try:
        ir = json.loads(data.decode("utf-8"), object_pairs_hook=_no_dup_keys,
                        parse_float=_no_float, parse_constant=_no_float, parse_int=_json_int)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as e:
        raise Invalid([Diag("DNA-E-SYNTAX", f"not valid JSON: {e}")])
    return validate_ir(ir)


def load_any(path):
    """Returns (ir, is_canonical_bytes). Raises Invalid or OSError."""
    with open(path, "rb") as f:
        data = f.read(max(MAX_IR_BYTES, MAX_SOURCE_BYTES) + 1)
    if path.endswith(".json"):
        ir = load_ir(data)
        return ir, data == canonical_bytes(ir)
    if len(data) > MAX_SOURCE_BYTES:
        # The read above stops early, so decoding could fail mid-character and
        # report DNA-E-TEXT for what is really a size problem.
        raise Invalid([Diag("DNA-E-LIMIT", f"source larger than {MAX_SOURCE_BYTES} bytes")])
    try:
        src = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Invalid([Diag("DNA-E-TEXT", "source is not valid UTF-8")])
    return compile_source(src), None


def summarize(ir):
    ident = ir["identity"]
    return {
        "content_id": content_id(ir),
        "name": ir["name"],
        "title": ir["meta"]["title"],
        "organism_id": ident["organism_id"],
        "generation": ident["generation"],
        "genome_ref": ident.get("genome_ref"),
        "objective": ir["intent"]["objective"],
        "requires": ir["constraints"]["require"],
        "prohibits": ir["constraints"]["prohibit"],
        "capabilities": {n: {"class": c["class"], "authority": c["authority"]}
                         for n, c in ir["capabilities"].items()},
        "evidence": {n: {"kind": e["kind"], "refs": len(e["refs"])} for n, e in ir["evidence"].items()},
        "metamorphoses": {n: {"target_generation": m["target_generation"],
                              "kind": m["mutation"]["kind"],
                              "allowed_paths": m["mutation"]["allowed_paths"],
                              "required_profiles": m["verification"]["required_profiles"]}
                          for n, m in ir["metamorphoses"].items()},
    }


def _print_inspect(s):
    print(f"{s['name']}  --  {s['title']}")
    print(f"  content id   {s['content_id']}")
    print(f"  organism     {s['organism_id']}  (generation {s['generation']})")
    print(f"  genome       {s['genome_ref'] or '(none declared)'}")
    print(f"  objective    {s['objective']}")
    print(f"  requires     {', '.join(s['requires']) or '-'}")
    print(f"  prohibits    {', '.join(s['prohibits']) or '-'}")
    print(f"  capabilities ({len(s['capabilities'])}) -- requested, not granted")
    for n, c in s["capabilities"].items():
        print(f"    {n:<28} {c['class']:<16} {c['authority']}")
    print(f"  evidence ({len(s['evidence'])})")
    for n, e in s["evidence"].items():
        print(f"    {n:<28} {e['kind']:<22} {e['refs']} ref(s)")
    print(f"  metamorphoses ({len(s['metamorphoses'])}) -- proposals, not changes")
    for n, m in s["metamorphoses"].items():
        print(f"    {n} -> generation {m['target_generation']} ({m['kind']})")
        print(f"      paths    {', '.join(m['allowed_paths'])}")
        print(f"      verify   {', '.join(m['required_profiles'])}")


# ------------------------------------------------------------------ tooling
# explain, decompile and diff. None of these change what a document means:
# they read validated DNA-IR and never touch SPEC or the canonicalizer.

def explain(rule=None):
    """RULES entries as a list of dicts with the rule id added: every rule
    sorted by id, or only the one named (DNA-E-SCOPE or just scope).
    Raises KeyError for a rule that does not exist."""
    if rule is None:
        return [dict(rule=r, **RULES[r]) for r in sorted(RULES)]
    key = rule.strip().upper()
    if not key.startswith("DNA-E-"):
        key = "DNA-E-" + key
    return [dict(rule=key, **RULES[key])]


_KEYWORD_NAMES = ("true", "false", "null")  # the parser reads these as values
_WRAP = 88  # one-line lists longer than this are written one item per line


def _source_problem(msg, path):
    return Invalid([Diag("DNA-E-SOURCE", msg, path,
                         hint="keep the compiled .json as the artifact; its content id is unaffected")])


def _render_str(v, ind, path):
    if "\n" not in v:
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    # A """ string is dedented, loses its leading newlines and trailing
    # whitespace, and cannot contain """. Text that would change on the way
    # back has no exact source form.
    lines = v.split("\n")
    if (v.startswith("\n") or v != v.rstrip() or any(ln != ln.rstrip() for ln in lines)
            or textwrap.dedent(v) != v or '"""' in v):
        raise _source_problem("multi-line text that a triple-quoted string cannot reproduce exactly "
                              "(leading newline, trailing whitespace, shared indent or three quotes)",
                              path)
    inner = ind + "  "
    return '"""\n' + "\n".join(inner + ln if ln else "" for ln in lines) + "\n" + inner + '"""'


def _render_scalar(v, ind, path):
    if v is True or v is False:
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    return _render_str(v, ind, path)


def _render_field(key, v, ind, path):
    if not isinstance(v, list):
        return [f"{ind}{key} {_render_scalar(v, ind, path)}"]
    items = [_render_scalar(x, ind + "  ", path + (i,)) for i, x in enumerate(v)]
    one_line = f"{ind}{key} [{', '.join(items)}]"
    if len(one_line) <= _WRAP and not any("\n" in x for x in items):
        return [one_line]
    return [f"{ind}{key} ["] + [f"{ind}  {x}," for x in items] + [f"{ind}]"]


def _render_block(head, obj, spec, ind, path):
    lines = [f"{ind}{head} {{"]
    for key in spec.get("fields", {}):
        if key in obj:
            lines += _render_field(key, obj[key], ind + "  ", path + (key,))
    for key, sub in spec.get("blocks", {}).items():
        if key in obj:
            lines += _render_block(key, obj[key], sub, ind + "  ", path + (key,))
    lines.append(f"{ind}}}")
    return lines


def to_source(ir):
    """Validated DNA-IR -> .dna source that compiles back to the same content
    ID; that round trip is checked before returning. Blocks and fields come
    out in spec order and named blocks sorted by name, so equal documents
    render identically. Comments are not kept: DNA-IR has none. Raises
    Invalid: the document's own diagnostics, or DNA-E-SOURCE for the rare
    valid DNA-IR that no .dna source reproduces exactly."""
    validate_ir(ir)
    cid = content_id(ir)
    out = [f"// decompiled from {cid}", f"organism {ir['name']} {{"]
    for kind, spec in SPEC.items():
        if not spec["named"]:
            out += _render_block(kind, ir[kind], spec, "  ", (kind,))
            continue
        coll = ir[spec["ir_key"]]
        for name in sorted(coll, key=lambda s: s.encode("utf-16-be")):
            if name in _KEYWORD_NAMES:
                raise _source_problem(f"{kind} block named {name!r}: the parser reads that word as a value",
                                      (spec["ir_key"], name))
            out += _render_block(f"{kind} {name}", coll[name], spec, "  ", (spec["ir_key"], name))
    out.append("}")
    text = "\n".join(out) + "\n"
    if len(text.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise _source_problem(f"the source form is larger than {MAX_SOURCE_BYTES} bytes", ())
    try:
        same = content_id(compile_source(text)) == cid
    except Invalid:
        same = False
    if not same:
        raise _source_problem("the rendered source does not reproduce the content id", ())
    return text


def _spec_at(path):
    """The field spec at an IR path (a tuple of keys), or None when the path
    does not end at a field."""
    found, rest = None, path[1:]
    node = SPEC[path[0]] if path[0] in TOP_UNNAMED else None
    kinds = {v: k for k, v in TOP_NAMED.items()}
    if path[0] in kinds and rest:
        node, rest = SPEC[kinds[path[0]]], rest[1:]
    for i, key in enumerate(rest):
        if node is None:
            break
        if i == len(rest) - 1:
            found = node.get("fields", {}).get(key)
        node = node.get("blocks", {}).get(key)
    return found


def _pointer(path):
    return "/" + "/".join(str(p) for p in path)


def _diff(a, b, path, out):
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b), key=lambda s: s.encode("utf-16-be")):
            sub = path + (key,)
            if key not in b:
                out.append({"op": "remove", "path": _pointer(sub), "old": a[key]})
            elif key not in a:
                out.append({"op": "add", "path": _pointer(sub), "new": b[key]})
            else:
                _diff(a[key], b[key], sub, out)
    elif a != b:
        spec = _spec_at(path) if path else None
        if isinstance(a, list) and isinstance(b, list) and spec is not None and spec.get("set"):
            out.extend({"op": "remove", "path": _pointer(path), "old": x} for x in a if x not in b)
            out.extend({"op": "add", "path": _pointer(path), "new": x} for x in b if x not in a)
        else:
            out.append({"op": "change", "path": _pointer(path), "old": a, "new": b})


def diff_ir(old, new):
    """What changed from old to new DNA-IR: a list of dicts with op ("add",
    "remove" or "change"), path (JSON-pointer style) and the old and/or new
    value. Set-valued lists are compared item by item, ordered lists and
    scalars whole; an empty list means the content IDs are equal. Both
    documents are validated first (raises Invalid)."""
    validate_ir(old)
    validate_ir(new)
    changes = []
    _diff(old, new, (), changes)
    return changes


def _brief(v):
    s = canonicalize(v)
    return s if len(s) <= 72 else s[:69] + "..."


# ------------------------------------------------------------- command line

def _report_invalid(file, e, as_json):
    if as_json:
        print(json.dumps({"ok": False, "file": file,
                          "diagnostics": [d.as_dict() for d in e.diags]}, indent=2))
    else:
        for d in e.diags:
            print(f"{file}:{d}", file=sys.stderr)
        print(f"{file}: invalid ({len(e.diags)} problem(s))", file=sys.stderr)
    return 1


def _write_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _write_stdout_bytes(data):
    # Exact bytes when redirected, so `compile x.dna > x.dna.json` gives a file
    # whose sha256 is the content id; a newline only for a terminal.
    sys.stdout.buffer.write(data + (b"\n" if sys.stdout.isatty() else b""))
    sys.stdout.buffer.flush()


def _cmd_explain(a):
    try:
        entries = explain(a.rule)
    except KeyError:
        print(f"dna: unknown rule {a.rule!r} (run `explain` with no rule to list them)", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(entries if a.rule is None else entries[0], indent=2))
    elif a.rule is None:
        for e in entries:
            print(f"{e['rule']:<17} {e['title']}")
    else:
        e = entries[0]
        print(f"{e['rule']}: {e['title']}  (layer: {', '.join(e['layers'])})")
        print(textwrap.fill(e["summary"], 76, initial_indent="  ", subsequent_indent="  "))
        print(textwrap.fill("fix: " + e["fix"], 76, initial_indent="  ", subsequent_indent="       "))
    return 0


def _cmd_spec(a):
    doc = spec_document()
    if a.json:
        print(json.dumps({"spec_hash": SPEC_HASH, "preimage": doc}, indent=2))
    else:
        _write_stdout_bytes(canonical_bytes(doc))
        print(SPEC_HASH, file=sys.stderr)
    return 0


def _cmd_diff(a):
    docs = []
    for f in (a.old, a.new):
        try:
            docs.append(load_any(f)[0])
        except OSError as e:
            print(f"dna: {e}", file=sys.stderr)
            return 2
        except Invalid as e:
            return _report_invalid(f, e, a.json)
    changes = diff_ir(docs[0], docs[1])
    ids = [content_id(d) for d in docs]
    if a.json:
        print(json.dumps({"ok": True, "identical": not changes,
                          "old": {"file": a.old, "content_id": ids[0]},
                          "new": {"file": a.new, "content_id": ids[1]},
                          "changes": changes}, indent=2, ensure_ascii=False))
        return 0
    print(f"--- {a.old}  {ids[0]}")
    print(f"+++ {a.new}  {ids[1]}")
    marks = {"add": "+", "remove": "-", "change": "~"}
    for c in changes:
        if c["op"] == "change":
            detail = f"{_brief(c['old'])} -> {_brief(c['new'])}"
        else:
            detail = _brief(c["old"] if c["op"] == "remove" else c["new"])
        print(f"{marks[c['op']]} {c['path']}  {detail}")
    print(f"{len(changes)} change(s)" if changes else "identical")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dna", description=f"DNA::}}AI{{::Lang {LANG_VERSION} compiler")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c, h in (("validate", "check a .dna or DNA-IR .json file"),
                 ("compile", "compile .dna to canonical DNA-IR"),
                 ("hash", "print the content ID"),
                 ("inspect", "summarize an organism"),
                 ("decompile", "render DNA-IR (or .dna) as canonical .dna source")):
        p = sub.add_parser(c, help=h)
        p.add_argument("file")
        p.add_argument("--json", action="store_true", help="machine-readable output")
        if c in ("compile", "decompile"):
            p.add_argument("-o", "--out", help="write the output here (default: stdout)")
        if c == "validate":
            p.add_argument("--require-canonical", action="store_true",
                           help="also fail a .json file whose bytes are not the canonical encoding")
    p = sub.add_parser("diff", help="compare two documents field by field")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p = sub.add_parser("explain", help="describe diagnostic rules")
    p.add_argument("rule", nargs="?", help="a rule such as DNA-E-SCOPE (default: list every rule)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p = sub.add_parser("spec", help="print the pinned spec that SPEC_HASH covers")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    a = ap.parse_args(argv)

    if a.cmd == "explain":
        return _cmd_explain(a)
    if a.cmd == "spec":
        return _cmd_spec(a)
    if a.cmd == "diff":
        return _cmd_diff(a)

    try:
        ir, canonical = load_any(a.file)
        source = to_source(ir) if a.cmd == "decompile" else None
    except OSError as e:
        print(f"dna: {e}", file=sys.stderr)
        return 2
    except Invalid as e:
        return _report_invalid(a.file, e, a.json)

    cid = content_id(ir)
    result = {"ok": True, "file": a.file, "content_id": cid}
    if canonical is not None:
        result["canonical_bytes"] = canonical
    if a.cmd == "validate" and a.require_canonical and canonical is False:
        return _report_invalid(a.file, Invalid([Diag(
            "DNA-E-CANONICAL", "file bytes are not the canonical encoding (its sha256 is not the "
            "content id)", hint="rewrite it with `dna_lang.py compile -o`")]), a.json)
    if a.cmd in ("compile", "decompile"):
        data = canonical_bytes(ir) if a.cmd == "compile" else source.encode("utf-8")
        if a.out:
            _write_atomic(a.out, data)
            result["out"] = a.out
        elif not a.json:
            if a.cmd == "compile":
                _write_stdout_bytes(data)
            else:
                sys.stdout.write(source)
                sys.stdout.flush()
            print(cid, file=sys.stderr)
            return 0
        elif a.cmd == "compile":
            result["ir"] = ir
        else:
            result["source"] = source
    if a.cmd == "inspect":
        result["summary"] = summarize(ir)
    if a.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif a.cmd == "hash":
        print(cid)
    elif a.cmd == "inspect":
        _print_inspect(result["summary"])
        if canonical is False:
            print("  note: file is valid but not byte-canonical; its sha256 differs from the content id")
    else:
        extra = ""
        if canonical is False:
            extra = " (valid, but bytes are not canonical: sha256 of the file differs from the id)"
        out = f" -> {a.out}" if a.cmd in ("compile", "decompile") and a.out else ""
        print(f"{a.file}: ok {cid}{extra}{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
