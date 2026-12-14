"""ACT-03: the versioned endpoint registry is complete, loopback-only and conflict-aware."""

import json
import os
import re

import pytest

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REGISTRY = os.path.join(BIN, "docs", "architecture", "ENDPOINT_REGISTRY_V1.json")
REQUIRED = ("id", "service", "repo", "substrate", "namespace", "host", "port", "protocol",
            "authentication", "bind_policy", "state", "evidence")
CONFLICT_TYPES = {"documentation", "transport", "network-namespace", "listener-collision",
                  "latent-listener-collision", "policy"}


def load():
    with open(REGISTRY, encoding="utf-8") as handle:
        return json.load(handle)


def test_registry_schema_and_required_fields():
    data = load()
    assert data["schema"] == "osiris.endpoint-registry/v1"
    assert data["status"] == "PROPOSED"
    assert data["authority"].startswith("operator")
    endpoints = data["endpoints"]
    assert endpoints
    ids = [item["id"] for item in endpoints]
    assert len(ids) == len(set(ids))
    for item in endpoints:
        assert set(REQUIRED) <= set(item), item["id"]
        assert re.fullmatch(r"[a-z0-9.-]+", item["id"])
        assert item["host"] == "127.0.0.1", f"{item['id']} is not loopback"
        assert isinstance(item["port"], int) and 1 <= item["port"] <= 65535
        assert item["protocol"] in ("http", "https", "ssh", "android-ipc")


def test_no_two_services_share_a_port_in_one_namespace():
    data = load()
    seen = {}
    for item in data["endpoints"]:
        key = (item["namespace"], item["port"])
        assert key not in seen, f"{item['id']} collides with {seen.get(key)} in {key}"
        seen[key] = item["id"]


def test_the_ime_reservation_and_the_ide_default_are_recorded_as_a_conflict():
    data = load()
    endpoints = {item["id"]: item for item in data["endpoints"]}
    assert data["revision"] == 2
    assert endpoints["ime.handset"]["port"] == 8765
    assert endpoints["ime.handset"]["namespace"] == "handset-loopback"
    assert endpoints["ide.api.desktop"]["port"] == 8766
    assert endpoints["ide.api.desktop"]["state"] == "candidate-8766-not-active"
    assert "not active" in endpoints["ide.api.desktop"]["bind_policy"]
    assert len(endpoints["ide.api.desktop"]["dependent_defaults"]) == 3
    conflict = {item["id"]: item for item in data["conflicts"]}
    assert "C-8765" in conflict
    assert set(conflict["C-8765"]["type"].split("+")) <= CONFLICT_TYPES
    assert conflict["C-8765"]["status"] == "OPEN"
    assert conflict["C-8765"]["candidate_port"] == 8766
    assert "not a current collision" in conflict["C-8765"]["summary"]
    assert data["candidate_change"]["status"] == "REVIEW"


def test_the_8766_migration_patch_is_present_and_not_applied():
    import pathlib

    patch = pathlib.Path(BIN) / "docs" / "architecture" / "ENDPOINT_8766_MIGRATION.patch"
    text = patch.read_text(encoding="utf-8")
    assert "8766" in text
    assert "a/osiris_cli/ide_api.py" in text
    assert "a/quantum-ide/lib/osiris/capabilities.ts" in text
    assert "a/quantum-ide/lib/osiris/worker-client.ts" in text
    # the live default is intentionally unchanged until the gate is approved
    ide = (pathlib.Path(BIN) / "osiris_cli" / "ide_api.py").read_text(encoding="utf-8")
    assert "default=8765" in ide


def test_observed_state_is_distinguished_from_declared_state():
    data = load()
    states = {item["state"] for item in data["endpoints"]}
    assert "observed-listening" in states and "declared" in states
    observed = [item for item in data["endpoints"] if item["state"] == "observed-listening"]
    assert {item["port"] for item in observed} == {8788, 8790, 11434}


def test_the_keyboard_module_keeps_its_zero_internet_boundary():
    manifest = os.path.join(BIN, "..", "osiris-android", "keyboard", "src", "main", "AndroidManifest.xml")
    if not os.path.isfile(manifest) and os.environ.get("OSIRIS_REQUIRE_SIBLINGS") != "1":
        pytest.skip(f"sibling checkout absent in single-repo environment: {manifest}")
    with open(manifest, encoding="utf-8") as handle:
        text = handle.read()
    assert "android.permission.INTERNET" not in text
    assert "BIND_INPUT_METHOD" in text
