"""Capability advertisements v2: identities, expiry, sequence, replay, tampering."""

import json

import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

from osiris_cli import capability_registry as cr

SOURCE_DIGEST = "9" * 64


def keypair():
    private = ed25519.Ed25519PrivateKey.generate()
    return private, private.public_key()


def identity(private, node="node-beta"):
    return cr.identity_for(
        logical_node_id=node, physical_device="SM-F971U1",
        physical_identity_material="model=SM-F971U1;build=test",
        runtime_identity="python 3.14", public_key=private.public_key(),
    )


def ad(private, node="node-beta", **kw):
    values = dict(source_revision="31e8c1cf6eedd3a8c658fedb4bd0711210e2a020",
                  source_digest=SOURCE_DIGEST, identity=identity(private, node),
                  now_epoch_s=1000, sequence=1, ttl_s=120, nonce="nonce-1")
    values.update(kw)
    return cr.discover(node, "wsl2", **values)


def test_discovery_records_separate_identities_and_real_host_shape():
    private, _ = keypair()
    found = ad(private, models=(cr.ModelCapability("llama3.2:3b", "a80c4f17", ("completion",)),))
    assert found.schema == cr.SCHEMA and found.cpu_count >= 1
    assert found.identity.logical_node_id == "node-beta"
    assert found.identity.physical_device == "SM-F971U1"
    assert len(found.identity.physical_identity_sha256) == 64
    assert found.identity.signing_key_sha256 == cr.public_key_sha256(private.public_key())
    assert found.expires_epoch_s == 1120 and found.sequence == 1
    assert len(found.manifest_sha256) == 64
    assert found.signature_kind == "software-ed25519"
    text = json.dumps(found.to_dict())
    assert "GITHUB_TOKEN" not in text and "API_KEY" not in text


def test_a_signed_advertisement_verifies_and_tampering_fails():
    private, public = keypair()
    signed = cr.sign(ad(private), private)
    cr.verify(signed, public, now_epoch_s=1000)
    data = signed.to_dict()
    data["cpu_count"] = data["cpu_count"] + 1
    with pytest.raises(cr.CapabilityError) as exc:
        cr.verify(cr.Advertisement(**data), public, now_epoch_s=1000)
    assert exc.value.code in ("MANIFEST_MISMATCH", "BAD_SIGNATURE")


def test_stale_expired_replayed_reordered_and_wrong_key_are_rejected():
    private, public = keypair()
    signed = cr.sign(ad(private), private)
    with pytest.raises(cr.CapabilityError) as exc:
        cr.verify(signed, public, now_epoch_s=2000)
    assert exc.value.code == "STALE"
    with pytest.raises(cr.CapabilityError) as exc:
        cr.verify(signed, public, now_epoch_s=1120)
    assert exc.value.code == "EXPIRED"
    seen = set()
    cr.verify(signed, public, now_epoch_s=1000)
    cr.verify(signed, public, now_epoch_s=1000, seen_nonces=seen)
    with pytest.raises(cr.CapabilityError) as exc:
        cr.verify(signed, public, now_epoch_s=1000, seen_nonces=seen)
    assert exc.value.code == "REPLAYED"
    sequences = {"node-beta": 2}
    with pytest.raises(cr.CapabilityError) as exc:
        cr.verify(signed, public, now_epoch_s=1000, last_sequences=sequences)
    assert exc.value.code == "STALE_SEQUENCE"
    other = ed25519.Ed25519PrivateKey.generate().public_key()
    with pytest.raises(cr.CapabilityError) as exc:
        cr.verify(signed, other, now_epoch_s=1000)
    assert exc.value.code == "SIGNING_KEY_MISMATCH"


def test_signing_with_a_different_key_is_refused():
    private, _ = keypair()
    other = ed25519.Ed25519PrivateKey.generate()
    with pytest.raises(cr.CapabilityError) as exc:
        cr.sign(ad(private), other)
    assert exc.value.code == "SIGNING_IDENTITY_MISMATCH"


def test_identity_node_and_expiry_are_bound():
    private, _ = keypair()
    with pytest.raises(cr.CapabilityError) as exc:
        cr.discover("node-alpha", "termux", source_revision="5a5a077", source_digest=SOURCE_DIGEST,
                    identity=identity(private, "node-beta"), now_epoch_s=1000)
    assert exc.value.code == "IDENTITY_NODE_MISMATCH"
    with pytest.raises(cr.CapabilityError) as exc:
        ad(private, ttl_s=7200)
    assert exc.value.code == "TTL_TOO_LONG"


def test_qualified_requires_evidence():
    with pytest.raises(cr.CapabilityError) as exc:
        cr.ModelCapability("llama3.2:3b", "a80c4f17", ("completion",), qualified=True)
    assert exc.value.code == "QUALIFICATION_WITHOUT_EVIDENCE"
    model = cr.ModelCapability("llama3.2:3b", "a80c4f17", ("completion",), qualified=True,
                               qualification_evidence_sha256="d" * 64)
    assert model.qualified is True


def test_registry_refuses_unsigned_and_stores_verified_once(tmp_path):
    private, public = keypair()
    registry = cr.CapabilityRegistry(tmp_path)
    unsigned = ad(private)
    with pytest.raises(cr.CapabilityError) as exc:
        registry.add(unsigned, public, now_epoch_s=1000)
    assert exc.value.code == "UNSIGNED"
    assert registry.rows() == []
    signed = cr.sign(unsigned, private)
    row = registry.add(signed, public, now_epoch_s=1000)
    assert row["schema"] == cr.REGISTRY_SCHEMA and row["body_sha256"]
    assert registry.nodes() == ("node-beta",)
    assert registry.latest("node-beta").nonce == "nonce-1"
    with pytest.raises(cr.CapabilityError) as exc:
        registry.add(signed, public, now_epoch_s=1000)
    assert exc.value.code == "REPLAYED"
