# DNA::}AI{::Lang 0.1 — language reference (dna-ir/0.1)

> Code-derived reference for `dna_lang.py` (repo root), the only
> implementation. Where this file and the code disagree, the code is right and
> this file has a bug. Updated 2026-12-07.
>
> Executable contracts:
> `tests/test_dna_ir_conformance.py` pins `SPEC_HASH` and the fixture content
> IDs. `tests/test_dna_lang_tooling.py` checks the rule catalog in §6 against
> the code, compiles every `dna` example in this file to the content ID it
> states, and covers the commands in §7. Cross-layer map:
> `osiris-assessment/proposals/DNA_IR_CORE_SPEC_2026-11-24.md` and
> `docs/dialects/DIALECT_MATRIX.md` (dialect E).
>
> This is a **document** language (organism definitions and metamorphosis
> proposals). It is not the dnalang-core genome/circuit grammar (dialect B),
> despite the shared `organism NAME {` opening.

## 1. Scope and non-goals (0.1)

Parse, check, canonicalize, hash. A compiled DNA-IR document's bytes **are**
the canonical bytes, so `sha256sum organism.dna.json` equals the content ID.

0.1 deliberately does **not**: execute anything, sign anything, touch the
network, resolve `dna:sha256:` references against an artifact store
(format-checked only), support imports, or grant authority. A document only
declares requests and requirements; trusted OSIRIS code decides what happens
to it. Stdlib only (runs on bare Termux).

Command line: §7. Python API: §8. Worked examples: §9. Common mistakes: §10.

## 2. Lexical rules

- **Source**: UTF-8 with LF line endings. A leading BOM is stripped and CRLF
  becomes LF; a bare CR is `DNA-E-TEXT`.
- **Comments**: `//` to the end of the line. There are no block comments:
  `/* */` belongs to dialect B and is `DNA-E-SYNTAX` here.
- **Identifiers** (keywords, field and block keys, the organism name, block
  names): ASCII `[A-Za-z_][A-Za-z0-9_.\-]*`, at most 128 characters
  (`DNA-E-LIMIT`). A non-ASCII letter outside a string is `DNA-E-SYNTAX`; put
  non-ASCII text in quotes. `true`, `false` and `null` are read as values, so
  they cannot name a `capability`, `evidence` or `metamorphosis` block.
- **Single-line strings** `"…"`: the escapes are `\"`, `\\`, `\/` and
  `\uXXXX`; any other escape is `DNA-E-SYNTAX`. The lexer also reads `\n` and
  `\t`, but the text rules then refuse the newline or tab they produce
  (`DNA-E-TEXT`, naming the escape): write multi-line text as a `"""` string,
  and tabs are never allowed. A `\uXXXX` escape must not be a surrogate
  (`DNA-E-TEXT`); 0.1 does not combine surrogate pairs, so write characters
  outside the Basic Multilingual Plane (emoji, for example) directly. A raw
  newline before the closing quote is an unterminated string (`DNA-E-SYNTAX`).
- **Multi-line strings** `"""…"""`: no escapes. The text is taken raw; then
  leading newlines and trailing whitespace are removed, the indentation common
  to all lines is removed (Python's `textwrap.dedent`), and each line's
  trailing whitespace is removed. The text cannot contain `"""`. Newlines are
  allowed only in free-text fields: `title`, `description`, `objective`,
  `success` items, `statement` and `rationale`.
- **Integers**: `-?(0|[1-9][0-9]*)`. Fractions, exponents and leading zeros
  are `DNA-E-TYPE`. `|n| ≤ 2^53−1 = 9007199254740991` (the largest integer
  every JCS/IEEE-754 consumer agrees on), else `DNA-E-LIMIT`. Compiled JSON is
  held to the same rule when it is parsed.
- **Booleans**: `true`, `false`. There is no `null` (`DNA-E-TYPE`): omit an
  optional field instead.
- **Text rules** (`DNA-E-TEXT`, every string): Unicode NFC, no bidirectional
  controls (CVE-2021-42574, Trojan Source), no C0 controls or DEL (newlines
  only as above), no surrogates, at most 8192 characters (`DNA-E-LIMIT`).
- **Limits** (`DNA-E-LIMIT`): source ≤ 256 KiB; compiled IR ≤ 1 MiB; list ≤
  256 items; block nesting ≤ 6; ≤ 64 named blocks of each kind. Lists do not
  nest (`DNA-E-TYPE`).

## 3. Grammar (EBNF)

```
document := "organism" NAME "{" entry* "}"
entry    := IDENT [NAME] "{" entry* "}"        // block (named if NAME present)
          | IDENT value                        // field: `key value` — no colon
value    := STRING | INT | "true" | "false" | "[" [scalar ("," scalar)* [","]] "]"
```

Fields and blocks may appear in any order. An unnamed block (`meta`,
`identity`, `intent`, `constraints`, `limits`, `mutation`, `verification`,
`promotion`) appears at most once; named blocks (`capability`, `evidence`,
`metamorphosis`) are keyed by their name, which must be unique per kind
(`DNA-E-DUP`). A trailing comma is allowed in a list.

## 4. Document schema (the pinned SPEC; `SPEC_HASH` guards it)

Envelope (all required; any other top-level key → `DNA-E-UNKNOWN`, reserved
words → `DNA-E-AUTHORITY` / `DNA-E-EXEC` / `DNA-E-IMPORT`):

| key | rule |
|---|---|
| `schema_version` | const `"dna-ir/0.1"` (else `DNA-E-VERSION`) |
| `kind` | const `"organism_definition"` |
| `name` | name |
| `spec_hash` | const `sha256:90be4b47595b1528139041e344e7ae00ab2991e63acf1893874fbeb41a1a7a34` |

Blocks:

- `meta` — `schema` const `"dna-lang/0.1"`, `title` str, `description` opt str.
- `identity` — `organism_id` URN (`urn:<nid>:<nss>`), `species` name,
  `generation` int [0, 2^53−1], `genome_ref` / `parent_genome_ref` opt ref.
- `intent` — `objective` str, `success` opt **SEQ** of str.
- `constraints` — `require`, `prohibit`: **SET** of name; `allowed_roots`: SET
  of path (min 1); `protected_paths`: opt SET of path. Path: workspace-relative
  POSIX, no leading `/` or `~`, no `\` or `:`, no empty/`.`/`..` segments,
  1–256 chars.
- `capability NAME {…}` — `class` enum {`read_only`, `proposal`, `execution`,
  `append_only`, `controlled_write`}; `authority` enum {`model_adapter`,
  `trusted_runtime`, `sandbox_only`, `operator_plus_runtime`}; opt
  `description`, `profile`; opt block `limits { wall_seconds [1,86400],
  memory_mb [1,65536], network "deny", native_execution "deny" }`.
- `evidence NAME {…}` — `kind` enum {`verified_observation`, `hypothesis`,
  `failure_pattern`, `operator_preference`, `untrusted_reference`},
  `statement` str, `refs` SET of ref.
- `metamorphosis NAME {…}` — `parent` ref, `target_generation` int [1, 2^53−1],
  `objective` str, opt `rationale`; blocks `mutation { kind enum{source_patch,
  prompt_strategy, config}, patch_ref ref, allowed_paths SET of path min 1 }`,
  `verification { required_profiles SET of name min 1, reject_on opt SET }`,
  `promotion { require_operator_approval, require_sandbox_pass,
  require_base_hash_match, require_ledger_attestation }` — each `true`-only.

Field kinds: `ref` = `dna:sha256:[0-9a-f]{64}`; `urn`, `name`, `path`, `str`,
`int` with per-field min/max, `enum`, `const`, `true`, `SET(item)`
(unordered, duplicate-free, canonical = sorted by UTF-16BE code units),
`SEQ(item)` (ordered; source order is part of the content ID).

## 5. Canonical serialization and content ID

RFC 8785 (JCS) over the value domain {object, array, string, integer, bool} —
**floats are outside the domain and refused**, not approximated. Object keys
sorted by UTF-16 code units. `canonical_bytes(ir)` is UTF-8.
`content_id = "dna:sha256:" + sha256(canonical_bytes)`. The hash boundary is
the canonical serialization — not the source text, not the raw file bytes.
A valid but non-canonical JSON file has the same content ID but a different
file sha256; `load_any` reports this (`is_canonical=False`), and
`validate --require-canonical` turns it into a failure for CI.

`compile FILE -o OUT` and `compile FILE > OUT` write the same bytes: a
trailing newline is added only when stdout is a terminal.

`SPEC_HASH` is `"sha256:" + sha256` of the canonical bytes of
`{"ir": IR_VERSION, "lang": LANG_VERSION, "spec": SPEC}`. `dna_lang.py spec`
prints exactly those bytes, so `python3 dna_lang.py spec | sha256sum`
reproduces the hash without trusting the module's own arithmetic.

## 6. Validation layers and diagnostics

1. **Structural** (lex/parse/lower): syntax, block shapes, reserved words,
   duplicate field/block (`DNA-E-DUP`).
2. **Type/range** (`validate_ir`, also applied to compiled `.json`):
   field types, bounds, enums, ref/urn/name/path formats, canonical set order
   (`DNA-E-CANONICAL`), collection limits. Compiled JSON is parsed with
   duplicate-key rejection (`DNA-E-DUP`), float rejection (`DNA-E-TYPE`) and
   the integer limit (`DNA-E-LIMIT`).
3. **Semantic** (`_semantics`, only if 1–2 are clean): lineage
   (`parent_genome_ref` without `genome_ref`, self-parent, metamorphosis
   `parent` must equal `genome_ref`, `target_generation = generation + 1`),
   `require ∩ prohibit = ∅`, allowed-root vs protected-path scope, mutation
   paths inside allowed roots and outside protected paths, `execution`
   capability requires `limits` and non-`model_adapter` authority,
   `controlled_write` requires `operator_plus_runtime`,
   `verified_observation` requires non-empty `refs`.

A structural error stops at the first problem; the type/range layer reports
every problem it finds; the semantic layer runs only on a document with no
type/range problems.

Every diagnostic has a stable rule ID, a message, a JSON-pointer-style path
into the IR (`/identity/generation`), a source line and column when there is
one, and sometimes a hint. With `--json` they are objects with the keys
`rule`, `message`, `path`, `line`, `col` and `hint`. Rule IDs are never
renamed or reused. `python3 dna_lang.py explain RULE` prints one entry of this
catalog, which is `RULES` in the code:

| rule | layer | raised when |
|---|---|---|
| `DNA-E-SYNTAX` | structural | unexpected character (a non-ASCII letter outside quotes included), unterminated string, invalid escape, bare word where a value belongs, a field written as a block or the reverse, a `.json` file that is not JSON |
| `DNA-E-TEXT` | structural, type | bidi control, control character (any tab; a newline outside free text), surrogate, text not in NFC, bare CR, source not UTF-8 |
| `DNA-E-LIMIT` | structural, type | any size limit in §2, or an integer outside ±(2^53−1) |
| `DNA-E-TYPE` | structural, type | fraction, exponent or leading zero; `null`; nested list; wrong value type; boolean as integer; malformed URN or name; a value where a block belongs |
| `DNA-E-VERSION` | type | `schema_version`, `kind`, `spec_hash` or `meta.schema` differs from what this compiler implements |
| `DNA-E-UNKNOWN` | structural, type | a field, block or top-level key the spec does not define (the hint suggests the closest name) |
| `DNA-E-DUP` | structural, type | repeated field, unnamed block, named block, JSON key, or set entry |
| `DNA-E-NAME` | structural | a named block without a name, or an unnamed block with one |
| `DNA-E-MISSING` | type | required field or block absent, or a list shorter than its minimum |
| `DNA-E-RANGE` | type | integer outside the field's range |
| `DNA-E-ENUM` | type | value not in the field's enumeration (the hint suggests the closest one) |
| `DNA-E-REF` | type | reference not `dna:sha256:` + 64 lowercase hex digits |
| `DNA-E-PATH` | type | path not workspace-relative POSIX (§4) |
| `DNA-E-CANONICAL` | type | set-valued list out of canonical order in DNA-IR (hand-edited); with `--require-canonical`, `.json` bytes that are not the canonical encoding |
| `DNA-E-WEAKEN` | type | a promotion requirement that is not `true` |
| `DNA-E-AUTHORITY` | structural, type, semantic | an authority word (`grant`, `approve`, `sudo`, …) as a key; `execution` held by `model_adapter`; `controlled_write` without `operator_plus_runtime` |
| `DNA-E-EXEC` | structural, type | an execution or network word (`shell`, `exec`, `url`, `download`, …) as a key |
| `DNA-E-IMPORT` | structural, type | an import word (`import`, `include`, `use`, `require_file`, `extends`) as a key |
| `DNA-E-CYCLE` | semantic | `genome_ref` equals `parent_genome_ref` |
| `DNA-E-LINEAGE` | semantic | `parent_genome_ref` without `genome_ref`; a metamorphosis without `genome_ref`, with another `parent`, or with `target_generation` ≠ `generation + 1` |
| `DNA-E-CONFLICT` | semantic | a name both required and prohibited |
| `DNA-E-SCOPE` | semantic | allowed root inside a protected path; mutation path outside every allowed root or overlapping a protected path |
| `DNA-E-UNBOUNDED` | semantic | `execution` capability without a `limits` block |
| `DNA-E-EVIDENCE` | semantic | `verified_observation` with no `refs` |
| `DNA-E-SOURCE` | tooling | `decompile` only: valid DNA-IR with no exact `.dna` form (multi-line text with a leading newline, trailing whitespace, a shared indent or `"""`; a named block called `true`, `false` or `null`; source over 256 KiB) |

## 7. Command line

`python3 dna_lang.py COMMAND …`, where FILE is `.dna` source, or compiled
DNA-IR when its name ends in `.json`:

| command | does |
|---|---|
| `validate FILE [--json] [--require-canonical]` | checks the file; `--require-canonical` also fails a `.json` file whose bytes are not canonical |
| `compile FILE [-o OUT] [--json]` | writes canonical DNA-IR to stdout, or atomically to OUT |
| `hash FILE [--json]` | prints the content ID |
| `inspect FILE [--json]` | summarizes the organism: requests, evidence, proposals |
| `decompile FILE [-o OUT] [--json]` | prints canonical `.dna` source for the document |
| `diff OLD NEW [--json]` | lists what changed between two documents, field by field |
| `explain [RULE] [--json]` | lists the rules in §6, or describes one (`DNA-E-SCOPE` or just `scope`) |
| `spec [--json]` | prints the bytes `SPEC_HASH` covers (§5) |

Exit codes: 0 valid; 1 invalid (diagnostics on stderr, or on stdout with
`--json`); 2 usage or I/O error, including an unknown rule for `explain`.
`diff` exits 0 whenever both documents are valid, whether or not they differ;
`--json` output says `"identical": true` when the content IDs are equal.

**decompile** writes a header comment with the content ID, the blocks in the
order §4 lists them, fields in spec order, named blocks sorted by name,
two-space indentation, lists on one line unless the line would pass 88
columns, and multi-line text as `"""` strings. Comments are not kept: DNA-IR
has none. Run on a `.dna` file, it is a formatter: the output compiles to the
same content ID, and decompiling that output gives the same text again. It
checks the round trip itself before printing anything, and refuses valid
DNA-IR that has no exact source form with `DNA-E-SOURCE`.

**diff** prints `+` for an addition, `-` for a removal and `~` for a change,
each with its path. Set-valued lists are compared item by item; ordered lists
(`intent.success`) and scalars are compared whole; an added or removed named
block is one change.

A session with the second example from §9 (`bad.dna` is that file with
`target_generation 5` and a mutation path under `src/keys`; `maintainer2.dna`
adds `sandbox` to `require` and doubles `wall_seconds`):

```text
$ python3 dna_lang.py validate bad.dna
bad.dna:53:5: DNA-E-LINEAGE: target_generation must be 4 (current generation + 1) (at /metamorphoses/early_reject/target_generation)
bad.dna:59:7: DNA-E-SCOPE: 'src/keys/k.py' overlaps protected path ['src/keys'] (at /metamorphoses/early_reject/mutation/allowed_paths)
bad.dna: invalid (2 problem(s))

$ python3 dna_lang.py explain DNA-E-LINEAGE
DNA-E-LINEAGE: inconsistent lineage  (layer: semantic)
  parent_genome_ref without genome_ref, a metamorphosis without
  identity.genome_ref, a metamorphosis parent other than genome_ref, or a
  target_generation other than generation + 1.
  fix: A proposal derives from the organism's current genome and targets the
       next generation.

$ python3 dna_lang.py diff maintainer.dna maintainer2.dna
--- maintainer.dna  dna:sha256:9d27d36e41b08fd69b09ed1fbcd7f6c78696c90484a59282758803efd2ca8ad2
+++ maintainer2.dna  dna:sha256:395c258f656500397a7aec639350a697e220106ae79e7a80db032f1927a6a8d6
~ /capabilities/run_checks/limits/wall_seconds  300 -> 600
+ /constraints/require  "sandbox"
2 change(s)
```

## 8. Python API

`dna_lang.py` is one stdlib module. Everything that fails raises `Invalid`,
whose `diags` is a list of `Diag` (`rule`, `msg`, `path`, `pos`, `hint`,
`as_dict()`).

| name | does |
|---|---|
| `compile_source(text)` | `.dna` text → validated DNA-IR dict |
| `load_any(path)` | `.dna` or `.json` file → `(ir, is_canonical)`; `is_canonical` is `None` for `.dna` |
| `load_ir(data)` | compiled DNA-IR bytes → validated dict |
| `validate_ir(ir)` | checks a dict (layers 2–3), returns it unchanged |
| `canonicalize(v)`, `canonical_bytes(v)` | JCS text, and its UTF-8 bytes |
| `content_id(v)` | `"dna:sha256:" + sha256(canonical_bytes(v))` |
| `to_source(ir)` | canonical `.dna` text for valid DNA-IR (the `decompile` command) |
| `diff_ir(old, new)` | list of `{"op", "path", "old"/"new"}` changes; empty when the content IDs match |
| `explain(rule=None)` | catalog entries as dicts with a `rule` key; `KeyError` for an unknown rule |
| `summarize(ir)` | the dict `inspect --json` prints |
| `spec_document()`, `SPEC`, `SPEC_HASH` | the pinned spec and its hash (§5) |
| `RULES` | the catalog in §6 |
| `LANG_VERSION`, `IR_VERSION` | `"dna-lang/0.1"`, `"dna-ir/0.1"` |

```python
import dna_lang

with open("maintainer.dna", encoding="utf-8") as f:
    old = dna_lang.compile_source(f.read())
new, _ = dna_lang.load_any("maintainer2.dna")
print(dna_lang.content_id(new))
for change in dna_lang.diff_ir(old, new):
    print(change["op"], change["path"])   # change /capabilities/run_checks/limits/wall_seconds ...
try:
    dna_lang.compile_source('organism x { meta { title: "t" } }')
except dna_lang.Invalid as e:
    print([d.rule for d in e.diags])      # ['DNA-E-SYNTAX']
```

## 9. Worked examples

Both examples compile; the tests check the content ID in each first comment.
Every `dna:sha256:` reference in them is a synthetic digest: references are
format-checked only and resolve to nothing.

The smallest valid document:

```dna
// content id dna:sha256:ee932bd9d8f5241041a7125dae157afefa6b726aaa61dc3e31ebd4a4135e30b3
organism hello {
  meta {
    schema "dna-lang/0.1"
    title "Hello organism"
  }
  identity {
    organism_id "urn:osiris:organism:7c1d2e3f-0000-4000-8000-000000000001"
    species "example"
    generation 0
  }
  intent {
    objective "Show the smallest valid document"
  }
  constraints {
    require ["read_only"]
    prohibit []
    allowed_roots ["work"]
  }
}
```

A metamorphosis proposal. The organism is at generation 3 with genome
`1111…`; it asks for generation 4 by a source patch confined to two paths,
requests one sandboxed execution profile to check it, and records why as a
hypothesis rather than as verified evidence:

```dna
// content id dna:sha256:9d27d36e41b08fd69b09ed1fbcd7f6c78696c90484a59282758803efd2ca8ad2
organism parser_maintainer {
  meta {
    schema "dna-lang/0.1"
    title "Parser maintainer"
    description """
      Proposes reviewed changes to a parser.
      Every change is a request; OSIRIS decides.
      """
  }
  identity {
    organism_id "urn:osiris:organism:7c1d2e3f-0000-4000-8000-000000000002"
    species "maintainer"
    generation 3
    genome_ref "dna:sha256:1111111111111111111111111111111111111111111111111111111111111111"
    parent_genome_ref "dna:sha256:2222222222222222222222222222222222222222222222222222222222222222"
  }
  intent {
    objective "Reject unknown fields while parsing"
    success [
      "the unit_tests profile passes",
      "no protected path changes",
    ]
  }
  constraints {
    require ["read_only"]
    prohibit ["network"]
    allowed_roots ["src", "tests"]
    protected_paths ["src/keys"]
  }
  capability propose_patch {
    class "proposal"
    authority "model_adapter"
  }
  capability run_checks {
    class "execution"
    authority "sandbox_only"
    profile "unit_tests"
    limits {
      wall_seconds 300
      memory_mb 512
      network "deny"
      native_execution "deny"
    }
  }
  evidence late_rejection {
    kind "hypothesis"
    statement "Unknown fields are reported only after lowering"
    refs []
  }
  metamorphosis early_reject {
    parent "dna:sha256:1111111111111111111111111111111111111111111111111111111111111111"
    target_generation 4
    objective "Check field names while parsing"
    rationale "Earlier diagnostics carry better positions"
    mutation {
      kind "source_patch"
      patch_ref "dna:sha256:3333333333333333333333333333333333333333333333333333333333333333"
      allowed_paths ["src/parser.py", "tests/test_parser.py"]
    }
    verification {
      required_profiles ["unit_tests"]
      reject_on ["protected_path_change"]
    }
    promotion {
      require_operator_approval true
      require_sandbox_pass true
      require_base_hash_match true
      require_ledger_attestation true
    }
  }
}
```

## 10. Common mistakes

| you wrote | you get | write instead |
|---|---|---|
| `title: "x"` | `DNA-E-SYNTAX` | `title "x"` (no colon) |
| `/* note */` | `DNA-E-SYNTAX` | `// note` |
| `"line one\nline two"` | `DNA-E-TEXT` | a `"""` string |
| `generation 1.0` or `generation 01` | `DNA-E-TYPE` | `generation 1` |
| `description null` | `DNA-E-TYPE` | leave the field out |
| `species café` (unquoted) | `DNA-E-SYNTAX` | `species "cafe"` (names are ASCII) |
| `"\uD83D\uDE00"` (a surrogate pair) | `DNA-E-TEXT` | the character itself |
| `capability { … }` | `DNA-E-NAME` | `capability read_workspace { … }` |
| `require_sandbox_pass false` | `DNA-E-WEAKEN` | nothing: promotion gates are `true` only |
| a metamorphosis without `identity.genome_ref` | `DNA-E-LINEAGE` | declare the current genome; `parent` must equal it |
| `class "execution"` without `limits` | `DNA-E-UNBOUNDED` | add `limits { … }` |
| `kind "verified_observation"` with `refs []` | `DNA-E-EVIDENCE` | cite a ref, or use `kind "hypothesis"` |
| a hand-edited `.json` with an unsorted set | `DNA-E-CANONICAL` | edit the `.dna` source and recompile |

## 11. Trust boundary

Declarations are not execution. A declared capability is a request, not a
grant; an evidence label is not verification; a promotion requirement is not a
completed promotion; `promotion.*` gates cannot be switched off from inside a
document (`DNA-E-WEAKEN`). External authorization (grants, receipts, ledger
attestation) is enforced by OSIRIS governance outside this format.

## 12. Replay semantics

Replaying a document = loading its compiled JSON and re-deriving canonical
bytes. Exact artifact identity = content ID over canonical JCS bytes (no
timestamp/audit exclusions exist in dna-ir/0.1). Numeric outcome replay does
not exist at this layer (no floats); experiment-level tolerances must be
specified per experiment with units, scale and rounding, and are never
byte-identical evidence. Run-level records (`osiris-run/1`, dnalang-core
ledger) use a different canonicalization (sorted-key compact JSON, timestamps
inside the hash) — see the core spec §3.
