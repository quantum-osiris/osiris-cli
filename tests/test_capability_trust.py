"""Trust enrollment: an advertisement cannot establish its own signing authority."""

import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

from osiris_cli import capability_registry as cr


def ad_for(private, node="node-beta"):
    identity = cr.identity_for(
        logical_node_id=node, physical_device="test", physical_identity_material="x",
        runtime_identity="test", public_key=private.public_key(),
    )
    return cr.discover(node, "wsl2", source_revision="a" * 40, source_digest="b" * 64,
                       identity=identity, now_epoch_s=1000, sequence=1, ttl_s=120)


def test_an_independently_enrolled_key_is_required(tmp_path):
    trusted = ed25519.Ed25519PrivateKey.generate()
    attacker = ed25519.Ed25519PrivateKey.generate()
    trust = cr.TrustStore(tmp_path)
    with pytest.raises(cr.CapabilityError) as exc:
        trust.enroll("node-beta", trusted.public_key(), authorized_by="")
    assert exc.value.code == "AUTHORIZATION_REQUIRED"
    trust.enroll("node-beta", trusted.public_key(), authorized_by="operator-001")
    registry = cr.CapabilityRegistry(tmp_path)
    signed = cr.sign(ad_for(trusted), trusted)
    row = registry.add_trusted(signed, trust, now_epoch_s=1000)
    assert row["advertisement"]["node"] == "node-beta"
    assert trust.fingerprint("node-beta") == cr.public_key_sha256(trusted.public_key())

    forged = cr.sign(ad_for(attacker), attacker)
    with pytest.raises(cr.CapabilityError) as exc:
        registry.add_trusted(forged, trust, now_epoch_s=1000)
    assert exc.value.code == "UNTRUSTED_KEY"
    with pytest.raises(cr.CapabilityError) as exc:
        registry.add_trusted(cr.sign(ad_for(attacker, "node-alpha"), attacker), trust,
                             now_epoch_s=1000)
    assert exc.value.code == "UNTRUSTED_NODE"


def test_enrollment_does_not_silently_replace_a_key(tmp_path):
    first = ed25519.Ed25519PrivateKey.generate()
    second = ed25519.Ed25519PrivateKey.generate()
    trust = cr.TrustStore(tmp_path)
    trust.enroll("node-beta", first.public_key(), authorized_by="operator-001")
    with pytest.raises(cr.CapabilityError) as exc:
        trust.enroll("node-beta", second.public_key(), authorized_by="operator-002")
    assert exc.value.code == "ALREADY_ENROLLED"
    trust.enroll("node-beta", second.public_key(), authorized_by="operator-002", replace=True)
    assert trust.fingerprint("node-beta") == cr.public_key_sha256(second.public_key())
