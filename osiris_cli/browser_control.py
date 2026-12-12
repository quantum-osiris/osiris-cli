"""Browser control and navigation for OSIRIS.

Drives the operator's real Windows Chrome (or Edge) in headless mode through
``powershell.exe`` interop, so OSIRIS running under WSL can open a page and read
it without a new Python dependency and without opening a network port.

The utility is intentionally small and fail-closed:

* only ``http``/``https`` URLs are accepted;
* the browser binary is discovered on the Windows side, never guessed;
* a missing ``powershell.exe`` (e.g. Node Alpha/Termux) returns a clear error.

Public API:
    open_url(url, *, timeout=90) -> BrowseResult
    screenshot(url, path, *, timeout=120) -> BrowseResult
    run_command(args) -> str          # the ``/browse`` REPL handler
"""
from __future__ import annotations

import base64
import html
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Optional

_MAX_TEXT = 8000

# Runs on the Windows side. The URL and mode arrive as environment variables so
# nothing the operator pastes can be re-parsed as PowerShell.
_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$url  = __OSIRIS_URL__
$mode = __OSIRIS_MODE__
$chrome = $null
foreach ($p in @($env:OSIRIS_CHROME,
                 'C:\Program Files\Google\Chrome\Application\chrome.exe',
                 'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
                 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
                 'C:\Program Files\Microsoft\Edge\Application\msedge.exe')) {
    if ($p -and (Test-Path -LiteralPath $p)) { $chrome = $p; break }
}
if (-not $chrome) { Write-Output 'OSIRIS_BROWSE_ERR no Chrome or Edge found on Windows'; exit 3 }
$id   = [guid]::NewGuid().ToString('N')
$prof = Join-Path $env:TEMP "osiris-browse-$id-profile"
$err  = Join-Path $env:TEMP "osiris-browse-$id.err"
if ($mode -eq 'shot') {
    $out  = Join-Path $env:TEMP "osiris-browse-$id.png"
    $sink = Join-Path $env:TEMP "osiris-browse-$id.stdout"
    $argv = @('--headless=new','--disable-gpu','--no-first-run','--hide-scrollbars','--window-size=1366,2200',"--user-data-dir=$prof","--screenshot=$out",$url)
    $p = Start-Process -FilePath $chrome -ArgumentList $argv -RedirectStandardOutput $sink -RedirectStandardError $err -NoNewWindow -Wait -PassThru
} else {
    $out  = Join-Path $env:TEMP "osiris-browse-$id.html"
    $argv = @('--headless=new','--disable-gpu','--no-first-run',"--user-data-dir=$prof",'--dump-dom',$url)
    $p = Start-Process -FilePath $chrome -ArgumentList $argv -RedirectStandardOutput $out -RedirectStandardError $err -NoNewWindow -Wait -PassThru
}
Remove-Item -LiteralPath $prof -Recurse -Force -ErrorAction SilentlyContinue
if (-not (Test-Path -LiteralPath $out)) {
    $detail = ''
    if (Test-Path -LiteralPath $err) { $detail = (Get-Content -LiteralPath $err -Raw -ErrorAction SilentlyContinue) }
    Write-Output ('OSIRIS_BROWSE_ERR chrome exit ' + $p.ExitCode + ' ' + $detail)
    exit 4
}
Write-Output $out
"""


@dataclass
class BrowseResult:
    ok: bool
    url: str
    title: str = ""
    text: str = ""
    path: str = ""
    size: int = 0
    error: str = ""


def _powershell() -> Optional[str]:
    for name in ("powershell.exe", "pwsh.exe", "powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _to_wsl(path: str) -> str:
    try:
        run = subprocess.run(["wslpath", "-u", path], capture_output=True, text=True, timeout=15)
        if run.returncode == 0 and run.stdout.strip():
            return run.stdout.strip()
    except Exception:
        pass
    match = re.match(r"^([A-Za-z]):\\(.*)$", path)
    if match:
        return "/mnt/" + match.group(1).lower() + "/" + match.group(2).replace("\\", "/")
    return path


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _normalize_url(url: str) -> Optional[str]:
    url = (url or "").strip()
    if not url:
        return None
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url
    if not re.match(r"^https?://", url, re.I):
        return None
    if re.search(r"[\"'`\x00-\x1f\x7f]", url):
        return None
    return url


def _title(doc: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", doc, re.I | re.S)
    return html.unescape(match.group(1)).strip() if match else ""


def _visible_text(doc: str) -> str:
    doc = re.sub(r"<script[\s\S]*?</script>", " ", doc, flags=re.I)
    doc = re.sub(r"<style[\s\S]*?</style>", " ", doc, flags=re.I)
    doc = re.sub(r"<!--[\s\S]*?-->", " ", doc)
    doc = re.sub(r"<br\s*/?>", "\n", doc, flags=re.I)
    doc = re.sub(r"</(p|div|li|h[1-6]|tr|article|section|header|footer)>", "\n", doc, flags=re.I)
    doc = re.sub(r"<[^>]+>", " ", doc)
    doc = html.unescape(doc)
    lines = [re.sub(r"\s+", " ", line).strip() for line in doc.splitlines()]
    return "\n".join(line for line in lines if line)


def _run(url: str, mode: str, timeout: int) -> tuple[bool, str, str]:
    ps = _powershell()
    if ps is None:
        return False, "", ("browser control needs Windows PowerShell (powershell.exe); "
                           "not found on PATH (Node Beta / WSL only)")
    script = (_PS_SCRIPT
              .replace("__OSIRIS_URL__", _ps_quote(url))
              .replace("__OSIRIS_MODE__", _ps_quote(mode)))
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        proc = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "", f"browser timed out after {timeout}s"
    except Exception as exc:  # noqa: BLE001
        return False, "", f"could not launch {os.path.basename(ps)}: {exc}"
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        err = [line for line in (proc.stderr or "").splitlines() if line.strip()]
        return False, "", (err[-1] if err else "browser produced no output")
    last = lines[-1]
    if last.startswith("OSIRIS_BROWSE_ERR"):
        return False, "", (last[len("OSIRIS_BROWSE_ERR"):].strip() or "browser error")
    return True, _to_wsl(last), ""


def open_url(url: str, *, timeout: int = 90) -> BrowseResult:
    """Open *url* in headless Chrome and return its title and visible text."""
    norm = _normalize_url(url)
    if norm is None:
        return BrowseResult(False, url, error="not an http(s) URL")
    ok, path, err = _run(norm, "dom", timeout)
    if not ok:
        return BrowseResult(False, norm, error=err)
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            doc = handle.read()
    except Exception as exc:  # noqa: BLE001
        return BrowseResult(False, norm, error=f"could not read page: {exc}")
    finally:
        try:
            os.remove(path)
        except Exception:
            pass
    return BrowseResult(True, norm, title=_title(doc), text=_visible_text(doc)[:_MAX_TEXT], size=len(doc))


def screenshot(url: str, dest: str, *, timeout: int = 120) -> BrowseResult:
    """Screenshot *url* to *dest* (a WSL path) with headless Chrome."""
    norm = _normalize_url(url)
    if norm is None:
        return BrowseResult(False, url, error="not an http(s) URL")
    ok, path, err = _run(norm, "shot", timeout)
    if not ok:
        return BrowseResult(False, norm, error=err)
    target = os.path.abspath(os.path.expanduser(dest))
    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        shutil.copyfile(path, target)
        size = os.path.getsize(target)
    except Exception as exc:  # noqa: BLE001
        return BrowseResult(False, norm, error=f"could not save screenshot: {exc}")
    finally:
        try:
            os.remove(path)
        except Exception:
            pass
    return BrowseResult(True, norm, path=target, size=size)


def run_command(args: str) -> str:
    """REPL handler for ``/browse <url>`` and ``/browse --shot <path> <url>``."""
    text = (args or "").strip()
    if not text:
        return "Usage: /browse <https://url>  |  /browse --shot <path.png> <url>"
    if text.startswith("--shot"):
        rest = text[len("--shot"):].strip()
        bits = rest.split(None, 1)
        if len(bits) < 2:
            return "Usage: /browse --shot <path.png> <url>"
        result = screenshot(bits[1].strip(), bits[0])
        if not result.ok:
            return f"browse failed: {result.error}"
        return f"browser: {result.url}\nscreenshot: {result.path} ({result.size:,} bytes)"
    result = open_url(text.split()[0])
    if not result.ok:
        return f"browse failed: {result.error}"
    header = (f"browser: {result.url}\n"
              f"title:   {result.title or '(no title)'}\n"
              f"read:    {result.size:,} bytes of HTML")
    return header + "\n" + "-" * 60 + "\n" + (result.text or "(no visible text)")
