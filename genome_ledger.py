#!/usr/bin/env python3
"""
genome_ledger.py -- append-only, hash-chained record of OSIRIS's own state
changes (applied writes, generation bumps), stored as JSON Lines at
~/.osiris/genome_ledger.jsonl.

A thin wrapper over dnalang-core's Ledger (canonical JSON, SHA-256 over
prev + entry, one line per entry, written with "a" so earlier lines are
never rewritten), plus exclusive locks around each append: the
<ledger>.lock sidecar that older copies of this module take, then
osiris_cli.chain_lock's lock on the ledger itself, which every other
chained writer of the file takes.

Replaces the story #22 version (commit e8efa5e), which kept its chain in
memory and rewrote the whole file on every save: a new GenomeLedger on an
existing path started empty, so the next append silently erased all prior
history -- and load() still reported the result as valid (reproduced
2026-09-23). append(), verify(), load() and .chain keep their names; save() is
gone because every append is already durable.

Tamper-evidence limit: a hash chain only proves internal consistency. Anyone
who can write the file can rewrite it and recompute every hash, so the tip
hash must also be recorded somewhere outside the device. zenodo_packager.py
writes it to each deposit's MANIFEST.json, but that only becomes an external
anchor once the archive is stored or published off the phone.

A torn final line (e.g. power loss mid-append) makes verify() False and every
later append raise, so /apply fails closed rather than extending a damaged
chain.
"""
import fcntl
import hashlib
import importlib.util
import json
import os

from osiris_cli import chain_lock

HOME_DIR =os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Same convention as genome.json and the backlog (~/.osiris); the dnalang
# source is located by ledger_src_candidates() below.
DEFAULT_PATH = os.path.join(os.path.expanduser("~"), ".osiris", "genome_ledger.jsonl")


def _installed_dnalang_dirs():
    """Where an installed `dnalang` package lives, found without importing it."""
    try:
        spec = importlib.util.find_spec("dnalang")
    except (ImportError, ValueError):
        spec = None
    return list(spec.submodule_search_locations) if spec is not None and spec.submodule_search_locations else []


def ledger_src_candidates(environ=None, user_home=None, checkout_parent=None, package_dirs=None):
    """Every place dnalang-core's ledger.py is looked for, in order.

    Explicit settings first:
      1. $OSIRIS_DNALANG_LEDGER -- the file itself;
      2. $OSIRIS_HOME/src/dnalang-core -- when OSIRIS_HOME names the state dir.
    Then the places OSIRIS has always looked, unchanged and in their old order,
    so a machine that already resolved a ledger.py resolves the same one:
      3. <parent of this checkout>/.osiris/src/dnalang-core;
      4. ~/dnalang-core;
      5. an installed `dnalang` package.
    Then the places it should also have looked:
      6. ~/.osiris/src/dnalang-core -- the state dir, wherever this checkout is;
      7. <parent of this checkout>/dnalang-core -- the sibling checkout;
      8. ~/osiris-repos/dnalang-core -- where /update keeps the sibling repos.

    On Termux this checkout is ~/osiris-repos/osiris-cli, so (3) pointed at
    ~/osiris-repos/.osiris/..., which never exists; with only (3)-(5) a mentor
    round could not be recorded while dnalang-core sat at (7)/(8).
    Reads no disk unless package_dirs is None, so the order is testable."""
    environ = os.environ if environ is None else environ
    user_home = os.path.expanduser("~") if user_home is None else user_home
    checkout_parent = HOME_DIR if checkout_parent is None else checkout_parent
    package_dirs = _installed_dnalang_dirs() if package_dirs is None else package_dirs
    tail = os.path.join("dnalang-core", "dnalang", "ledger.py")
    candidates = []
    if environ.get("OSIRIS_DNALANG_LEDGER"):
        candidates.append(os.path.expanduser(environ["OSIRIS_DNALANG_LEDGER"]))
    if environ.get("OSIRIS_HOME"):
        candidates.append(os.path.join(os.path.expanduser(environ["OSIRIS_HOME"]), "src", tail))
    candidates += [
        os.path.join(checkout_parent, ".osiris", "src", tail),
        os.path.join(user_home, tail),
    ]
    candidates += [os.path.join(p, "ledger.py") for p in package_dirs]
    candidates += [
        os.path.join(user_home, ".osiris", "src", tail),
        os.path.join(checkout_parent, tail),
        os.path.join(user_home, "osiris-repos", tail),
    ]
    ordered = []
    for c in candidates:
        if c not in ordered:
            ordered.append(c)
    return ordered


def _find_ledger_src(environ=None, user_home=None, checkout_parent=None, package_dirs=None):
    """dnalang-core's ledger.py: the first of ledger_src_candidates() that
    exists. When none exists, the first candidate, so an error names a path."""
    candidates = ledger_src_candidates(environ, user_home, checkout_parent, package_dirs)
    return next((c for c in candidates if os.path.exists(c)), candidates[0])


def ledger_src_problem():
    """None when dnalang-core's ledger.py is where LEDGER_SRC says; otherwise
    one line naming every place that was looked in and how to point at it."""
    if os.path.exists(LEDGER_SRC):
        return None
    return (f"dnalang-core ledger not found at {LEDGER_SRC} (also looked in: "
            f"{', '.join(c for c in ledger_src_candidates() if c != LEDGER_SRC)}). "
            f"Clone dnalang-core to one of those, or set OSIRIS_DNALANG_LEDGER to its dnalang/ledger.py.")


LEDGER_SRC = _find_ledger_src()
GENESIS = "0" * 64

_ledger_mod = None


class LedgerAppendUnknown(OSError):
    """An append failed AND removing its partial/unacknowledged line also
    failed: the ledger may now contain a record that was never committed.
    Callers must stop writing until a human reconciles the file."""


def _dnalang_ledger():
    global _ledger_mod
    if _ledger_mod is None:
        if not os.path.exists(LEDGER_SRC):
            raise FileNotFoundError(f"dnalang-core ledger not found at {LEDGER_SRC}")
        spec = importlib.util.spec_from_file_location("_genome_dnalang_ledger", LEDGER_SRC)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _ledger_mod = module
    return _ledger_mod


def _load_dnalang_ledger_version():
    try:
        from dnalang import ledger_version as lv
        return lv
    except ImportError:
        pass
    lv_src = os.path.join(os.path.dirname(LEDGER_SRC), "ledger_version.py")
    if os.path.exists(lv_src):
        import sys
        import types
        pkg_name = "_genome_dnalang_pkg"
        if pkg_name not in sys.modules:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [os.path.dirname(LEDGER_SRC)]
            sys.modules[pkg_name] = pkg
        sys.modules[f"{pkg_name}.ledger"] = _dnalang_ledger()
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.ledger_version", lv_src)
        module = importlib.util.module_from_spec(spec)
        module.__package__ = pkg_name
        spec.loader.exec_module(module)
        return module
    return None


_lv_mod = _load_dnalang_ledger_version()

if _lv_mod is not None:
    LEGACY_VERSION = _lv_mod.LEGACY_VERSION
    CURRENT_VERSION = _lv_mod.CURRENT_VERSION
    SUPPORTED_VERSIONS = _lv_mod.SUPPORTED_VERSIONS
    JCS_VERSION = getattr(_lv_mod, "JCS_VERSION", 3)
    UnsupportedVersionError = _lv_mod.UnsupportedVersionError
    check_version = _lv_mod.check_version
    entry_version = _lv_mod.entry_version
    append_versioned = _lv_mod.append_versioned
else:
    LEGACY_VERSION = 1
    CURRENT_VERSION = 2
    JCS_VERSION = 3
    SUPPORTED_VERSIONS = (LEGACY_VERSION, CURRENT_VERSION, JCS_VERSION)

    class UnsupportedVersionError(ValueError):
        """Semantic rejection of a ledger entry's payload schema version."""

        def __init__(self, version):
            self.version = version
            super().__init__(f"unsupported ledger payload version {version!r} (supported: {SUPPORTED_VERSIONS})")

    def check_version(v):
        """Strictly validate an explicit version value: booleans, strings, null,
        floats and unsupported integers are all rejected with UnsupportedVersionError."""
        if isinstance(v, bool) or not isinstance(v, int) or v not in SUPPORTED_VERSIONS:
            raise UnsupportedVersionError(v)
        return v

    def entry_version(entry):
        """Payload schema version of a ledger entry. Missing 'v' is legacy v1; no
        default is inserted into the persisted record or its hash preimage."""
        if "v" not in entry:
            return LEGACY_VERSION
        return check_version(entry["v"])

    def append_versioned(ledger, kind, payload, *, version=CURRENT_VERSION):
        """Ledger.append with the payload schema version recorded in the hashed body."""
        check_version(version)
        if "v" in payload:
            raise ValueError("payload already carries a 'v' key")
        if version == JCS_VERSION:
            # Same rule as dnalang's append_versioned: the base Ledger hashes the legacy
            # preimage, so it would write a "v": 3 record that is not RFC 8785-hashed.
            raise UnsupportedVersionError(f"{version} (v3 records need dnalang's JCSLedger)")
        return ledger.append(kind, {"v": version, **payload})


SUPERSESSION_KIND = "LEDGER_SUPERSEDED_CORRECTION"


def _canon(d):
    return json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _jcs_canon(d):
    """RFC 8785 canonical form, the preimage of a v3 entry (dnalang.ledger_version.jcs_canon)."""
    import rfc8785

    return rfc8785.dumps(dict(d)).decode("utf-8")


def _dnalang_hash(prev, entry):
    """The hash dnalang gives an entry: sha256(prev + canonical body without prev/hash). The body is
    serialized as RFC 8785 when it carries "v": 3 and with the legacy _canon otherwise, the rule
    dnalang's JCSLedger.verify applies. An unsupported "v" keeps the legacy preimage here; rejecting
    it is validated_entries()' job, not the hash chain's."""
    body = {k: v for k, v in entry.items() if k not in ("prev", "hash")}
    v = body.get("v")
    canon = _jcs_canon if type(v) is int and v == JCS_VERSION else _canon
    return hashlib.sha256((prev + canon(body)).encode()).hexdigest()


def _antigravity_inline_hash(entry):
    """The inline script an Antigravity session used on 2026-10-01 to append its Zenodo-draft entry:
    sha256(json.dumps({kind, prev, payload, ts}, sort_keys=True)) -- default separators, prev inside."""
    return hashlib.sha256(json.dumps({"kind": entry["kind"], "prev": entry["prev"], "payload": entry["payload"],
                                      "ts": entry["ts"]}, sort_keys=True).encode()).hexdigest()


# Hash formulas used by writers that bypassed this module. A superseded entry is accepted only if its
# stored hash reproduces under one of them, i.e. its content is exactly what that writer hashed.
FOREIGN_FORMULAS = {"antigravity-inline-2026-10-01": _antigravity_inline_hash}

# Facts about specific entries that the chain itself cannot record (it is append-only).
ENTRY_ERRATA = {
    "102140262b00fd2ea2b7c5b20695a43c94ac94076f320c28ac01e7f5a90b0008":
        "its ts 2026-10-02T07:37:20Z is the local (UTC-4) approval time labelled UTC; it was written about 11:40Z",
}


def _correction_payload(entry):
    p = entry.get("payload")
    if isinstance(p, dict) and set(p) == {"payload"} and isinstance(p["payload"], dict):
        p = p["payload"]                      # appended through GenomeLedger.append
    return p if isinstance(p, dict) else {}


def check_chain(entries):
    """(problem, notes): problem is None when the chain is intact.

    dnalang's rule, plus one exception for attested format corrections. An entry whose hash does not
    match the canonical formula is accepted only when ALL hold: (1) a LATER entry of kind
    LEDGER_SUPERSEDED_CORRECTION names its index and its exact stored hash; (2) that correction's
    corrected_canonical_hash equals the canonical hash recomputed from the entry as it is now; (3) the
    stored hash reproduces under a known foreign formula, so the content is what its writer hashed --
    an entry edited afterwards still fails; (4) the correction itself has a valid canonical hash (a
    correction can never be superseded). Every prev link is checked against the stored hashes.
    """
    corrections = {}
    for j, e in enumerate(entries):
        if e.get("kind") == SUPERSESSION_KIND:
            p = _correction_payload(e)
            corrections.setdefault(p.get("superseded_block_index"), []).append((j, p))
    prev, notes = GENESIS, []
    for i, e in enumerate(entries):
        if e.get("prev") != prev:
            return f"entry {i}: prev-hash mismatch", notes
        try:
            want = _dnalang_hash(prev, e)
        except Exception as exc:  # noqa: BLE001 - any failure to hash is a failed verification
            # A v3 body that RFC 8785 cannot serialize (or rfc8785 missing) cannot be verified.
            return f"entry {i}: cannot compute its v3 (RFC 8785) hash: {type(exc).__name__}: {exc}", notes
        if e.get("hash") != want:
            accepted = None
            if e.get("kind") != SUPERSESSION_KIND:
                for j, p in corrections.get(i, []):
                    if j <= i or p.get("superseded_observed_hash") != e.get("hash") \
                            or p.get("corrected_canonical_hash") != want:
                        continue
                    formula = next((name for name, f in FOREIGN_FORMULAS.items() if _safe_hash(f, e) == e.get("hash")),
                                   None)
                    if formula:
                        accepted = (j, formula)
                        break
            if accepted is None:
                return f"entry {i}: hash mismatch", notes
            notes.append(f"entry {i} ({e.get('kind')}) was hashed in the '{accepted[1]}' format by a writer that "
                         f"bypassed this module; superseded by entry {accepted[0]}, content verified unchanged")
        if e.get("hash") in ENTRY_ERRATA:
            notes.append(f"entry {i}: {ENTRY_ERRATA[e['hash']]}")
        prev = e["hash"]
    return None, notes


def _safe_hash(formula, entry):
    try:
        return formula(entry)
    except (KeyError, TypeError, ValueError):
        return None


class GenomeLedger:
    def __init__(self, filepath=None):
        self.filepath = filepath or DEFAULT_PATH
        parent = os.path.dirname(os.path.abspath(self.filepath))
        os.makedirs(parent, exist_ok=True)
        if os.path.exists(self.filepath):
            with open(self.filepath, encoding="utf-8") as f:
                head = f.read(1)
            if head == "[":
                raise ValueError(f"{self.filepath} is a story #22 JSON-array ledger, not JSON Lines; "
                                 f"move it aside rather than appending to it")
        self._ledger = _dnalang_ledger().Ledger(self.filepath)

    @property
    def chain(self):
        """Every entry currently on disk, oldest first (re-read on each access)."""
        return list(self._ledger)

    def validated_entries(self):
        """Return all entries after validating each entry's semantic payload version (v1, v2 or v3)."""
        rows = list(self._ledger)
        for e in rows:
            entry_version(e)
        return rows

    def append(self, entry_type, payload, *, version=CURRENT_VERSION):
        """Appends one entry {prev, ts, kind, v, payload, hash} and returns it.
        The locks keep two writers from both reading the same tip and forking
        the chain. Both are taken, always in this order: the sidecar excludes
        older copies of this module (Termux runs its own), and chain_lock
        excludes every writer that goes through it. A tail chain_lock cannot
        read raises ChainTailError before anything is written."""
        with open(self.filepath + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                with chain_lock.locked_tail(self.filepath):
                    return self._append_locked(entry_type, payload, version=version)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _append_locked(self, entry_type, payload, *, version=CURRENT_VERSION):
        size_before = os.path.getsize(self.filepath)
        try:
            entry = append_versioned(self._ledger, entry_type, {"payload": payload}, version=version)
            # Durable before it is acknowledged: /apply treats a returned
            # entry as the commit point of the write it records.
            with open(self.filepath, "a", encoding="utf-8") as f:
                os.fsync(f.fileno())
        except BaseException as append_error:
            # The line may already be in the file even though the append
            # failed (e.g. fsync raised). An unacknowledged entry must not
            # survive: /apply rolls its write back on this exception, and
            # a leftover record would claim a change that was undone.
            try:
                os.truncate(self.filepath, size_before)
                with open(self.filepath, "a", encoding="utf-8") as f:
                    os.fsync(f.fileno())
            except BaseException as truncate_error:
                raise LedgerAppendUnknown(
                    f"append failed ({type(append_error).__name__}: {append_error}) and removing "
                    f"its line failed ({type(truncate_error).__name__}: {truncate_error}); "
                    f"expected size {size_before}, actual "
                    f"{os.path.getsize(self.filepath) if os.path.exists(self.filepath) else 'missing'}"
                ) from append_error
            raise
        return entry

    def verify(self):
        """True if every entry's prev/hash re-derive correctly (see check_chain for the one attested
        exception), False otherwise -- including a file that is not valid JSON Lines."""
        return self.problem() is None

    def problem(self):
        """None if intact, else a description of the first bad entry."""
        try:
            return check_chain(self.chain)[0]
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            return f"unreadable ledger: {type(e).__name__}: {e}"

    def notes(self):
        """Superseded entries and errata on an otherwise intact chain (empty when there are none)."""
        try:
            return check_chain(self.chain)[1]
        except (json.JSONDecodeError, KeyError, TypeError):
            return []

    def tip(self):
        """Hash of the newest entry (GENESIS for an empty ledger)."""
        entries = self.chain
        return entries[-1]["hash"] if entries else GENESIS

    def load(self):
        """Kept from the story #22 API: the chain is always read from disk, so
        this only verifies."""
        return self.verify()
