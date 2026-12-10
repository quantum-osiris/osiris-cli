"""Offline regression tests for Ollama pre-stream 1x HTTP 5xx retry, socket closure,
mid-stream non-duplication, cancellation, deadline accounting, and puller prewarm coordination.
"""

from __future__ import annotations

import io
import json
import os
import urllib.error
from pathlib import Path

import pytest

from osiris_cli import living, ollama_bootstrap
from osiris_cli.providers.base import FinishReason, Message, ProviderRequest
from osiris_cli.providers.ollama_compat import OllamaCompatibilityProvider


class _TrackableHttpFp(io.BytesIO):
    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        self.closed_count = 0

    def close(self) -> None:
        self.closed_count += 1
        super().close()


class _FakeStreamResp:
    def __init__(self, chunks: list[dict], *, fail_after_first: bool = False) -> None:
        self._chunks = chunks
        self._fail_after_first = fail_after_first

    def __enter__(self) -> "_FakeStreamResp":
        return self

    def __exit__(self, *args) -> bool:
        return False

    def read(self) -> bytes:
        return json.dumps(self._chunks[0]).encode("utf-8")

    def __iter__(self):
        for idx, obj in enumerate(self._chunks):
            yield (json.dumps(obj) + "\n").encode("utf-8")
            if self._fail_after_first and idx == 0:
                raise ConnectionResetError("connection dropped mid-stream")


def _make_http_error(url: str, code: int, message: str) -> tuple[urllib.error.HTTPError, _TrackableHttpFp]:
    fp = _TrackableHttpFp(json.dumps({"error": message}).encode("utf-8"))
    err = urllib.error.HTTPError(url, code, message, {}, fp)
    return err, fp


def test_ollama_compat_chat_and_stream_retry_once_on_prestream_503_and_close_sockets(monkeypatch) -> None:
    fps: list[_TrackableHttpFp] = []
    calls: list[float] = []

    def fake_urlopen(req, timeout=None):
        calls.append(float(timeout or 0.0))
        if len(calls) == 1:
            err, fp = _make_http_error(req.full_url, 503, "model loading during pull")
            fps.append(fp)
            raise err
        return _FakeStreamResp(
            [
                {"message": {"content": "Bell "}, "done": False},
                {"message": {"content": "pair"}, "done": True},
            ]
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    prov = OllamaCompatibilityProvider(host="http://127.0.0.1:11434", retry_5xx_backoff_s=0.0)
    chunks = list(
        prov.stream_chat(
            ProviderRequest(
                request_id="req-stream-503",
                model="qwen2.5:1.5b",
                messages=[Message("user", "prepare bell")],
                timeout=10.0,
            )
        )
    )
    assert len(calls) == 2
    assert fps[0].closed_count >= 1
    assert "".join(c.text for c in chunks) == "Bell pair"
    assert chunks[-1].is_final is True and chunks[-1].finish_reason == FinishReason.STOP

    # Verify non-streaming chat() also retries at most once on 500 and stops after 1 retry if still 500
    chat_calls = []
    chat_fps: list[_TrackableHttpFp] = []

    def always_500(req, timeout=None):
        chat_calls.append(1)
        err, fp = _make_http_error(req.full_url, 500, "VRAM exhausted")
        chat_fps.append(fp)
        raise err

    monkeypatch.setattr("urllib.request.urlopen", always_500)
    resp = prov.chat(
        ProviderRequest(
            request_id="req-chat-500",
            model="qwen2.5:1.5b",
            messages=[Message("user", "hi")],
            timeout=5.0,
        )
    )
    assert len(chat_calls) == 2
    assert all(fp.closed_count >= 1 for fp in chat_fps)
    assert resp.finish_reason == FinishReason.ERROR
    assert "HTTP 500" in (resp.error or "")


@pytest.mark.parametrize("status_code", [400, 401, 404])
def test_ollama_compat_never_retries_4xx_client_errors(monkeypatch, status_code: int) -> None:
    calls = []
    fps: list[_TrackableHttpFp] = []

    def fail_4xx(req, timeout=None):
        calls.append(status_code)
        err, fp = _make_http_error(req.full_url, status_code, "model 'missing:tag' not found")
        fps.append(fp)
        raise err

    monkeypatch.setattr("urllib.request.urlopen", fail_4xx)
    prov = OllamaCompatibilityProvider(host="http://127.0.0.1:11434", retry_5xx_backoff_s=0.0)
    resp = prov.chat(ProviderRequest(request_id="req-4xx", model="missing:tag", messages=[Message("user", "hi")]))
    assert len(calls) == 1
    assert fps[0].closed_count >= 1
    assert resp.finish_reason == FinishReason.ERROR

    calls.clear()
    stream_chunks = list(
        prov.stream_chat(ProviderRequest(request_id="req-s4xx", model="missing:tag", messages=[Message("user", "hi")]))
    )
    assert len(calls) == 1
    assert stream_chunks[-1].finish_reason == FinishReason.ERROR


def test_midstream_drop_never_retries_or_duplicates_chunks_or_living_training(tmp_path: Path, monkeypatch) -> None:
    """Item 4: once >=1 content chunk has been yielded, transport failure NEVER triggers a retry."""
    calls = []

    def drop_after_first(req, timeout=None):
        calls.append(1)
        return _FakeStreamResp([{"message": {"content": "Partial token"}}], fail_after_first=True)

    monkeypatch.setattr("urllib.request.urlopen", drop_after_first)
    prov = OllamaCompatibilityProvider(host="http://127.0.0.1:11434", retry_5xx_backoff_s=0.0)
    chunks = list(
        prov.stream_chat(ProviderRequest(request_id="req-midstream", model="qwen2.5:1.5b", messages=[Message("user", "hi")]))
    )
    assert len(calls) == 1
    assert [c.text for c in chunks if c.text] == ["Partial token"]
    assert chunks[-1].finish_reason == FinishReason.ERROR

    # Same invariant on living.OllamaMentor.stream: closes socket on pre-stream 500, never retries mid-stream drop
    mentor_calls = []
    mentor_fps: list[_TrackableHttpFp] = []

    def mentor_drop_midstream(req, timeout=None):
        mentor_calls.append(1)
        if len(mentor_calls) == 1:
            err, fp = _make_http_error(req.full_url, 502, "transient gateway")
            mentor_fps.append(fp)
            raise err
        return _FakeStreamResp([{"message": {"content": "OnceOnly"}}], fail_after_first=True)

    monkeypatch.setattr(living, "MENTOR_RETRY_5XX_S", 0.0)
    monkeypatch.setattr(living.urllib.request, "urlopen", mentor_drop_midstream)
    m = living.OllamaMentor(base="http://127.0.0.1:11434", model="qwen2.5:1.5b")
    emitted: list[str] = []
    with pytest.raises(ConnectionResetError):
        for piece in m.stream([{"role": "user", "content": "test"}], model="qwen2.5:1.5b"):
            emitted.append(piece)
    assert mentor_calls == [1, 1]
    assert mentor_fps[0].closed_count >= 1
    assert emitted == ["OnceOnly"]


def test_cancellation_during_backoff_and_expired_deadline_prevent_second_urlopen(monkeypatch) -> None:
    prov = OllamaCompatibilityProvider(host="http://127.0.0.1:11434", retry_5xx_backoff_s=0.05)
    calls = []

    def cancel_on_first_503(req, timeout=None):
        calls.append(1)
        prov.cancel("cancel-during-retry")
        err, _ = _make_http_error(req.full_url, 503, "busy")
        raise err

    monkeypatch.setattr("urllib.request.urlopen", cancel_on_first_503)
    chunks = list(
        prov.stream_chat(
            ProviderRequest(
                request_id="cancel-during-retry",
                model="qwen2.5:1.5b",
                messages=[Message("user", "hi")],
                timeout=5.0,
            )
        )
    )
    assert len(calls) == 1
    assert chunks[-1].finish_reason == FinishReason.CANCELLED

    # Deadline exhaustion prevents retry when first attempt consumed entire timeout budget
    clock_vals = iter([100.0, 100.01, 101.5, 101.6])
    monkeypatch.setattr("osiris_cli.providers.ollama_compat.time.monotonic", lambda: next(clock_vals))
    deadline_calls = []

    def slow_503(req, timeout=None):
        deadline_calls.append(1)
        err, _ = _make_http_error(req.full_url, 503, "busy")
        raise err

    monkeypatch.setattr("urllib.request.urlopen", slow_503)
    resp = prov.chat(
        ProviderRequest(
            request_id="deadline-exhausted",
            model="qwen2.5:1.5b",
            messages=[Message("user", "hi")],
            timeout=1.0,
        )
    )
    assert len(deadline_calls) == 1
    assert resp.finish_reason == FinishReason.ERROR


def test_pull_in_progress_detects_live_pid_and_clears_stale_pid(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    assert ollama_bootstrap.pull_in_progress() is None

    lock = tmp_path / "run" / "ollama-pull.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(os.getpid()), encoding="utf-8")
    assert ollama_bootstrap.pull_in_progress() == os.getpid()

    lock.write_text("99999999", encoding="utf-8")
    assert ollama_bootstrap.pull_in_progress() is None
    # Stale PID lockfile is auto-reaped on check
    assert not lock.exists()


def test_pull_state_lifecycle_and_memory_fitted_model_selection(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    lock = tmp_path / "run" / "ollama-pull.lock"
    state = tmp_path / "run" / "ollama-pull.state.json"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(os.getpid()), encoding="utf-8")
    state.write_text(
        json.dumps(
            {
                "active_model": "gemma3:4b",
                "pending_models": ["gemma3:4b", "qwen2.5-coder:7b"],
                "pid": os.getpid(),
                "schema": "osiris.ollama.pull.state.v1",
            }
        ),
        encoding="utf-8",
    )
    st = ollama_bootstrap.pull_state()
    assert st is not None and st["active_model"] == "gemma3:4b"
    assert ollama_bootstrap.is_model_pulling() is True
    assert ollama_bootstrap.is_model_pulling("qwen2.5-coder:7b") is True
    assert ollama_bootstrap.is_model_pulling("gemma3:1b") is False

    # Dead PID clears both lock and state JSON
    lock.write_text("99999998", encoding="utf-8")
    assert ollama_bootstrap.pull_state() is None
    assert not lock.exists() and not state.exists()

    # Memory-aware model selection respects live free RAM + VRAM ceilings
    installed = ["codestral:22b", "qwen3:8b", "qwen2.5-coder:7b", "gemma3:4b", "gemma3:1b"]
    # Workstation with 8 GiB RAM + 9 GiB free VRAM selects qwen3:8b (5.2 GB <= 15.8 GB)
    assert (
        ollama_bootstrap.select_memory_fitted_model(installed, mem_avail_gb=8.0, free_vram_gb=9.0)
        == "qwen3:8b"
    )
    # Constrained edge device with 1.5 GiB free RAM and 0 VRAM skips 7B/4B and selects gemma3:1b (0.8 GB <= 1.275 GB)
    assert (
        ollama_bootstrap.select_memory_fitted_model(installed, mem_avail_gb=1.5, free_vram_gb=0.0)
        == "gemma3:1b"
    )
    # Offline / zero models installed returns None cleanly
    assert ollama_bootstrap.select_memory_fitted_model([], mem_avail_gb=8.0, free_vram_gb=9.0) is None
