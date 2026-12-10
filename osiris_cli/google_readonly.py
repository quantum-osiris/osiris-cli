"""Read-only Google Drive, Notebooks, and Gmail knowledge connector + stdio MCP server.

Invariants enforced (I2, I7, I9, I11, I14, I15, L14, WP3):
1. Read-only OAuth 2.0 boundary: only ``drive.readonly``, ``gmail.readonly``, and
   ``notebooks.readonly`` data endpoints are queried, exclusively over HTTP ``GET``.
   Only ``https://oauth2.googleapis.com/token`` uses ``POST`` to exchange a refresh
   token for an in-memory access token.
2. Zero secret exposure: credentials load from environment variables or mode-0600
   ``$OSIRIS_HOME/google_oauth.env``. Status commands and MCP tools emit variable
   names, byte lengths, and ``sha256[:10]`` fingerprints only, never raw values.
3. Secret screening before persistence: Drive filenames pass
   ``artifact_ingest.is_forbidden_secret_path`` before download, and fetched text
   is scrubbed of OAuth/API tokens (``ya29.*``, ``1//*``, ``4/0A*``, ``GOCSPX-*``,
   ``AIza*``, ``sk-*``, ``ghp_*``, ``sb_secret_*``, JWTs, PEM blocks) before bytes
   enter ``$OSIRIS_HOME/artifacts/ingest/`` or ``$OSIRIS_HOME/living/notes.jsonl``.
4. Governed ingestion separation: every ingested artifact carries
   ``learnable: false`` and ``training_eligible: false``. Optional ``--index``
   registers an attributable retrieval note in ``notes.jsonl`` (and records it in
   ``learning_ledger.jsonl``) so ``Knowledge.lookup()`` can cite it immediately
   while keeping NCLM training separated and ``/unlearn`` revocation intact.
"""

from __future__ import annotations

import argparse
import base64
import configparser
import hashlib
import html
import io
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import artifact_ingest

OSIRIS_GOOGLE_USER_AGENT = "OSIRIS-CLI/6.3 (+https://quantumosiris.com)"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1"
NOTEBOOKS_API_BASE = "https://notebooks.googleapis.com/v1"

ALLOWED_GOOGLE_GET_HOSTS = frozenset(
    {
        "www.googleapis.com",
        "gmail.googleapis.com",
        "notebooks.googleapis.com",
    }
)

READONLY_SCOPES: Tuple[str, ...] = (
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/notebooks.readonly",
)

WRITE_SCOPE_MARKERS: Tuple[str, ...] = (
    "auth/drive.file",
    "auth/drive.appdata",
    "auth/gmail.modify",
    "auth/gmail.send",
    "auth/gmail.compose",
    "auth/cloud-platform",
)

DEFAULT_HTTP_TIMEOUT_SECONDS = 8.0
MAX_GOOGLE_DOWNLOAD_BYTES = 8 * 1024 * 1024

_ENV_FILE_ALLOWED_KEYS = frozenset(
    {
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_REFRESH_TOKEN",
        "GOOGLE_ACCESS_TOKEN",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_QUOTA_PROJECT",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "OSIRIS_GOOGLE_CLIENT_ID",
        "OSIRIS_GOOGLE_CLIENT_SECRET",
        "OSIRIS_GOOGLE_REFRESH_TOKEN",
        "OSIRIS_GOOGLE_ACCESS_TOKEN",
    }
)

_SECRET_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("GOOGLE_ACCESS_TOKEN", re.compile(r"\bya29\.[A-Za-z0-9_\-.]{20,}")),
    ("GOOGLE_REFRESH_TOKEN", re.compile(r"\b1//[A-Za-z0-9_\-]{20,}")),
    ("GOOGLE_AUTH_CODE", re.compile(r"\b4/0A[A-Za-z0-9_\-]{20,}")),
    ("GOOGLE_CLIENT_SECRET", re.compile(r"\bGOCSPX-[A-Za-z0-9_\-]{16,}")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}")),
    ("SUPABASE_KEY", re.compile(r"\b(?:sbp_[A-Za-z0-9]{20,}|sb_(?:secret|publishable)_[A-Za-z0-9_\-]{16,})")),
    ("GITHUB_TOKEN", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")),
    ("API_SECRET", re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{20,}|vcp_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{30,})")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_\-]{15,}\.eyJ[A-Za-z0-9_\-]{15,}\.[A-Za-z0-9_\-]{10,}")),
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
    ),
)

_DRIVE_EXPORT_MIMES: Dict[str, Tuple[str, str]] = {
    "application/vnd.google-apps.document": ("text/plain", ".txt"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
    "application/vnd.google-apps.presentation": ("text/plain", ".txt"),
}


class GoogleReadonlyError(RuntimeError):
    """Raised when Google read-only configuration, scope policy, or HTTP calls fail."""


@dataclass(frozen=True)
class HttpResult:
    status_code: int
    body: bytes
    content_type: str = "application/json"


HttpTransport = Callable[[str, str, Mapping[str, str], Optional[bytes], float], HttpResult]


def default_http_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: Optional[bytes],
    timeout_sec: float,
) -> HttpResult:
    req = urllib.request.Request(url=url, data=body, method=method.upper())
    req.add_header("User-Agent", OSIRIS_GOOGLE_USER_AGENT)
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read(MAX_GOOGLE_DOWNLOAD_BYTES + 1)
            if len(raw) > MAX_GOOGLE_DOWNLOAD_BYTES:
                raise GoogleReadonlyError(
                    f"Response exceeded {MAX_GOOGLE_DOWNLOAD_BYTES} byte read-only safety cap"
                )
            ctype = str(resp.headers.get("Content-Type") or "application/octet-stream")
            return HttpResult(status_code=int(resp.status), body=raw, content_type=ctype)
    except urllib.error.HTTPError as exc:
        err_bytes = exc.read(16_384) if exc.fp is not None else b""
        ctype = str(exc.headers.get("Content-Type") or "application/json") if exc.headers else "text/plain"
        return HttpResult(status_code=int(exc.code), body=err_bytes, content_type=ctype)
    except urllib.error.URLError as exc:
        raise GoogleReadonlyError(f"Network transport error: {exc.reason}") from exc


def sha256_prefix10(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:10]


def scrub_secrets(text: str) -> Tuple[str, int]:
    """Redact credential-shaped tokens to deterministic ``[REDACTED:<KIND>:sha256:<10hex>]`` markers."""
    if not text:
        return "", 0
    redactions = 0
    out = text
    for kind, pattern in _SECRET_PATTERNS:

        def _repl(match: "re.Match[str]") -> str:
            nonlocal redactions
            redactions += 1
            fp = sha256_prefix10(match.group(0))
            return f"[REDACTED:{kind}:sha256:{fp}]"

        out = pattern.sub(_repl, out)
    return out, redactions


def _parse_dotenv_allowlist(env_file: Path) -> Dict[str, str]:
    loaded: Dict[str, str] = {}
    if not env_file.is_file():
        return loaded
    try:
        raw_text = env_file.read_text(encoding="utf-8")
    except OSError:
        return loaded
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        if key not in _ENV_FILE_ALLOWED_KEYS:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if val:
            loaded[key] = val
    return loaded


def _b64url_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _sign_service_account_jwt(
    *,
    client_email: str,
    private_key_pem: str,
    token_uri: str,
    scopes: Sequence[str],
    now_epoch: Optional[int] = None,
) -> str:
    """Create an RFC 7523 RS256 JWT assertion requesting read-only Google OAuth scopes."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
    except ImportError as exc:
        raise GoogleReadonlyError("cryptography package required for service_account JWT signing") from exc

    iat = int(time.time()) if now_epoch is None else int(now_epoch)
    header_b64 = _b64url_nopad(
        json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8")
    )
    claims_b64 = _b64url_nopad(
        json.dumps(
            {
                "iss": client_email,
                "scope": " ".join(scopes),
                "aud": token_uri or GOOGLE_TOKEN_ENDPOINT,
                "iat": iat,
                "exp": iat + 3600,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
    key_obj = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    if not isinstance(key_obj, rsa.RSAPrivateKey):
        raise GoogleReadonlyError("Service account private_key must be an RSA private key")
    signature = key_obj.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header_b64}.{claims_b64}.{_b64url_nopad(signature)}"


def _discover_gcloud_config_dir(env_map: Mapping[str, str]) -> Path:
    cloudsdk_cfg = (env_map.get("CLOUDSDK_CONFIG") or "").strip()
    if cloudsdk_cfg:
        return Path(cloudsdk_cfg).expanduser()
    return Path.home() / ".config" / "gcloud"


def _discover_default_adc_paths(env_map: Mapping[str, str]) -> List[Path]:
    candidates: List[Path] = []
    explicit = (env_map.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())
    candidates.append(_discover_gcloud_config_dir(env_map) / "application_default_credentials.json")
    return candidates


def _read_gcloud_cli_credentials_db(
    gcloud_dir: Path,
) -> Optional[Tuple[str, str, str, str, str]]:
    """Read (account, client_id, client_secret, refresh_token, default_project) from gcloud SQLite store (read-only)."""
    db_path = gcloud_dir / "credentials.db"
    if not db_path.is_file():
        return None

    active_account = ""
    default_project = ""
    active_cfg_name = "default"
    active_cfg_file = gcloud_dir / "active_config"
    if active_cfg_file.is_file():
        try:
            active_cfg_name = active_cfg_file.read_text(encoding="utf-8").strip() or "default"
        except OSError:
            active_cfg_name = "default"

    cfg_ini = gcloud_dir / "configurations" / f"config_{active_cfg_name}"
    if cfg_ini.is_file():
        cp = configparser.ConfigParser()
        try:
            cp.read(str(cfg_ini), encoding="utf-8")
            active_account = cp.get("core", "account", fallback="").strip()
            default_project = cp.get("core", "project", fallback="").strip()
        except (OSError, configparser.Error):
            pass

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT account_id, value FROM credentials").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None

    chosen: Optional[Tuple[str, Dict[str, Any]]] = None
    for acct_id, raw_val in rows:
        try:
            obj = json.loads(raw_val)
        except (TypeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        if active_account and str(acct_id).strip() == active_account:
            chosen = (str(acct_id).strip(), obj)
            break
        if chosen is None:
            chosen = (str(acct_id).strip(), obj)

    if chosen is None:
        return None
    acct, cred_obj = chosen
    cid = str(cred_obj.get("client_id") or "").strip()
    csec = str(cred_obj.get("client_secret") or "").strip()
    rtok = str(cred_obj.get("refresh_token") or "").strip()
    if not (cid and csec and rtok):
        return None
    return acct, cid, csec, rtok, default_project


@dataclass(frozen=True)
class GoogleAuthConfig:
    client_id: str
    client_secret: str
    refresh_token: str
    access_token: str
    cloud_project: str
    env_file_path: str
    env_file_present: bool
    quota_project: str = ""
    adc_file_path: str = ""
    adc_present: bool = False
    from_gcloud_adc: bool = False
    service_account_email: str = ""
    service_account_private_key: str = ""
    service_account_token_uri: str = GOOGLE_TOKEN_ENDPOINT

    @property
    def has_service_account_flow(self) -> bool:
        return bool(self.service_account_email and self.service_account_private_key)

    @property
    def has_refresh_flow(self) -> bool:
        return bool(self.client_id and self.client_secret and self.refresh_token)

    @property
    def configured(self) -> bool:
        return bool(self.access_token or self.has_refresh_flow or self.has_service_account_flow)

    @property
    def effective_quota_project(self) -> str:
        return (self.quota_project or (self.cloud_project if self.from_gcloud_adc else "")).strip()

    def safe_fingerprint_summary(self) -> Dict[str, Any]:
        fields: Dict[str, Any] = {}
        mapping = (
            ("GOOGLE_CLIENT_ID", self.client_id),
            ("GOOGLE_CLIENT_SECRET", self.client_secret),
            ("GOOGLE_REFRESH_TOKEN", self.refresh_token),
            ("GOOGLE_ACCESS_TOKEN", self.access_token),
            ("GOOGLE_CLOUD_PROJECT", self.cloud_project),
            ("GOOGLE_QUOTA_PROJECT", self.effective_quota_project),
            ("SERVICE_ACCOUNT_EMAIL", self.service_account_email),
        )
        for name, val in mapping:
            if val:
                fields[name] = {
                    "present": True,
                    "length": len(val),
                    "sha256_prefix10": sha256_prefix10(val),
                }
            else:
                fields[name] = {"present": False, "length": 0, "sha256_prefix10": None}
        if self.has_service_account_flow:
            mode = "gcloud_service_account"
        elif self.has_refresh_flow and self.from_gcloud_adc:
            mode = "gcloud_adc_refresh_token"
        elif self.has_refresh_flow:
            mode = "refresh_token"
        elif self.access_token:
            mode = "access_token_only"
        else:
            mode = "unconfigured"
        return {
            "schema": "osiris.google-readonly-auth-status.v1",
            "configured": self.configured,
            "auth_mode": mode,
            "env_file_path": self.env_file_path,
            "env_file_present": self.env_file_present,
            "adc_file_path": self.adc_file_path or None,
            "adc_present": self.adc_present,
            "readonly_scopes": list(READONLY_SCOPES),
            "credentials": fields,
        }


def load_google_auth_config(
    osiris_home: Optional[Path | str] = None,
    environ: Optional[Mapping[str, str]] = None,
    adc_path: Optional[Path | str] = None,
) -> GoogleAuthConfig:
    state_root = artifact_ingest.resolve_state_root(osiris_home)
    env_file = state_root / "google_oauth.env"
    file_vars = _parse_dotenv_allowlist(env_file)
    env_map: Mapping[str, str] = os.environ if environ is None else environ

    def _pick(*names: str) -> str:
        for n in names:
            v = (env_map.get(n) or "").strip()
            if v:
                return v
        for n in names:
            v = (file_vars.get(n) or "").strip()
            if v:
                return v
        return ""

    cid = _pick("GOOGLE_CLIENT_ID", "OSIRIS_GOOGLE_CLIENT_ID")
    csec = _pick("GOOGLE_CLIENT_SECRET", "OSIRIS_GOOGLE_CLIENT_SECRET")
    rtok = _pick("GOOGLE_REFRESH_TOKEN", "OSIRIS_GOOGLE_REFRESH_TOKEN")
    atok = _pick("GOOGLE_ACCESS_TOKEN", "OSIRIS_GOOGLE_ACCESS_TOKEN")
    cproj = _pick("GOOGLE_CLOUD_PROJECT")
    qproj = _pick("GOOGLE_QUOTA_PROJECT")

    adc_candidates: List[Path] = []
    if adc_path is not None:
        adc_candidates.append(Path(adc_path).expanduser())
    else:
        explicit_gac = _pick("GOOGLE_APPLICATION_CREDENTIALS")
        if explicit_gac:
            adc_candidates.append(Path(explicit_gac).expanduser())
        elif environ is None:
            # Auto-discover ~/.config/gcloud/application_default_credentials.json in live sessions
            adc_candidates.extend(_discover_default_adc_paths(env_map))

    # Also support $OSIRIS_HOME/google_service_account.json if staged there
    local_sa = state_root / "google_service_account.json"
    if local_sa.is_file():
        adc_candidates.insert(0, local_sa)

    resolved_adc_path = ""
    adc_present = False
    from_adc = False
    sa_email = ""
    sa_priv = ""
    sa_uri = GOOGLE_TOKEN_ENDPOINT

    if not (atok or (cid and csec and rtok)):
        for cand in adc_candidates:
            if not cand.is_file():
                continue
            try:
                adc_obj = json.loads(cand.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(adc_obj, dict):
                continue
            adc_type = str(adc_obj.get("type") or "").strip()
            if adc_type == "authorized_user":
                a_cid = str(adc_obj.get("client_id") or "").strip()
                a_csec = str(adc_obj.get("client_secret") or "").strip()
                a_rtok = str(adc_obj.get("refresh_token") or "").strip()
                if a_cid and a_csec and a_rtok:
                    cid, csec, rtok = a_cid, a_csec, a_rtok
                    qproj = qproj or str(adc_obj.get("quota_project_id") or "").strip()
                    cproj = cproj or qproj
                    resolved_adc_path = str(cand)
                    adc_present = True
                    from_adc = True
                    break
            elif adc_type == "service_account":
                a_email = str(adc_obj.get("client_email") or "").strip()
                a_priv = str(adc_obj.get("private_key") or "").strip()
                if a_email and a_priv:
                    sa_email = a_email
                    sa_priv = a_priv
                    sa_uri = str(adc_obj.get("token_uri") or GOOGLE_TOKEN_ENDPOINT).strip()
                    sa_proj = str(adc_obj.get("project_id") or "").strip()
                    qproj = qproj or str(adc_obj.get("quota_project_id") or sa_proj).strip()
                    cproj = cproj or sa_proj
                    resolved_adc_path = str(cand)
                    adc_present = True
                    from_adc = True
                    break

    # Fallback to `gcloud auth login --enable-gdrive-access` read-only SQLite store when live
    if not (atok or (cid and csec and rtok) or (sa_email and sa_priv)) and environ is None and adc_path is None:
        gdir = _discover_gcloud_config_dir(env_map)
        cli_creds = _read_gcloud_cli_credentials_db(gdir)
        if cli_creds is not None:
            _acct, g_cid, g_csec, g_rtok, g_proj = cli_creds
            cid, csec, rtok = g_cid, g_csec, g_rtok
            qproj = qproj or g_proj
            cproj = cproj or g_proj
            resolved_adc_path = str(gdir / "credentials.db")
            adc_present = True
            from_adc = True

    return GoogleAuthConfig(
        client_id=cid,
        client_secret=csec,
        refresh_token=rtok,
        access_token=atok,
        cloud_project=cproj,
        env_file_path=str(env_file),
        env_file_present=env_file.is_file(),
        quota_project=qproj,
        adc_file_path=resolved_adc_path,
        adc_present=adc_present,
        from_gcloud_adc=from_adc,
        service_account_email=sa_email,
        service_account_private_key=sa_priv,
        service_account_token_uri=sa_uri,
    )


def validate_granted_scopes_readonly(scope_str: str, *, allow_adc_cloud_platform: bool = False) -> None:
    """Fail closed if a user-supplied OAuth Playground/env token advertises write/send/modify scopes.

    Note: ``gcloud auth login --enable-gdrive-access`` bundles ``auth/drive`` and ``auth/cloud-platform``
    on Google's first-party SDK client while ``GoogleReadonlyClient`` enforces strict HTTP ``GET``-only
    at the transport layer; when ``allow_adc_cloud_platform`` is True (trusted local gcloud store),
    those two gcloud CLI scopes are permitted while Gmail send/modify/compose remain rejected.
    """
    tokens = [s.strip() for s in (scope_str or "").split() if s.strip()]
    for tok in tokens:
        low = tok.lower()
        if low.endswith("/auth/gmail"):
            raise GoogleReadonlyError(
                f"Refusing non-readonly Google OAuth scope {tok!r}; mint a *.readonly token"
            )
        if low.endswith("/auth/drive") and not allow_adc_cloud_platform:
            raise GoogleReadonlyError(
                f"Refusing non-readonly Google OAuth scope {tok!r}; mint a *.readonly token"
            )
        for marker in WRITE_SCOPE_MARKERS:
            if allow_adc_cloud_platform and marker == "auth/cloud-platform":
                continue
            if marker in low:
                raise GoogleReadonlyError(
                    f"Refusing write-capable Google OAuth scope {tok!r}; mint a *.readonly token"
                )


def extract_ipynb_markdown(raw_bytes: bytes, title: str = "Notebook") -> str:
    """Convert a Jupyter/Colab ``.ipynb`` JSON payload into attributable Markdown."""
    try:
        nb = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise GoogleReadonlyError(f"Invalid .ipynb JSON payload: {exc}") from exc
    if not isinstance(nb, dict) or not isinstance(nb.get("cells"), list):
        raise GoogleReadonlyError("Invalid .ipynb structure: missing 'cells' array")

    parts: List[str] = [f"# {title.strip() or 'Notebook'}"]
    cells = nb["cells"]
    for idx, cell in enumerate(cells, start=1):
        if not isinstance(cell, dict):
            continue
        ctype = str(cell.get("cell_type") or "unknown").strip().lower()
        src = cell.get("source", "")
        if isinstance(src, list):
            src_text = "".join(str(x) for x in src)
        else:
            src_text = str(src or "")
        src_clean, _ = scrub_secrets(src_text.strip())
        if not src_clean:
            continue
        if ctype == "markdown":
            parts.append(src_clean)
        elif ctype == "code":
            parts.append(f"## Cell {idx} (code)\n\n```python\n{src_clean}\n```")
        else:
            parts.append(f"## Cell {idx} ({ctype})\n\n{src_clean}")
    return "\n\n".join(parts).strip() + "\n"


def _strip_html_to_text(raw_html: str) -> str:
    no_scripts = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", raw_html)
    with_breaks = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", no_scripts)
    plain = re.sub(r"<[^>]+>", "", with_breaks)
    unescaped = html.unescape(plain)
    lines = [ln.strip() for ln in unescaped.splitlines()]
    compact = "\n".join(ln for ln in lines if ln)
    return compact


def _extract_gmail_body(payload: Mapping[str, Any]) -> str:
    mime_type = str(payload.get("mimeType") or "").lower()
    body_obj = payload.get("body")
    data_b64 = body_obj.get("data") if isinstance(body_obj, Mapping) else None
    if isinstance(data_b64, str) and data_b64:
        padded = data_b64 + "=" * (-len(data_b64) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
        if "text/html" in mime_type and "text/plain" not in mime_type:
            return _strip_html_to_text(decoded)
        return decoded

    parts = payload.get("parts")
    if isinstance(parts, list):
        plain_chunks: List[str] = []
        html_chunks: List[str] = []
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            pmime = str(part.get("mimeType") or "").lower()
            extracted = _extract_gmail_body(part)
            if not extracted.strip():
                continue
            if pmime.startswith("text/plain") or pmime.startswith("multipart/"):
                plain_chunks.append(extracted)
            elif pmime.startswith("text/html"):
                html_chunks.append(extracted)
        if plain_chunks:
            return "\n\n".join(plain_chunks)
        if html_chunks:
            return "\n\n".join(html_chunks)
    return ""


def index_retrieval_note(
    *,
    living_home: str,
    artifact_sha256: str,
    title: str,
    markdown_content: str,
    transport: str,
) -> Dict[str, str]:
    """Idempotently register a secret-screened retrieval note in ``notes.jsonl`` + ``learning_ledger.jsonl``."""
    from . import paste_learning

    note_id = f"note-google-{artifact_sha256[:12]}"
    clean_content, _ = scrub_secrets(markdown_content)
    clean_title, _ = scrub_secrets(title.strip() or f"Google Artifact {artifact_sha256[:12]}")
    content_hash = hashlib.sha256(clean_content.encode("utf-8")).hexdigest()

    os.makedirs(living_home, exist_ok=True)
    notes_path = os.path.join(living_home, "notes.jsonl")
    if os.path.isfile(notes_path):
        try:
            with open(notes_path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and rec.get("id") == note_id and rec.get("status") == "active":
                        return {
                            "note_id": note_id,
                            "status": "already_active",
                            "notes_path": notes_path,
                            "ledger_hash": "",
                        }
        except OSError:
            pass

    created_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    record = {
        "id": note_id,
        "title": clean_title[:160],
        "content": clean_content,
        "exchange_hash": artifact_sha256,
        "content_hash": content_hash,
        "artifact_sha256": artifact_sha256,
        "source_type": transport,
        "input_transport": transport,
        "learnable": False,
        "training_eligible": False,
        "status": "active",
        "created_at": created_at,
    }
    with open(notes_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    ledger_hash = paste_learning.append_learning_ledger(
        living_home,
        "AUTHORIZE_GOOGLE_READONLY_NOTE",
        {
            "note_id": note_id,
            "title": record["title"],
            "artifact_sha256": artifact_sha256,
            "content_hash": content_hash,
            "input_transport": transport,
        },
    )
    return {
        "note_id": note_id,
        "status": "indexed",
        "notes_path": notes_path,
        "ledger_hash": ledger_hash,
    }


class GoogleReadonlyClient:
    """Read-only Google Drive, Notebooks, and Gmail client with injectable offline transport."""

    def __init__(
        self,
        config: GoogleAuthConfig,
        *,
        transport: HttpTransport = default_http_transport,
        timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self.config = config
        self._transport = transport
        self._timeout_sec = timeout_sec
        self._cached_access_token: str = config.access_token
        self._token_expires_at: float = (time.time() + 3000.0) if config.access_token else 0.0

    def ensure_access_token(self) -> str:
        now = time.time()
        if self._cached_access_token and now < self._token_expires_at:
            return self._cached_access_token

        if self.config.has_service_account_flow:
            assertion = _sign_service_account_jwt(
                client_email=self.config.service_account_email,
                private_key_pem=self.config.service_account_private_key,
                token_uri=self.config.service_account_token_uri,
                scopes=READONLY_SCOPES,
            )
            token_url = self.config.service_account_token_uri or GOOGLE_TOKEN_ENDPOINT
            form = urllib.parse.urlencode(
                {
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                }
            ).encode("utf-8")
        elif self.config.has_refresh_flow:
            token_url = GOOGLE_TOKEN_ENDPOINT
            form = urllib.parse.urlencode(
                {
                    "client_id": self.config.client_id,
                    "client_secret": self.config.client_secret,
                    "refresh_token": self.config.refresh_token,
                    "grant_type": "refresh_token",
                }
            ).encode("utf-8")
        elif self.config.access_token:
            self._cached_access_token = self.config.access_token
            self._token_expires_at = now + 300.0
            return self._cached_access_token
        else:
            raise GoogleReadonlyError(
                "Google OAuth credentials not configured. Run `gcloud auth application-default login` "
                "with read-only scopes or configure $OSIRIS_HOME/google_oauth.env (mode 0600)."
            )

        res = self._transport(
            "POST",
            token_url,
            {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            form,
            self._timeout_sec,
        )
        if res.status_code != 200:
            raise GoogleReadonlyError(
                f"OAuth token exchange failed with HTTP {res.status_code} (check credentials / consent status)"
            )
        try:
            payload = json.loads(res.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise GoogleReadonlyError("OAuth token endpoint returned non-JSON body") from exc
        validate_granted_scopes_readonly(
            str(payload.get("scope") or ""),
            allow_adc_cloud_platform=self.config.from_gcloud_adc,
        )
        token = str(payload.get("access_token") or "").strip()
        if not token:
            raise GoogleReadonlyError("OAuth token response missing access_token")
        expires_in = int(payload.get("expires_in") or 3600)
        self._cached_access_token = token
        self._token_expires_at = now + max(60, expires_in - 60)
        return token

    def _assert_readonly_get_url(self, url: str) -> None:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_GOOGLE_GET_HOSTS:
            raise GoogleReadonlyError(f"Disallowed Google API endpoint URL: {url!r}")

    def _get_bytes(self, url: str) -> HttpResult:
        self._assert_readonly_get_url(url)
        token = self.ensure_access_token()
        hdrs: Dict[str, str] = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/plain, */*",
        }
        qproj = self.config.effective_quota_project
        if qproj:
            hdrs["X-Goog-User-Project"] = qproj
        res = self._transport(
            "GET",
            url,
            hdrs,
            None,
            self._timeout_sec,
        )
        if res.status_code >= 400:
            raise GoogleReadonlyError(f"Google API GET {parsed_path(url)} failed with HTTP {res.status_code}")
        return res

    def _get_json(self, url: str) -> Dict[str, Any]:
        res = self._get_bytes(url)
        try:
            obj = json.loads(res.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise GoogleReadonlyError(f"Google API {parsed_path(url)} returned invalid JSON") from exc
        if not isinstance(obj, dict):
            raise GoogleReadonlyError(f"Google API {parsed_path(url)} returned non-object JSON")
        return obj

    def list_drive_files(self, query: str = "", page_size: int = 20) -> List[Dict[str, Any]]:
        bounded = max(1, min(int(page_size), 50))
        q_clauses = ["trashed = false"]
        clean_q = (query or "").strip()
        if clean_q:
            escaped = clean_q.replace("\\", "\\\\").replace("'", "\\'")
            q_clauses.append(f"name contains '{escaped}'")
        params = urllib.parse.urlencode(
            {
                "q": " and ".join(q_clauses),
                "pageSize": str(bounded),
                "fields": "files(id,name,mimeType,modifiedTime,size)",
                "orderBy": "modifiedTime desc",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
        )
        data = self._get_json(f"{DRIVE_API_BASE}/files?{params}")
        raw_files = data.get("files")
        if not isinstance(raw_files, list):
            return []
        out: List[Dict[str, Any]] = []
        for item in raw_files:
            if not isinstance(item, Mapping):
                continue
            fname = str(item.get("name") or "")
            out.append(
                {
                    "id": str(item.get("id") or ""),
                    "name": fname,
                    "mimeType": str(item.get("mimeType") or ""),
                    "modifiedTime": str(item.get("modifiedTime") or ""),
                    "size": int(item.get("size") or 0) if str(item.get("size") or "").isdigit() else None,
                    "blocked_secret_name": artifact_ingest.is_forbidden_secret_path(fname) is not None,
                }
            )
        return out

    def ingest_drive_file(
        self,
        file_id: str,
        *,
        osiris_home: Optional[Path | str] = None,
        index_in_knowledge: bool = False,
    ) -> Dict[str, Any]:
        clean_id = (file_id or "").strip()
        if not clean_id or not re.match(r"^[A-Za-z0-9_\-]{3,128}$", clean_id):
            raise GoogleReadonlyError(f"Invalid Google Drive fileId {file_id!r}")
        meta_url = (
            f"{DRIVE_API_BASE}/files/{urllib.parse.quote(clean_id)}"
            "?fields=id,name,mimeType,modifiedTime,size&supportsAllDrives=true"
        )
        meta = self._get_json(meta_url)
        name = str(meta.get("name") or f"drive-{clean_id}")
        denial = artifact_ingest.is_forbidden_secret_path(name)
        if denial:
            raise artifact_ingest.ArtifactIngestDeniedError(
                f"Refusing to download secret-matching Drive file {name!r}: {denial}"
            )

        mime_type = str(meta.get("mimeType") or "application/octet-stream")
        if mime_type in _DRIVE_EXPORT_MIMES:
            export_mime, ext = _DRIVE_EXPORT_MIMES[mime_type]
            dl_url = (
                f"{DRIVE_API_BASE}/files/{urllib.parse.quote(clean_id)}/export?"
                + urllib.parse.urlencode({"mimeType": export_mime})
            )
            source_name = name if name.lower().endswith(ext) else f"{name}{ext}"
        else:
            dl_url = f"{DRIVE_API_BASE}/files/{urllib.parse.quote(clean_id)}?alt=media&supportsAllDrives=true"
            source_name = name

        dl = self._get_bytes(dl_url)
        raw_text = dl.body.decode("utf-8", errors="replace")
        scrubbed_text, redaction_count = scrub_secrets(raw_text)
        scrubbed_bytes = scrubbed_text.encode("utf-8")

        is_notebook = (
            source_name.lower().endswith(".ipynb")
            or mime_type == "application/vnd.google.colaboratory"
        )
        transport_tag = "google_notebook_readonly" if is_notebook else "google_drive_readonly"
        ingested = artifact_ingest.ingest_bytes_artifact(
            scrubbed_bytes,
            source_name=source_name,
            transport=transport_tag,
            owner="operator",
            artifact_kind="retrieval_note",
            osiris_home=osiris_home,
        )

        markdown_view = (
            extract_ipynb_markdown(scrubbed_bytes, title=name)
            if is_notebook
            else f"# {name}\n\n{scrubbed_text.strip()}\n"
        )
        note_info: Optional[Dict[str, str]] = None
        if index_in_knowledge:
            state_root = artifact_ingest.resolve_state_root(osiris_home)
            note_info = index_retrieval_note(
                living_home=str(state_root / "living"),
                artifact_sha256=ingested.sha256,
                title=name,
                markdown_content=markdown_view,
                transport=transport_tag,
            )

        return {
            "schema": "osiris.google-readonly-ingest.v1",
            "file_id": clean_id,
            "name": name,
            "mime_type": mime_type,
            "is_notebook": is_notebook,
            "redactions_applied": redaction_count,
            "artifact_sha256": ingested.sha256,
            "manifest_sha256": ingested.manifest_sha256,
            "byte_length": ingested.byte_length,
            "estimated_tokens": ingested.estimated_tokens,
            "learnable": ingested.learnable,
            "training_eligible": ingested.training_eligible,
            "execution_class": "CLASSICAL_SIMULATOR",
            "hardware": False,
            "knowledge_note": note_info,
            "preview_excerpt": markdown_view[:1200],
        }

    def list_notebooks(
        self,
        query: str = "",
        project_id: Optional[str] = None,
        location: str = "-",
        page_size: int = 20,
    ) -> Dict[str, Any]:
        bounded = max(1, min(int(page_size), 50))
        q_parts = [
            "trashed = false",
            "(mimeType = 'application/vnd.google.colaboratory' or name contains '.ipynb')",
        ]
        clean_q = (query or "").strip()
        if clean_q:
            escaped = clean_q.replace("\\", "\\\\").replace("'", "\\'")
            q_parts.append(f"name contains '{escaped}'")
        params = urllib.parse.urlencode(
            {
                "q": " and ".join(q_parts),
                "pageSize": str(bounded),
                "fields": "files(id,name,mimeType,modifiedTime,size)",
                "orderBy": "modifiedTime desc",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
        )
        drive_data = self._get_json(f"{DRIVE_API_BASE}/files?{params}")
        colab_files = [
            {
                "id": str(f.get("id") or ""),
                "name": str(f.get("name") or ""),
                "mimeType": str(f.get("mimeType") or ""),
                "modifiedTime": str(f.get("modifiedTime") or ""),
            }
            for f in (drive_data.get("files") or [])
            if isinstance(f, Mapping)
        ]

        vertex_instances: List[Dict[str, str]] = []
        proj = (project_id or self.config.cloud_project or "").strip()
        vertex_error: Optional[str] = None
        if proj and re.match(r"^[a-z][a-z0-9\-]{3,62}$", proj):
            loc = location.strip() if location.strip() else "-"
            v_url = (
                f"{NOTEBOOKS_API_BASE}/projects/{urllib.parse.quote(proj)}"
                f"/locations/{urllib.parse.quote(loc)}/instances"
            )
            try:
                v_data = self._get_json(v_url)
                for inst in v_data.get("instances") or []:
                    if isinstance(inst, Mapping):
                        vertex_instances.append(
                            {
                                "name": str(inst.get("name") or ""),
                                "state": str(inst.get("state") or ""),
                                "machineType": str(inst.get("machineType") or ""),
                                "updateTime": str(inst.get("updateTime") or ""),
                            }
                        )
            except GoogleReadonlyError as exc:
                vertex_error = str(exc)

        return {
            "schema": "osiris.google-notebooks-list.v1",
            "colab_drive_notebooks": colab_files,
            "vertex_project": proj or None,
            "vertex_instances": vertex_instances,
            "vertex_note": vertex_error,
        }

    def list_gmail_messages(self, query: str = "", max_results: int = 10) -> List[Dict[str, str]]:
        bounded = max(1, min(int(max_results), 25))
        params: Dict[str, str] = {"maxResults": str(bounded)}
        if (query or "").strip():
            params["q"] = query.strip()
        url = f"{GMAIL_API_BASE}/users/me/messages?{urllib.parse.urlencode(params)}"
        listing = self._get_json(url)
        stubs = listing.get("messages")
        if not isinstance(stubs, list):
            return []
        results: List[Dict[str, str]] = []
        for item in stubs[:bounded]:
            if not isinstance(item, Mapping) or not item.get("id"):
                continue
            mid = str(item["id"])
            meta_url = (
                f"{GMAIL_API_BASE}/users/me/messages/{urllib.parse.quote(mid)}"
                "?format=metadata&metadataHeaders=Subject&metadataHeaders=From&metadataHeaders=Date"
            )
            meta = self._get_json(meta_url)
            headers_map: Dict[str, str] = {}
            payload = meta.get("payload")
            if isinstance(payload, Mapping) and isinstance(payload.get("headers"), list):
                for h in payload["headers"]:
                    if isinstance(h, Mapping):
                        hname = str(h.get("name") or "").lower()
                        headers_map[hname] = str(h.get("value") or "")
            snippet_clean, _ = scrub_secrets(str(meta.get("snippet") or ""))
            subj_clean, _ = scrub_secrets(headers_map.get("subject", "(no subject)"))
            results.append(
                {
                    "id": mid,
                    "threadId": str(meta.get("threadId") or ""),
                    "subject": subj_clean,
                    "from": headers_map.get("from", ""),
                    "date": headers_map.get("date", ""),
                    "snippet": snippet_clean,
                }
            )
        return results

    def ingest_gmail_message(
        self,
        message_id: str,
        *,
        osiris_home: Optional[Path | str] = None,
        index_in_knowledge: bool = False,
    ) -> Dict[str, Any]:
        clean_id = (message_id or "").strip()
        if not clean_id or not re.match(r"^[A-Za-z0-9_\-]{3,128}$", clean_id):
            raise GoogleReadonlyError(f"Invalid Gmail messageId {message_id!r}")
        msg_url = f"{GMAIL_API_BASE}/users/me/messages/{urllib.parse.quote(clean_id)}?format=full"
        msg = self._get_json(msg_url)
        payload = msg.get("payload") if isinstance(msg.get("payload"), Mapping) else {}
        headers_map: Dict[str, str] = {}
        if isinstance(payload.get("headers"), list):
            for h in payload["headers"]:
                if isinstance(h, Mapping):
                    headers_map[str(h.get("name") or "").lower()] = str(h.get("value") or "")

        subject_raw = headers_map.get("subject", f"Gmail {clean_id}")
        from_raw = headers_map.get("from", "")
        date_raw = headers_map.get("date", "")
        body_raw = _extract_gmail_body(payload) or str(msg.get("snippet") or "")

        composed = (
            f"# {subject_raw}\n\n"
            f"- Gmail Message ID: `{clean_id}`\n"
            f"- From: {from_raw}\n"
            f"- Date: {date_raw}\n\n"
            f"{body_raw.strip()}\n"
        )
        scrubbed_md, redaction_count = scrub_secrets(composed)
        scrubbed_bytes = scrubbed_md.encode("utf-8")

        ingested = artifact_ingest.ingest_bytes_artifact(
            scrubbed_bytes,
            source_name=f"gmail-{clean_id}.md",
            transport="google_gmail_readonly",
            owner="operator",
            artifact_kind="retrieval_note",
            osiris_home=osiris_home,
        )

        note_info: Optional[Dict[str, str]] = None
        if index_in_knowledge:
            state_root = artifact_ingest.resolve_state_root(osiris_home)
            subj_clean, _ = scrub_secrets(subject_raw)
            note_info = index_retrieval_note(
                living_home=str(state_root / "living"),
                artifact_sha256=ingested.sha256,
                title=f"Gmail: {subj_clean}",
                markdown_content=scrubbed_md,
                transport="google_gmail_readonly",
            )

        return {
            "schema": "osiris.google-gmail-ingest.v1",
            "message_id": clean_id,
            "subject": scrub_secrets(subject_raw)[0],
            "from": from_raw,
            "date": date_raw,
            "redactions_applied": redaction_count,
            "artifact_sha256": ingested.sha256,
            "manifest_sha256": ingested.manifest_sha256,
            "byte_length": ingested.byte_length,
            "estimated_tokens": ingested.estimated_tokens,
            "learnable": ingested.learnable,
            "training_eligible": ingested.training_eligible,
            "knowledge_note": note_info,
            "preview_excerpt": scrubbed_md[:1200],
        }


def parsed_path(url: str) -> str:
    p = urllib.parse.urlparse(url)
    return f"{p.hostname}{p.path}"


# ---------------------------------------------------------------------------
# Built-in JSON-RPC 2.0 MCP Stdio Server (`osiris-google-readonly`)
# ---------------------------------------------------------------------------

MCP_TOOLS_SPEC: List[Dict[str, Any]] = [
    {
        "name": "google_auth_status",
        "description": (
            "Check OSIRIS Google OAuth 2.0 read-only credential presence and SHA-256[:10] "
            "fingerprints without exposing secret values."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "google_drive_search",
        "description": "Search Google Drive files and documents (read-only, trashed=false).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional filename substring query."},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "google_drive_ingest",
        "description": (
            "Read a Google Drive file, Google Doc, or .ipynb Colab notebook, scrub any secret tokens, "
            "store byte-exact content + RFC 8785 manifest in $OSIRIS_HOME/artifacts/ingest/ "
            "(learnable=false, training_eligible=false), and optionally index into OSIRIS Knowledge."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "description": "Google Drive file ID."},
                "index_in_knowledge": {
                    "type": "boolean",
                    "default": True,
                    "description": "When true, register an active retrieval note in notes.jsonl.",
                },
            },
            "required": ["file_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "google_notebooks_list",
        "description": "List Colab .ipynb notebooks on Google Drive and optional GCP Vertex AI Notebook instances.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional notebook title filter."},
                "project_id": {"type": "string", "description": "Optional GCP project ID for Vertex AI Notebooks."},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "google_gmail_search",
        "description": "Search Gmail messages read-only (returns subject, sender, date, and secret-scrubbed snippet).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Gmail search query (e.g. 'from:arxiv OR quantum')."},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 25, "default": 10},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "google_gmail_read",
        "description": (
            "Read a Gmail message read-only, scrub credential tokens, losslessly archive in "
            "$OSIRIS_HOME/artifacts/ingest/, and optionally index into OSIRIS Knowledge."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "Gmail message ID."},
                "index_in_knowledge": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, register an active retrieval note in notes.jsonl.",
                },
            },
            "required": ["message_id"],
            "additionalProperties": False,
        },
    },
]


def handle_mcp_request(
    req: Mapping[str, Any],
    *,
    osiris_home: Optional[Path | str] = None,
    transport: HttpTransport = default_http_transport,
) -> Optional[Dict[str, Any]]:
    method = str(req.get("method") or "")
    has_id = "id" in req
    req_id = req.get("id")

    if not has_id or method.startswith("notifications/"):
        return None

    if method == "initialize":
        params = req.get("params") if isinstance(req.get("params"), Mapping) else {}
        client_proto = str(params.get("protocolVersion") or "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "osiris-google-readonly", "version": "1.0.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS_SPEC}}

    if method == "tools/call":
        params = req.get("params") if isinstance(req.get("params"), Mapping) else {}
        tname = str(params.get("name") or "")
        targs = params.get("arguments") if isinstance(params.get("arguments"), Mapping) else {}
        try:
            cfg = load_google_auth_config(osiris_home=osiris_home)
            client = GoogleReadonlyClient(cfg, transport=transport)
            if tname == "google_auth_status":
                out_obj: Any = cfg.safe_fingerprint_summary()
            elif tname == "google_drive_search":
                out_obj = {
                    "files": client.list_drive_files(
                        query=str(targs.get("query") or ""),
                        page_size=int(targs.get("page_size") or 20),
                    )
                }
            elif tname == "google_drive_ingest":
                out_obj = client.ingest_drive_file(
                    str(targs.get("file_id") or ""),
                    osiris_home=osiris_home,
                    index_in_knowledge=bool(targs.get("index_in_knowledge", True)),
                )
            elif tname == "google_notebooks_list":
                out_obj = client.list_notebooks(
                    query=str(targs.get("query") or ""),
                    project_id=str(targs.get("project_id") or "") or None,
                    page_size=int(targs.get("page_size") or 20),
                )
            elif tname == "google_gmail_search":
                out_obj = {
                    "messages": client.list_gmail_messages(
                        query=str(targs.get("query") or ""),
                        max_results=int(targs.get("max_results") or 10),
                    )
                }
            elif tname == "google_gmail_read":
                out_obj = client.ingest_gmail_message(
                    str(targs.get("message_id") or ""),
                    osiris_home=osiris_home,
                    index_in_knowledge=bool(targs.get("index_in_knowledge", False)),
                )
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool {tname!r}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(out_obj, indent=2, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except (GoogleReadonlyError, artifact_ingest.ArtifactIngestError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_mcp_stdio_server(
    in_stream: Optional[io.BufferedReader] = None,
    out_stream: Optional[io.BufferedWriter] = None,
    *,
    osiris_home: Optional[Path | str] = None,
    transport: HttpTransport = default_http_transport,
) -> int:
    """Serve MCP JSON-RPC 2.0 over stdio (auto-detects newline JSON-RPC vs Content-Length framing)."""
    reader = sys.stdin.buffer if in_stream is None else in_stream
    writer = sys.stdout.buffer if out_stream is None else out_stream

    while True:
        first_line = reader.readline()
        if not first_line:
            break
        stripped = first_line.strip()
        if not stripped:
            continue

        use_content_length = False
        if stripped.lower().startswith(b"content-length:"):
            use_content_length = True
            length_val = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr_line = reader.readline()
                if not hdr_line or not hdr_line.strip():
                    break
            raw_payload = reader.read(length_val)
        else:
            raw_payload = stripped

        try:
            req_obj = json.loads(raw_payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            resp_err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
            _write_mcp_frame(writer, resp_err, use_content_length)
            continue

        if not isinstance(req_obj, Mapping):
            continue

        resp_obj = handle_mcp_request(req_obj, osiris_home=osiris_home, transport=transport)
        if resp_obj is not None:
            _write_mcp_frame(writer, resp_obj, use_content_length)
    return 0


def _write_mcp_frame(writer: Any, payload: Mapping[str, Any], use_content_length: bool) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        writer.write(header + encoded)
    else:
        writer.write(encoded + b"\n")
    writer.flush()


# ---------------------------------------------------------------------------
# REPL & CLI Commands (`osiris google ...` and `/google ...`)
# ---------------------------------------------------------------------------


def run_repl_command(
    rest_arg: str,
    *,
    living_home: Optional[str] = None,
    transport: HttpTransport = default_http_transport,
) -> str:
    osiris_home: Optional[str] = str(Path(living_home).parent) if living_home else None
    tokens = [t for t in (rest_arg or "").strip().split() if t]
    sub = tokens[0].lower() if tokens else "status"
    index_flag = "--index" in tokens
    clean_args = [t for t in tokens[1:] if t != "--index"]

    cfg = load_google_auth_config(osiris_home=osiris_home)
    if sub == "status":
        summary = cfg.safe_fingerprint_summary()
        lines = [
            f"[OSIRIS] Google Read-Only Connector ({summary['auth_mode']})",
            f"  configured : {summary['configured']}",
            f"  env_file   : {summary['env_file_path']} (present={summary['env_file_present']})",
            f"  gcloud_adc : {summary['adc_file_path'] or 'none'} (present={summary['adc_present']})",
        ]
        for k, meta in summary["credentials"].items():
            if meta["present"]:
                lines.append(f"  {k:<22}: present (len={meta['length']}, sha256[:10]={meta['sha256_prefix10']})")
            else:
                lines.append(f"  {k:<22}: unset")
        lines.append(
            "  commands   : /google status | drive [q] | ingest-drive <id> [--index] | "
            "notebooks [q] | gmail [q] | ingest-gmail <id> [--index]"
        )
        return "\n".join(lines)

    client = GoogleReadonlyClient(cfg, transport=transport)
    try:
        if sub in ("drive", "drive-list"):
            files = client.list_drive_files(query=" ".join(clean_args))
            if not files:
                return "[OSIRIS] Google Drive: 0 matching files."
            rows = ["[OSIRIS] Google Drive (read-only):"]
            for f in files:
                flag = " [SECRET-BLOCKED]" if f["blocked_secret_name"] else ""
                rows.append(f"  {f['id']}  {f['name']}  ({f['mimeType']}){flag}")
            return "\n".join(rows)

        if sub in ("ingest-drive", "drive-ingest"):
            if not clean_args:
                return "[!] Usage: /google ingest-drive <file_id> [--index]"
            res = client.ingest_drive_file(
                clean_args[0],
                osiris_home=osiris_home,
                index_in_knowledge=index_flag,
            )
            note_msg = (
                f"indexed -> {res['knowledge_note']['note_id']}"
                if res["knowledge_note"]
                else "not indexed (pass --index to add to Knowledge)"
            )
            return (
                f"[OSIRIS] Ingested Google Drive artifact {res['name']!r}\n"
                f"  artifact_sha256 : {res['artifact_sha256']}\n"
                f"  manifest_sha256 : {res['manifest_sha256']}\n"
                f"  bytes / tokens  : {res['byte_length']:,} B / ~{res['estimated_tokens']:,} tok "
                f"(redactions={res['redactions_applied']}, learnable=False)\n"
                f"  knowledge       : {note_msg}"
            )

        if sub in ("notebooks", "notebooks-list"):
            nb = client.list_notebooks(query=" ".join(clean_args))
            rows = [f"[OSIRIS] Colab / Drive Notebooks ({len(nb['colab_drive_notebooks'])}):"]
            for f in nb["colab_drive_notebooks"]:
                rows.append(f"  {f['id']}  {f['name']}  ({f['modifiedTime']})")
            if nb["vertex_project"]:
                rows.append(f"Vertex AI Notebooks ({nb['vertex_project']}): {len(nb['vertex_instances'])}")
                for inst in nb["vertex_instances"]:
                    rows.append(f"  {inst['name']}  [{inst['state']}]")
            return "\n".join(rows)

        if sub in ("gmail", "gmail-list"):
            msgs = client.list_gmail_messages(query=" ".join(clean_args))
            if not msgs:
                return "[OSIRIS] Gmail (read-only): 0 matching messages."
            rows = ["[OSIRIS] Gmail (read-only):"]
            for m in msgs:
                rows.append(f"  {m['id']}  {m['date']}  {m['subject']}  ({m['from']})")
            return "\n".join(rows)

        if sub in ("ingest-gmail", "gmail-ingest"):
            if not clean_args:
                return "[!] Usage: /google ingest-gmail <message_id> [--index]"
            res = client.ingest_gmail_message(
                clean_args[0],
                osiris_home=osiris_home,
                index_in_knowledge=index_flag,
            )
            note_msg = (
                f"indexed -> {res['knowledge_note']['note_id']}"
                if res["knowledge_note"]
                else "not indexed (pass --index to add to Knowledge)"
            )
            return (
                f"[OSIRIS] Ingested Gmail message {res['subject']!r}\n"
                f"  artifact_sha256 : {res['artifact_sha256']}\n"
                f"  bytes / tokens  : {res['byte_length']:,} B / ~{res['estimated_tokens']:,} tok "
                f"(redactions={res['redactions_applied']}, learnable=False)\n"
                f"  knowledge       : {note_msg}"
            )
    except (GoogleReadonlyError, artifact_ingest.ArtifactIngestError) as exc:
        return f"[!] Google read-only connector error: {exc}"

    return (
        "[!] Unknown /google subcommand. Try: status, drive, ingest-drive, "
        "notebooks, gmail, ingest-gmail"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if "--mcp-stdio" in raw_args or (raw_args and raw_args[0] == "mcp"):
        return run_mcp_stdio_server()

    parser = argparse.ArgumentParser(
        prog="osiris google",
        description="Read-only Google Drive, Notebooks, and Gmail knowledge connector",
    )
    parser.add_argument(
        "subcommand",
        nargs="?",
        default="status",
        choices=[
            "status",
            "drive",
            "drive-list",
            "ingest-drive",
            "drive-ingest",
            "notebooks",
            "notebooks-list",
            "gmail",
            "gmail-list",
            "ingest-gmail",
            "gmail-ingest",
            "mcp",
        ],
    )
    parser.add_argument("rest", nargs="*", help="Query string or Drive/Gmail ID")
    parser.add_argument("--index", action="store_true", help="Register as an active retrieval note in notes.jsonl")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output for status")
    parser.add_argument("--home", default=None, help="Override $OSIRIS_HOME state root")
    ns = parser.parse_args(raw_args)

    if ns.subcommand == "mcp":
        return run_mcp_stdio_server(osiris_home=ns.home)

    if ns.subcommand == "status" and ns.as_json:
        cfg = load_google_auth_config(osiris_home=ns.home)
        print(json.dumps(cfg.safe_fingerprint_summary(), indent=2, ensure_ascii=False))
        return 0

    living_home = str(artifact_ingest.resolve_state_root(ns.home) / "living") if ns.home else None
    parts = [ns.subcommand] + list(ns.rest)
    if ns.index:
        parts.append("--index")
    out = run_repl_command(" ".join(parts), living_home=living_home)
    print(out)
    return 1 if out.startswith("[!]") else 0


if __name__ == "__main__":
    sys.exit(main())
