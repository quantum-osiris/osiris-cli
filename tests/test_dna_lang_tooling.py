"""DNA::}AI{::Lang 0.1 tooling: robustness, the rule catalog, and the
decompile / diff / explain / spec commands.

The pinned contract (SPEC_HASH, fixture content IDs) is
tests/test_dna_ir_conformance.py; nothing here changes what a document means.
These tests check that malformed input always yields a diagnostic instead of a
traceback, that every rule the compiler can emit is catalogued, triggered and
documented, that docs/dnalang/DNA_LANG_SPEC.md's examples compile to the
content IDs it states, and that the tools round-trip exactly.
"""

import ast
import copy
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

import dna_lang

REPO = Path(__file__).resolve().parents[1]
DNA_LANG = REPO / "dna_lang.py"
FIXTURES = Path(__file__).parent / "fixtures"
DOC = (REPO / "docs" / "dnalang" / "DNA_LANG_SPEC.md").read_text(encoding="utf-8")
MINIMAL_DNA = (FIXTURES / "dna_ir" / "minimal_organism.dna").read_text(encoding="utf-8")
DIALECT_E_FIXTURES = sorted((FIXTURES / "dna_ir").glob("*.dna")) + [
    FIXTURES / "dialects" / "dnalang_ir_organism.dna"]
COMMANDS = {"validate", "compile", "hash", "inspect", "decompile", "diff", "explain", "spec"}

# Synthetic digests: refs are format-checked only and resolve to nothing.
GENOME = "dna:sha256:" + "1" * 64
PATCH = "dna:sha256:" + "3" * 64

PROPOSAL_DNA = """organism proposer {
  meta {
    schema "dna-lang/0.1"
    title "Proposal used by the tooling tests"
  }
  identity {
    organism_id "urn:osiris:organism:00000000-0000-0000-0000-0000000000f1"
    species "test_species"
    generation 1
    genome_ref "GENOME"
  }
  intent {
    objective "Exercise metamorphosis rules"
  }
  constraints {
    require ["read_only"]
    prohibit []
    allowed_roots ["src", "tests"]
    protected_paths ["src/keys"]
  }
  metamorphosis tighten {
    parent "GENOME"
    target_generation 2
    objective "Propose one change"
    mutation {
      kind "source_patch"
      patch_ref "PATCH"
      allowed_paths ["src/parser.py"]
    }
    verification {
      required_profiles ["unit_tests"]
    }
    promotion {
      require_operator_approval true
      require_sandbox_pass true
      require_base_hash_match true
      require_ledger_attestation true
    }
  }
}
""".replace("GENOME", GENOME).replace("PATCH", PATCH)


def _rules(fn):
    """Run fn; return the set of diagnostic rule IDs (empty means accepted)."""
    try:
        fn()
    except dna_lang.Invalid as e:
        return {d.rule for d in e.diags}
    return set()


def _diags(fn):
    with pytest.raises(dna_lang.Invalid) as info:
        fn()
    return info.value.diags


def _with(old, new, text=MINIMAL_DNA):
    assert text.count(old) == 1, old
    return text.replace(old, new)


def _src(text):
    return lambda: dna_lang.compile_source(text)


def _minimal_ir():
    return dna_lang.compile_source(MINIMAL_DNA)


def _proposal_ir():
    return dna_lang.compile_source(PROPOSAL_DNA)


def _renamed_proposal(name):
    ir = _proposal_ir()
    ir["metamorphoses"][name] = ir["metamorphoses"].pop("tighten")
    return ir


def _validate_mutated(mutate, text=MINIMAL_DNA):
    ir = dna_lang.compile_source(text)
    mutate(ir)
    return lambda: dna_lang.validate_ir(ir)


def _cli(*args, cwd):
    return subprocess.run([sys.executable, str(DNA_LANG), *args], cwd=str(cwd),
                          capture_output=True, timeout=120)


def _title(value):
    return _with('title "Minimal conformance organism"', 'title "' + value + '"')


def _before_constraints(block):
    return _with("  constraints {", block + "\n  constraints {")


# ------------------------------------------------- inputs that used to crash

def test_non_ascii_letter_outside_quotes_is_a_syntax_diagnostic():
    text = _with('species "test_species"', 'species "test_species"\n    \u00e9 1')
    (d,) = _diags(_src(text))
    assert d.rule == "DNA-E-SYNTAX" and "ASCII" in d.hint
    assert d.pos == (text.splitlines().index("    \u00e9 1") + 1, 5)


def test_non_ascii_text_inside_quotes_stays_valid():
    title = "Caf\u00e9 \u4e2d\u6587 \U0001f9ec"
    assert dna_lang.compile_source(_title(title))["meta"]["title"] == title


@pytest.mark.parametrize("digits", [17, 5000])
def test_overlong_integer_in_source_is_a_limit_diagnostic(digits):
    assert _rules(_src(_with("generation 0", "generation " + "9" * digits))) == {"DNA-E-LIMIT"}


@pytest.mark.parametrize("literal", [b"9007199254740992", b"-9007199254740992",
                                     b"9" * 17, b"9" * 5000])
def test_out_of_range_integer_in_json_gets_the_source_rule(literal):
    raw = dna_lang.canonical_bytes(_minimal_ir()).replace(b'"generation":0', b'"generation":' + literal)
    assert _rules(lambda: dna_lang.load_ir(raw)) == {"DNA-E-LIMIT"}


def test_largest_exact_integer_still_loads_from_json():
    raw = dna_lang.canonical_bytes(_minimal_ir()).replace(
        b'"generation":0', b'"generation":' + str(dna_lang.MAX_INT).encode())
    assert dna_lang.load_ir(raw)["identity"]["generation"] == dna_lang.MAX_INT


def test_oversize_source_is_a_size_diagnostic_even_when_the_read_cuts_a_character(tmp_path):
    # 16 ASCII bytes, then 2-byte characters: the bounded read ends mid-character.
    big = tmp_path / "big.dna"
    big.write_bytes(b"organism x { // " + ("\u00e9" * 600000).encode("utf-8") + b"\n}\n")
    assert _rules(lambda: dna_lang.load_any(str(big))) == {"DNA-E-LIMIT"}


@pytest.mark.parametrize("escape, needle", [("\\n", "\\n escape"), ("\\t", "\\t escape"),
                                            ("\\ud83d\\ude00", "surrogate escape \\ud83d")])
def test_refused_escapes_name_the_escape(escape, needle):
    (d,) = _diags(_src(_title("a" + escape + "b")))
    assert d.rule == "DNA-E-TEXT" and needle in d.msg and d.hint


@pytest.mark.parametrize("escape, char", [('\\"', '"'), ("\\\\", "\\"), ("\\/", "/"),
                                          ("\\u00e9", "\u00e9")])
def test_accepted_escapes_are_unchanged(escape, char):
    assert dna_lang.compile_source(_title("a" + escape + "b"))["meta"]["title"] == "a" + char + "b"


def test_overlong_string_reports_its_length_before_its_escapes():
    assert _rules(_src(_title("x" * dna_lang.MAX_STRING + "\\n"))) == {"DNA-E-LIMIT"}


# ---------------------------------------------------------- the rule catalog

TRIGGERS = {
    "DNA-E-SYNTAX": _src("organism x {"),
    "DNA-E-TEXT": _src(_title("abc\u202edef")),
    "DNA-E-LIMIT": _src(_with("organism minimal {", "organism " + "m" * 129 + " {")),
    "DNA-E-TYPE": _src(_with("generation 0", "generation 0.5")),
    "DNA-E-VERSION": _src(_with('schema "dna-lang/0.1"', 'schema "dna-lang/0.2"')),
    "DNA-E-UNKNOWN": _src(_with('    title "Minimal', '    colour "red"\n    title "Minimal')),
    "DNA-E-DUP": _src(_with('species "test_species"', 'species "test_species"\n    species "other"')),
    "DNA-E-NAME": _src(_before_constraints(
        '  capability {\n    class "read_only"\n    authority "model_adapter"\n  }')),
    "DNA-E-MISSING": _src(_with('    title "Minimal conformance organism"\n', "")),
    "DNA-E-RANGE": _src(_with("generation 0", "generation -1")),
    "DNA-E-ENUM": _src(_before_constraints(
        '  capability c {\n    class "superuser"\n    authority "model_adapter"\n  }')),
    "DNA-E-REF": _src(_with("generation 0", 'generation 0\n    genome_ref "dna:sha256:XYZ"')),
    "DNA-E-PATH": _src(_with('allowed_roots ["work"]', 'allowed_roots ["/etc"]')),
    "DNA-E-CANONICAL": _validate_mutated(
        lambda ir: ir["constraints"].__setitem__("require", ["sandbox", "read_only"])),
    "DNA-E-WEAKEN": _src(_with("require_sandbox_pass true", "require_sandbox_pass false", PROPOSAL_DNA)),
    "DNA-E-AUTHORITY": _src(_with('    title "Minimal', '    grant "everything"\n    title "Minimal')),
    "DNA-E-EXEC": _src(_with('    title "Minimal', '    shell "make test"\n    title "Minimal')),
    "DNA-E-IMPORT": _src(_with('    title "Minimal', '    import "other.dna"\n    title "Minimal')),
    "DNA-E-CYCLE": _src(_with('genome_ref "' + GENOME + '"',
                              'genome_ref "' + GENOME + '"\n    parent_genome_ref "' + GENOME + '"',
                              PROPOSAL_DNA)),
    "DNA-E-LINEAGE": _src(_with("target_generation 2", "target_generation 3", PROPOSAL_DNA)),
    "DNA-E-CONFLICT": _src(_with("prohibit []", 'prohibit ["read_only"]')),
    "DNA-E-SCOPE": _src(_with('allowed_paths ["src/parser.py"]', 'allowed_paths ["docs/readme.md"]',
                              PROPOSAL_DNA)),
    "DNA-E-UNBOUNDED": _src(_before_constraints(
        '  capability run_checks {\n    class "execution"\n    authority "sandbox_only"\n  }')),
    "DNA-E-EVIDENCE": _src(_before_constraints(
        '  evidence seen {\n    kind "verified_observation"\n    statement "Seen once"\n    refs []\n  }')),
    "DNA-E-SOURCE": lambda: dna_lang.to_source(_renamed_proposal("true")),
}


def _emitted_rule_ids():
    """Every DNA-E-* string literal in dna_lang.py outside the RULES table."""
    tree = ast.parse(Path(dna_lang.__file__).read_text(encoding="utf-8"))
    in_table = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "RULES" for t in node.targets):
            in_table.update(id(n) for n in ast.walk(node))
    return {n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and re.fullmatch(r"DNA-E-[A-Z]+", n.value) and id(n) not in in_table}


def test_catalog_lists_exactly_the_rules_the_code_emits():
    assert _emitted_rule_ids() == set(dna_lang.RULES)


def test_every_rule_has_a_trigger():
    assert set(TRIGGERS) == set(dna_lang.RULES)


@pytest.mark.parametrize("rule", sorted(TRIGGERS))
def test_trigger_emits_exactly_its_rule(rule):
    assert _rules(TRIGGERS[rule]) == {rule}


@pytest.mark.parametrize("rule", sorted(dna_lang.RULES))
def test_catalog_entry_is_complete(rule):
    entry = dna_lang.RULES[rule]
    assert set(entry) == {"layers", "title", "summary", "fix"}
    assert entry["layers"] and set(entry["layers"]) <= {"structural", "type", "semantic", "tooling"}
    assert all(isinstance(entry[k], str) and entry[k].strip() for k in ("title", "summary", "fix"))


def test_explain_api():
    assert [e["rule"] for e in dna_lang.explain()] == sorted(dna_lang.RULES)
    (entry,) = dna_lang.explain("scope")
    assert entry["rule"] == "DNA-E-SCOPE" and entry["layers"] == ["semantic"]
    assert dna_lang.explain(" dna-e-scope ") == [entry]
    with pytest.raises(KeyError):
        dna_lang.explain("DNA-E-NOPE")


# -------------------------------------------------------------- the reference

def _doc_examples():
    return re.findall(r"```dna\n(.*?)```", DOC, re.S)


def test_reference_lists_every_rule_and_no_others():
    assert set(re.findall(r"^\| `(DNA-E-[A-Z]+)` \|", DOC, re.M)) == set(dna_lang.RULES)
    assert set(re.findall(r"DNA-E-[A-Z]+", DOC)) <= set(dna_lang.RULES)


def test_reference_has_worked_examples():
    assert len(_doc_examples()) >= 2


@pytest.mark.parametrize("index", range(len(_doc_examples())))
def test_reference_example_compiles_to_its_stated_id_and_round_trips(index):
    text = _doc_examples()[index]
    stated = re.search(r"content id (dna:sha256:[0-9a-f]{64})", text).group(1)
    ir = dna_lang.compile_source(text)
    assert dna_lang.content_id(ir) == stated
    assert dna_lang.compile_source(dna_lang.to_source(ir)) == ir


def test_reference_documents_every_command(tmp_path):
    usage = _cli("--help", cwd=tmp_path).stdout.decode()
    assert set(re.search(r"\{([a-z,]+)\}", usage).group(1).split(",")) == COMMANDS
    assert COMMANDS <= set(re.findall(r"^\| `([a-z]+)\b", DOC, re.M))


def test_spec_document_is_what_spec_hash_covers():
    digest = hashlib.sha256(dna_lang.canonical_bytes(dna_lang.spec_document())).hexdigest()
    assert "sha256:" + digest == dna_lang.SPEC_HASH


# ----------------------------------------------------------------- decompile

@pytest.mark.parametrize("path", DIALECT_E_FIXTURES, ids=lambda p: p.name)
def test_decompile_round_trips_every_dialect_e_fixture(path):
    ir = dna_lang.compile_source(path.read_text(encoding="utf-8"))
    src = dna_lang.to_source(ir)
    assert src.startswith("// decompiled from " + dna_lang.content_id(ir) + "\n")
    assert dna_lang.compile_source(src) == ir
    assert dna_lang.to_source(dna_lang.compile_source(src)) == src  # formatting is a fixed point


def test_decompile_keeps_multi_line_text_and_wraps_long_lists():
    ir = _proposal_ir()
    ir["meta"]["description"] = "First line.\n  Indented line.\n\nAfter a blank line."
    ir["intent"]["success"] = ["one\ntwo", "x" * 100, 'say "hi" \\ // not a comment']
    src = dna_lang.to_source(ir)
    assert '"""' in src and "    success [\n" in src
    assert dna_lang.compile_source(src) == ir


@pytest.mark.parametrize("description", ["\nleading newline", "  shared\n  indent",
                                         'three\n"""quotes', "trailing \nspace"])
def test_decompile_refuses_text_with_no_exact_source_form(description):
    ir = _proposal_ir()
    ir["meta"]["description"] = description
    dna_lang.validate_ir(ir)  # valid DNA-IR all the same
    assert _rules(lambda: dna_lang.to_source(ir)) == {"DNA-E-SOURCE"}


@pytest.mark.parametrize("name", ["true", "false", "null"])
def test_decompile_refuses_block_names_the_parser_reads_as_values(name):
    ir = _renamed_proposal(name)
    dna_lang.validate_ir(ir)
    assert _rules(lambda: dna_lang.to_source(ir)) == {"DNA-E-SOURCE"}


def test_decompile_reports_invalid_ir_with_its_own_rules():
    ir = _minimal_ir()
    ir["identity"]["generation"] = -1
    assert _rules(lambda: dna_lang.to_source(ir)) == {"DNA-E-RANGE"}


# ---------------------------------------------------------------------- diff

def test_diff_of_equal_documents_is_empty():
    assert dna_lang.diff_ir(_proposal_ir(), _proposal_ir()) == []


def test_diff_compares_sets_by_item_and_sequences_whole():
    old, new = _proposal_ir(), _proposal_ir()
    read_ws = {"class": "read_only", "authority": "model_adapter"}
    new["capabilities"]["read_ws"] = read_ws
    new["constraints"]["require"] = ["read_only", "sandbox"]
    new["constraints"]["protected_paths"] = []
    new["intent"]["success"] = ["tests pass"]
    new["metamorphoses"]["tighten"]["objective"] = "Propose two changes"
    assert dna_lang.diff_ir(old, new) == [
        {"op": "add", "path": "/capabilities/read_ws", "new": read_ws},
        {"op": "remove", "path": "/constraints/protected_paths", "old": "src/keys"},
        {"op": "add", "path": "/constraints/require", "new": "sandbox"},
        {"op": "add", "path": "/intent/success", "new": ["tests pass"]},
        {"op": "change", "path": "/metamorphoses/tighten/objective",
         "old": "Propose one change", "new": "Propose two changes"},
    ]
    reordered = copy.deepcopy(new)
    reordered["intent"]["success"] = ["tests pass", "review passes"]
    new["intent"]["success"] = ["review passes", "tests pass"]
    assert dna_lang.diff_ir(new, reordered) == [
        {"op": "change", "path": "/intent/success",
         "old": ["review passes", "tests pass"], "new": ["tests pass", "review passes"]}]


def test_diff_validates_both_documents():
    bad = _minimal_ir()
    bad["identity"]["generation"] = -1
    assert _rules(lambda: dna_lang.diff_ir(_minimal_ir(), bad)) == {"DNA-E-RANGE"}


# ------------------------------------------------------------- command line

def test_cli_compile_to_a_pipe_writes_exactly_the_canonical_bytes(tmp_path):
    (tmp_path / "m.dna").write_text(MINIMAL_DNA, encoding="utf-8")
    r = _cli("compile", "m.dna", cwd=tmp_path)
    assert r.returncode == 0
    assert r.stdout == dna_lang.canonical_bytes(_minimal_ir())
    assert "dna:sha256:" + hashlib.sha256(r.stdout).hexdigest() == dna_lang.content_id(_minimal_ir())


def test_cli_spec_prints_the_bytes_spec_hash_covers(tmp_path):
    r = _cli("spec", cwd=tmp_path)
    assert r.returncode == 0
    assert "sha256:" + hashlib.sha256(r.stdout).hexdigest() == dna_lang.SPEC_HASH
    assert r.stderr.decode().strip() == dna_lang.SPEC_HASH
    assert json.loads(r.stdout) == dna_lang.spec_document()


def test_cli_explain(tmp_path):
    r = _cli("explain", cwd=tmp_path)
    assert r.returncode == 0
    assert [ln.split()[0] for ln in r.stdout.decode().splitlines()] == sorted(dna_lang.RULES)
    r = _cli("explain", "scope", "--json", cwd=tmp_path)
    assert r.returncode == 0 and json.loads(r.stdout)["rule"] == "DNA-E-SCOPE"
    r = _cli("explain", "DNA-E-NOPE", cwd=tmp_path)
    assert r.returncode == 2 and b"unknown rule" in r.stderr


def test_cli_decompile_diff_and_require_canonical(tmp_path):
    ir = _minimal_ir()
    (tmp_path / "m.dna").write_text(MINIMAL_DNA, encoding="utf-8")
    (tmp_path / "pretty.json").write_text(json.dumps(ir, indent=2), encoding="utf-8")

    r = _cli("decompile", "pretty.json", "-o", "back.dna", cwd=tmp_path)
    assert r.returncode == 0
    assert dna_lang.compile_source((tmp_path / "back.dna").read_text(encoding="utf-8")) == ir

    r = _cli("diff", "m.dna", "pretty.json", "--json", cwd=tmp_path)
    assert r.returncode == 0 and json.loads(r.stdout)["identical"] is True
    (tmp_path / "p.dna").write_text(PROPOSAL_DNA, encoding="utf-8")
    r = _cli("diff", "m.dna", "p.dna", cwd=tmp_path)
    assert r.returncode == 0 and b"~ /identity/generation  0 -> 1" in r.stdout

    assert _cli("validate", "pretty.json", cwd=tmp_path).returncode == 0
    r = _cli("validate", "--require-canonical", "--json", "pretty.json", cwd=tmp_path)
    assert r.returncode == 1
    assert [d["rule"] for d in json.loads(r.stdout)["diagnostics"]] == ["DNA-E-CANONICAL"]
    assert _cli("validate", "--require-canonical", "m.dna", cwd=tmp_path).returncode == 0


def test_cli_reports_former_crashes_as_diagnostics(tmp_path):
    bad = _with('species "test_species"', 'species "test_species"\n    \u00e9 1')
    (tmp_path / "bad.dna").write_text(bad, encoding="utf-8")
    r = _cli("validate", "--json", "bad.dna", cwd=tmp_path)
    assert r.returncode == 1 and b"Traceback" not in r.stderr
    assert json.loads(r.stdout)["diagnostics"][0]["rule"] == "DNA-E-SYNTAX"
