"""ACT-14: mobile contract manifest plus static Kotlin/Python conformance checks. No device."""

import json
import os

import pytest

from osiris_cli.orchestration import edge_ipc_contract as ipc

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(BIN)
MANIFEST = os.path.join(BIN, "docs", "architecture", "MOBILE_EDGE_VERIFICATION_V1.json")
VERIFIER = os.path.join(ROOT, "osiris-edge-bridge", "app", "src", "main", "java",
                        "com", "osiris", "edge", "bridge", "Ed25519Verifier.kt")
BRIDGE = os.path.join(ROOT, "osiris-edge-bridge", "app", "src", "main", "java",
                      "com", "osiris", "edge", "bridge", "BridgeCoreService.kt")
KEYBOARD = os.path.join(ROOT, "osiris-android", "keyboard", "src", "main", "AndroidManifest.xml")


def _read_sibling(path):
    if not os.path.isfile(path) and os.environ.get("OSIRIS_REQUIRE_SIBLINGS") != "1":
        pytest.skip(f"sibling checkout absent in single-repo environment: {path}")
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def load():
    with open(MANIFEST, encoding="utf-8") as handle:
        return json.load(handle)


def test_the_manifest_is_prepared_and_gated():
    data = load()
    assert data["schema"] == "osiris.mobile-edge-verification/v1"
    assert data["status"] == "PREPARED_NOT_RUN" and data["gate_card"] == "GC-05"
    assert data["device"]["arbitrary_device_forbidden"] is True
    assert "adb uninstall or pm clear" in data["prohibited"]
    assert "adb tcpip or port 5555" in data["prohibited"]


def test_the_keyboard_module_keeps_zero_internet_and_bind_input_method():
    text = _read_sibling(KEYBOARD)
    assert "android.permission.INTERNET" not in text
    assert "BIND_INPUT_METHOD" in text


def test_the_kotlin_and_python_canonical_messages_and_drift_match():
    kotlin = _read_sibling(VERIFIER)
    assert "MAX_DRIFT_SECONDS = 300L" in kotlin
    assert 'timestampStr.toByteArray(Charsets.UTF_8) +' in kotlin
    assert 'payloadBytes' in kotlin
    assert ipc.MAX_DRIFT_S == 300
    bridge = _read_sibling(BRIDGE)
    assert "127.0.0.1" in bridge and "ServerSocket(PORT, 50, InetAddress.getByName" in bridge


def test_secure_field_denial_is_in_the_contract_and_fixture():
    data = load()
    assert any("secure field" in check for check in data["checks"])
    assert data["installed_boundary"]["ordinary_typing_independent_of_worker"] is True
    with open(os.path.join(BIN, "tests", "fixtures", "edge_ipc", "v1_vectors.json"), encoding="utf-8") as handle:
        vectors = json.load(handle)
    assert any(field["secure"] for field in vectors["secure_fields"])
