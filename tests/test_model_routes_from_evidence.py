"""Qualification evidence drives the existing per-role route table."""

import dataclasses

import pytest

from osiris_cli.orchestration import model_router as mr


@dataclasses.dataclass
class Model:
    model: str
    capabilities: tuple
    qualified: bool = False


@dataclasses.dataclass
class Advertisement:
    models: tuple
    expires_epoch_s: int


def test_roles_come_from_capabilities_not_the_overall_boolean():
    ad = Advertisement((Model("llama3.2:3b", ("code_generation", "docs"), True),
                        Model("qwen2.5-coder:7b", ("code_generation", "code_review"), False)), 2000)
    routes = mr.routes_from_advertisement(ad, now_epoch_s=1000)
    assert routes["CODE_GENERATION"] == ["ollama:llama3.2:3b", "ollama:qwen2.5-coder:7b"]
    assert routes["CODE_REVIEW"] == ["ollama:qwen2.5-coder:7b"]
    assert "MATH" not in routes


def test_an_expired_advertisement_contributes_nothing():
    ad = Advertisement((Model("llama3.2:3b", ("docs",)),), 1000)
    with pytest.raises(ValueError):
        mr.routes_from_advertisement(ad, now_epoch_s=1000)
    with pytest.raises(mr.RoleNotAdmitted):
        mr.admit_role(ad, "docs", now_epoch_s=1000)


def test_role_admission_is_specific_to_the_passed_role():
    ad = Advertisement((Model("llama3.2:3b", ("code_generation",), True),
                        Model("qwen2.5-coder:7b", ("code_review",), False)), 2000)
    assert mr.admit_role(ad, "code_generation", now_epoch_s=1000) == ["ollama:llama3.2:3b"]
    assert mr.admit_role(ad, "code_review", now_epoch_s=1000) == ["ollama:qwen2.5-coder:7b"]
    with pytest.raises(mr.RoleNotAdmitted):
        mr.admit_role(ad, "math", now_epoch_s=1000)
    with pytest.raises(mr.RoleNotAdmitted):
        mr.admit_role(ad, "not-a-role", now_epoch_s=1000)


def test_registry_routes_are_built_from_the_signed_latest(tmp_path):
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from osiris_cli import capability_registry as cr

    private = ed25519.Ed25519PrivateKey.generate()
    identity = cr.identity_for(logical_node_id="node-beta", physical_device="test",
                               physical_identity_material="x", runtime_identity="test",
                               public_key=private.public_key())
    ad = cr.discover("node-beta", "wsl2", source_revision="a" * 40, source_digest="b" * 64,
                     identity=identity,
                     models=(cr.ModelCapability("m1", "d1", ("code_generation",), True, "e" * 64),),
                     now_epoch_s=1000, sequence=1, ttl_s=120)
    registry = cr.CapabilityRegistry(tmp_path)
    registry.add(cr.sign(ad, private), private.public_key(), now_epoch_s=1000)
    routes = mr.routes_from_registry(str(tmp_path), node="node-beta", now_epoch_s=1000)
    assert routes == {"CODE_GENERATION": ["ollama:m1"]}
    with pytest.raises(ValueError):
        mr.routes_from_registry(str(tmp_path), node="node-alpha", now_epoch_s=1000)
