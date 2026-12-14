"""ACT-15: web integration manifest and static checks of the authoritative TypeScript files.

This is not a browser or TypeScript execution proof. It records the exact files and guards
that a browser-to-API-to-receipt test must exercise.
"""

import json
import os

import pytest

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(BIN)
MANIFEST = os.path.join(BIN, "docs", "architecture", "WEB_INTEGRATION_V1.json")


def read(rel):
    full = os.path.join(ROOT, rel)
    if not os.path.isfile(full) and os.environ.get("OSIRIS_REQUIRE_SIBLINGS") != "1":
        pytest.skip(f"sibling checkout absent in single-repo environment: {full}")
    with open(full, encoding="utf-8") as handle:
        return handle.read()


def load():
    with open(MANIFEST, encoding="utf-8") as handle:
        return json.load(handle)


def test_the_manifest_is_prepared_and_stage_only():
    data = load()
    assert data["schema"] == "osiris.web-integration/v1"
    assert data["status"] == "PREPARED_NOT_RUN" and data["gate_card"] == "GC-06"
    dispatch = [item for item in data["actions"] if item["type"] == "dispatch.execute"][0]
    assert dispatch["operator_only"] is True
    assert any("Python mission fixture" in item for item in data["prohibited"])


def test_the_mission_route_verifies_the_local_request_and_receipt():
    text = read("quantum-ide/app/api/mission/route.ts")
    assert "verifyLocalRequest(req)" in text
    assert "receiptKnown" in text
    assert 'requestWorkbench("receipts")' in text
    assert 'requestWorkbench("agentTasks")' in text


def test_the_workbench_transport_is_server_only_and_origin_checked():
    text = read("quantum-ide/lib/osiris/workbench.ts")
    assert 'import "server-only"' in text
    assert "checkLocalOrigin" in text
    assert "No credentials or backend URL are ever returned to the browser" in text


def test_the_python_fixture_is_not_claimed_as_browser_proof():
    data = load()
    assert "TypeScript unit/integration results" in data["evidence_required"]
    assert data["status"] == "PREPARED_NOT_RUN"
