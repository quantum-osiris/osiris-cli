"""Offline deterministic tests for `osiris_cli.google_readonly` and MCP stdio server."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Dict, Mapping, Optional

import pytest

from osiris_cli import artifact_ingest, google_readonly, knowledge, paste_learning


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _build_mock_google_transport():
    calls = []

    sample_ipynb = json.dumps(
        {
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [
                {
                    "cell_type": "markdown",
                    "metadata": {},
                    "source": [
                        "# Adaptive QEC Heron Notes\n",
                        "Measured repetition code threshold notes for dna::}{::lang circuits.",
                    ],
                },
                {
                    "cell_type": "code",
                    "metadata": {},
                    "source": [
                        "# Accidental token in notebook scratch cell:\n",
                        "tok = 'ya29.a0AfB_byC1234567890abcdefghijklmnop'\n",
                        "shots = 1024\n",
                    ],
                },
            ],
        }
    ).encode("utf-8")

    gmail_body = (
        "Experiment run 03dd520b completed with 1024 shots on simulator. "
        "Leaked refresh token 1//04xyzABCDEFGHIJKLMNOPQRSTUVWXYZ123456 should be scrubbed."
    )

    def transport(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Optional[bytes],
        timeout_sec: float,
    ) -> google_readonly.HttpResult:
        calls.append((method, url, dict(headers), body))

        if url == google_readonly.GOOGLE_TOKEN_ENDPOINT and method == "POST":
            return google_readonly.HttpResult(
                status_code=200,
                body=json.dumps(
                    {
                        "access_token": "ya29.mock_short_lived_access_token_value_123456",
                        "expires_in": 3600,
                        "scope": " ".join(google_readonly.READONLY_SCOPES),
                        "token_type": "Bearer",
                    }
                ).encode("utf-8"),
            )

        if "/drive/v3/files?" in url and method == "GET":
            return google_readonly.HttpResult(
                status_code=200,
                body=json.dumps(
                    {
                        "files": [
                            {
                                "id": "nb_heron_01",
                                "name": "heron_qec_study.ipynb",
                                "mimeType": "application/vnd.google.colaboratory",
                                "modifiedTime": "2026-12-10T11:00:00Z",
                                "size": str(len(sample_ipynb)),
                            },
                            {
                                "id": "sec_env_02",
                                "name": ".env.production",
                                "mimeType": "text/plain",
                                "modifiedTime": "2026-12-10T10:00:00Z",
                                "size": "120",
                            },
                        ]
                    }
                ).encode("utf-8"),
            )

        if "/drive/v3/files/nb_heron_01?" in url and "alt=media" not in url:
            return google_readonly.HttpResult(
                status_code=200,
                body=json.dumps(
                    {
                        "id": "nb_heron_01",
                        "name": "heron_qec_study.ipynb",
                        "mimeType": "application/vnd.google.colaboratory",
                        "modifiedTime": "2026-12-10T11:00:00Z",
                    }
                ).encode("utf-8"),
            )

        if "/drive/v3/files/nb_heron_01?alt=media" in url:
            return google_readonly.HttpResult(
                status_code=200,
                body=sample_ipynb,
                content_type="application/json",
            )

        if "/drive/v3/files/sec_env_02?" in url and "alt=media" not in url:
            return google_readonly.HttpResult(
                status_code=200,
                body=json.dumps(
                    {
                        "id": "sec_env_02",
                        "name": ".env.production",
                        "mimeType": "text/plain",
                    }
                ).encode("utf-8"),
            )

        if "/notebooks.googleapis.com/v1/projects/osiris-research/locations/-/instances" in url:
            return google_readonly.HttpResult(
                status_code=200,
                body=json.dumps(
                    {
                        "instances": [
                            {
                                "name": "projects/osiris-research/locations/us-central1-a/instances/qec-workbench",
                                "state": "ACTIVE",
                                "machineType": "n1-standard-4",
                                "updateTime": "2026-12-10T09:00:00Z",
                            }
                        ]
                    }
                ).encode("utf-8"),
            )

        if "/gmail/v1/users/me/messages?" in url:
            return google_readonly.HttpResult(
                status_code=200,
                body=json.dumps({"messages": [{"id": "msg_101", "threadId": "thr_101"}]}).encode("utf-8"),
            )

        if "/gmail/v1/users/me/messages/msg_101?format=metadata" in url:
            return google_readonly.HttpResult(
                status_code=200,
                body=json.dumps(
                    {
                        "id": "msg_101",
                        "threadId": "thr_101",
                        "snippet": "Experiment run 03dd520b completed...",
                        "payload": {
                            "headers": [
                                {"name": "Subject", "value": "Heron r2 Benchmark Receipt Notes"},
                                {"name": "From", "value": "researcher@example.org"},
                                {"name": "Date", "value": "Thu, 10 Dec 2026 07:30:00 -0500"},
                            ]
                        },
                    }
                ).encode("utf-8"),
            )

        if "/gmail/v1/users/me/messages/msg_101?format=full" in url:
            return google_readonly.HttpResult(
                status_code=200,
                body=json.dumps(
                    {
                        "id": "msg_101",
                        "threadId": "thr_101",
                        "payload": {
                            "mimeType": "multipart/alternative",
                            "headers": [
                                {"name": "Subject", "value": "Heron r2 Benchmark Receipt Notes"},
                                {"name": "From", "value": "researcher@example.org"},
                                {"name": "Date", "value": "Thu, 10 Dec 2026 07:30:00 -0500"},
                            ],
                            "parts": [
                                {
                                    "mimeType": "text/plain",
                                    "body": {"data": _b64url(gmail_body)},
                                }
                            ],
                        },
                    }
                ).encode("utf-8"),
            )

        return google_readonly.HttpResult(status_code=404, body=b'{"error":"not_found"}')

    return transport, calls


def test_auth_config_env_file_fingerprints_never_leak_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k in (
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_REFRESH_TOKEN",
        "GOOGLE_ACCESS_TOKEN",
        "GOOGLE_CLOUD_PROJECT",
    ):
        monkeypatch.delenv(k, raising=False)

    raw_secret = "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321"
    raw_refresh = "1//04superSecretRefreshTokenValue987654321"
    env_file = tmp_path / "google_oauth.env"
    env_file.write_text(
        f"GOOGLE_CLIENT_ID='1234567890-abc.apps.googleusercontent.com'\n"
        f"GOOGLE_CLIENT_SECRET='{raw_secret}'\n"
        f"GOOGLE_REFRESH_TOKEN='{raw_refresh}'\n"
        f"GOOGLE_CLOUD_PROJECT=osiris-research\n"
        f"UNRELATED_SECRET=should_be_ignored\n",
        encoding="utf-8",
    )

    cfg = google_readonly.load_google_auth_config(osiris_home=tmp_path, environ={})
    assert cfg.configured is True
    assert cfg.has_refresh_flow is True

    summary = cfg.safe_fingerprint_summary()
    serialized = json.dumps(summary)
    assert raw_secret not in serialized
    assert raw_refresh not in serialized
    assert summary["credentials"]["GOOGLE_CLIENT_SECRET"]["present"] is True
    assert len(summary["credentials"]["GOOGLE_CLIENT_SECRET"]["sha256_prefix10"]) == 10

    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    status_out = google_readonly.run_repl_command("status", living_home=str(tmp_path / "living"))
    assert raw_secret not in status_out
    assert raw_refresh not in status_out
    assert "refresh_token" in status_out


def test_write_scope_rejected_fail_closed(tmp_path: Path) -> None:
    def bad_scope_transport(method, url, headers, body, timeout_sec):
        return google_readonly.HttpResult(
            status_code=200,
            body=json.dumps(
                {
                    "access_token": "ya29.bad_write_token_1234567890123456",
                    "expires_in": 3600,
                    "scope": "https://www.googleapis.com/auth/drive https://www.googleapis.com/auth/gmail.send",
                }
            ).encode("utf-8"),
        )

    cfg = google_readonly.GoogleAuthConfig(
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        access_token="",
        cloud_project="",
        env_file_path=str(tmp_path / "google_oauth.env"),
        env_file_present=False,
    )
    client = google_readonly.GoogleReadonlyClient(cfg, transport=bad_scope_transport)
    with pytest.raises(google_readonly.GoogleReadonlyError, match="Refusing non-readonly"):
        client.ensure_access_token()


def test_drive_notebook_ingest_scrubs_tokens_and_indexes_into_knowledge(tmp_path: Path) -> None:
    transport, calls = _build_mock_google_transport()
    cfg = google_readonly.GoogleAuthConfig(
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        access_token="",
        cloud_project="osiris-research",
        env_file_path=str(tmp_path / "google_oauth.env"),
        env_file_present=False,
    )
    client = google_readonly.GoogleReadonlyClient(cfg, transport=transport)

    files = client.list_drive_files(query="heron")
    assert len(files) == 2
    assert files[0]["id"] == "nb_heron_01"
    assert files[1]["blocked_secret_name"] is True

    # Forbidden secret file on Drive is refused before any alt=media download
    with pytest.raises(artifact_ingest.ArtifactIngestDeniedError):
        client.ingest_drive_file("sec_env_02", osiris_home=tmp_path)
    assert not any("sec_env_02?alt=media" in u for _, u, _, _ in calls)

    # Notebook ingestion scrubs leaked ya29.* token, verifies manifest, and indexes into Knowledge
    res = client.ingest_drive_file("nb_heron_01", osiris_home=tmp_path, index_in_knowledge=True)
    assert res["is_notebook"] is True
    assert res["learnable"] is False
    assert res["training_eligible"] is False
    assert res["redactions_applied"] >= 1
    assert "ya29.a0AfB_byC1234567890abcdefghijklmnop" not in res["preview_excerpt"]
    assert "[REDACTED:GOOGLE_ACCESS_TOKEN:sha256:" in res["preview_excerpt"]

    ok_v, code_v, manifest = artifact_ingest.verify_ingested_artifact(
        res["artifact_sha256"], osiris_home=tmp_path
    )
    assert ok_v is True, code_v
    assert manifest is not None
    assert manifest["learnable"] is False
    assert manifest["training_eligible"] is False

    # Verify Knowledge.lookup immediately retrieves the indexed notebook note
    living_dir = str(tmp_path / "living")
    kb = knowledge.Knowledge(living_home=living_dir, base=str(tmp_path), sources=[], notes=True)
    note_id = res["knowledge_note"]["note_id"]
    assert note_id in kb.note_ids
    lookup_hit = kb.lookup("Adaptive QEC Heron repetition code threshold")
    assert any(h.get("source") == f"approved-note:{note_id}" for h in lookup_hit)

    # Verify /unlearn cleanly tombstones the note so Knowledge drops it
    ok_unlearn, _ = paste_learning.unlearn(living_dir, target_id=note_id, reason="test_revoke", confirm=True)
    assert ok_unlearn is True
    kb_after = knowledge.Knowledge(living_home=living_dir, base=str(tmp_path), sources=[], notes=True)
    assert note_id not in kb_after.note_ids


def test_notebooks_and_gmail_readonly_ingest_and_mcp_stdio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    (tmp_path / "google_oauth.env").write_text(
        "GOOGLE_CLIENT_ID=cid\n"
        "GOOGLE_CLIENT_SECRET=csec\n"
        "GOOGLE_REFRESH_TOKEN=rtok\n"
        "GOOGLE_CLOUD_PROJECT=osiris-research\n",
        encoding="utf-8",
    )
    transport, _ = _build_mock_google_transport()

    # Test newline-delimited JSON-RPC 2.0 MCP stdio framing
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "google_notebooks_list", "arguments": {}}},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "google_gmail_read",
                "arguments": {"message_id": "msg_101", "index_in_knowledge": True},
            },
        },
    ]
    in_buf = io.BytesIO(
        b"".join((json.dumps(r) + "\n").encode("utf-8") for r in requests)
    )
    out_buf = io.BytesIO()

    rc = google_readonly.run_mcp_stdio_server(
        in_buf,  # type: ignore[arg-type]
        out_buf,  # type: ignore[arg-type]
        osiris_home=tmp_path,
        transport=transport,
    )
    assert rc == 0

    responses: Dict[int, dict] = {}
    for raw_line in out_buf.getvalue().decode("utf-8").splitlines():
        if raw_line.strip():
            obj = json.loads(raw_line)
            responses[int(obj["id"])] = obj

    assert set(responses) == {1, 2, 3, 4}
    assert responses[1]["result"]["serverInfo"]["name"] == "osiris-google-readonly"
    tool_names = [t["name"] for t in responses[2]["result"]["tools"]]
    assert "google_drive_ingest" in tool_names
    assert "google_gmail_read" in tool_names

    nb_payload = json.loads(responses[3]["result"]["content"][0]["text"])
    assert len(nb_payload["colab_drive_notebooks"]) == 2
    assert len(nb_payload["vertex_instances"]) == 1

    gmail_payload = json.loads(responses[4]["result"]["content"][0]["text"])
    assert gmail_payload["redactions_applied"] == 1
    assert "1//04xyz" not in gmail_payload["preview_excerpt"]
    assert "[REDACTED:GOOGLE_REFRESH_TOKEN:sha256:" in gmail_payload["preview_excerpt"]
    assert gmail_payload["learnable"] is False
    assert gmail_payload["training_eligible"] is False

    # Also test Content-Length MCP framing
    ping_bytes = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode("utf-8")
    cl_in = io.BytesIO(f"Content-Length: {len(ping_bytes)}\r\n\r\n".encode("ascii") + ping_bytes)
    cl_out = io.BytesIO()
    google_readonly.run_mcp_stdio_server(
        cl_in,  # type: ignore[arg-type]
        cl_out,  # type: ignore[arg-type]
        osiris_home=tmp_path,
        transport=transport,
    )
    raw_cl_resp = cl_out.getvalue()
    assert raw_cl_resp.startswith(b"Content-Length:")
    body_part = raw_cl_resp.split(b"\r\n\r\n", 1)[1]
    assert json.loads(body_part.decode("utf-8")) == {"jsonrpc": "2.0", "id": 99, "result": {}}


def test_gcloud_adc_authorized_user_and_service_account_flows(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    # 1. gcloud ADC authorized_user with quota_project_id -> sends X-Goog-User-Project
    adc_user_file = tmp_path / "adc_user.json"
    adc_user_file.write_text(
        json.dumps(
            {
                "type": "authorized_user",
                "client_id": "764086051850-test.apps.googleusercontent.com",
                "client_secret": "d-secret",
                "refresh_token": "1//adc_refresh_token_test_value_123456",
                "quota_project_id": "osiris-quota-proj",
            }
        ),
        encoding="utf-8",
    )
    cfg_adc = google_readonly.load_google_auth_config(
        osiris_home=tmp_path,
        environ={},
        adc_path=adc_user_file,
    )
    assert cfg_adc.configured is True
    assert cfg_adc.from_gcloud_adc is True
    assert cfg_adc.effective_quota_project == "osiris-quota-proj"
    assert cfg_adc.safe_fingerprint_summary()["auth_mode"] == "gcloud_adc_refresh_token"

    seen_headers = []

    def adc_transport(method, url, headers, body, timeout_sec):
        seen_headers.append((method, url, dict(headers)))
        if method == "POST":
            return google_readonly.HttpResult(
                status_code=200,
                body=json.dumps(
                    {
                        "access_token": "ya29.adc_token_12345678901234567890",
                        "expires_in": 3600,
                        "scope": "https://www.googleapis.com/auth/cloud-platform https://www.googleapis.com/auth/drive.readonly",
                    }
                ).encode("utf-8"),
            )
        return google_readonly.HttpResult(status_code=200, body=b'{"files":[]}')

    client_adc = google_readonly.GoogleReadonlyClient(cfg_adc, transport=adc_transport)
    assert client_adc.list_drive_files() == []
    get_hdrs = [h for m, _, h in seen_headers if m == "GET"][0]
    assert get_hdrs["X-Goog-User-Project"] == "osiris-quota-proj"

    # 2. gcloud service_account JSON -> signs RS256 JWT assertion with read-only scopes
    priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_str = priv_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    sa_file = tmp_path / "google_service_account.json"
    sa_file.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "osiris-sa-proj",
                "client_email": "osiris-reader@osiris-sa-proj.iam.gserviceaccount.com",
                "private_key": pem_str,
                "token_uri": google_readonly.GOOGLE_TOKEN_ENDPOINT,
            }
        ),
        encoding="utf-8",
    )

    cfg_sa = google_readonly.load_google_auth_config(osiris_home=tmp_path, environ={})
    assert cfg_sa.has_service_account_flow is True
    assert cfg_sa.safe_fingerprint_summary()["auth_mode"] == "gcloud_service_account"
    assert pem_str not in json.dumps(cfg_sa.safe_fingerprint_summary())

    sa_posts = []

    def sa_transport(method, url, headers, body, timeout_sec):
        if method == "POST":
            sa_posts.append(body.decode("utf-8") if body else "")
            return google_readonly.HttpResult(
                status_code=200,
                body=json.dumps(
                    {
                        "access_token": "ya29.sa_token_12345678901234567890",
                        "expires_in": 3600,
                    }
                ).encode("utf-8"),
            )
        return google_readonly.HttpResult(status_code=200, body=b'{"files":[]}')

    client_sa = google_readonly.GoogleReadonlyClient(cfg_sa, transport=sa_transport)
    assert client_sa.list_drive_files() == []
    assert len(sa_posts) == 1
    assert "jwt-bearer" in sa_posts[0]
