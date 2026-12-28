import asyncio
import ipaddress
import logging
import shutil
import socket
from urllib.parse import urlparse

from .config import settings

logger = logging.getLogger("shared-research.blood-browser")

_BLOOD_SEMAPHORE = asyncio.Semaphore(1)

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "host.docker.internal",
    "gateway.docker.internal",
    "metadata.google.internal",
    "metadata",
    "shared-postgres",
    "shared-minio",
    "shared-searxng",
    "shared-nginx",
    "shared-research",
    "shared-portainer",
    "core-hub",
    "core-hub-backend",
    "core-hub-frontend",
}


def is_safe_public_url(url: str) -> bool:
    """Strict SSRF guard: only allow public HTTP/HTTPS URLs resolving to non-private IPs."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False

    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host:
        return False
    if host in _BLOCKED_HOSTNAMES or host.endswith((".local", ".internal", ".localhost")):
        return False

    try:
        addr_infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except Exception:
        return False

    if not addr_infos:
        return False

    for info in addr_infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
        # Block CGNAT 100.64.0.0/10
        if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
            return False

    return True


def is_blood_browser_available() -> bool:
    """Return True if Blood Browser fallback is enabled and binary is executable on PATH."""
    if not settings.BLOOD_BROWSER_ENABLED:
        return False
    return shutil.which(settings.BLOOD_BROWSER_BIN) is not None


async def render_html_with_blood(url: str) -> str | None:
    """
    Tier-2 JS renderer using Blood Browser (~30-60 MB RAM, no Chromium).
    Strictly guarded by SSRF validation, Semaphore(1), and hard timeout with process cleanup.
    Always returns None on any error so callers gracefully fall back to httpx + SearXNG.
    """
    if not is_blood_browser_available():
        return None
    if not is_safe_public_url(url):
        logger.warning("Blood Browser blocked unsafe/internal URL: %s", url)
        return None

    async with _BLOOD_SEMAPHORE:
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                settings.BLOOD_BROWSER_BIN,
                "html",
                url.strip(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=settings.BLOOD_BROWSER_TIMEOUT,
            )
            if proc.returncode != 0:
                err_msg = (stderr or b"").decode("utf-8", errors="ignore").strip()[:200]
                logger.info("Blood Browser non-zero exit (%s) for %s: %s", proc.returncode, url, err_msg)
                return None

            html = (stdout or b"")[: settings.MAX_HTML_BYTES].decode("utf-8", errors="ignore").strip()
            if len(html) < 200:
                return None
            return html
        except asyncio.TimeoutError:
            logger.info("Blood Browser timed out after %.1fs for %s", settings.BLOOD_BROWSER_TIMEOUT, url)
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            return None
        except Exception as exc:
            logger.info("Blood Browser fallback skipped for %s: %s", url, exc)
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            return None
