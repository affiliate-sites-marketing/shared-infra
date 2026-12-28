import logging
from typing import Optional

from .blood_browser import is_safe_public_url
from .config import settings

logger = logging.getLogger("shared-research.stealth-http")

try:
    from curl_cffi.requests import AsyncSession as _CurlAsyncSession
except Exception:
    _CurlAsyncSession = None  # type: ignore


def is_stealth_http_available() -> bool:
    return _CurlAsyncSession is not None


async def stealth_fetch(url: str, timeout: float = 10.0) -> Optional[tuple[int, str, str]]:
    """
    Fetch URL impersonating real Chrome TLS/HTTP2 fingerprint (JA3/JA4) via curl_cffi.
    Bypasses basic Cloudflare/Shopify 403 blocks that reject Python httpx, in ~0.8s with 0 browser RAM.
    Returns (status_code, final_url, html_text) or None on failure / unsafe URL.
    """
    if _CurlAsyncSession is None:
        return None
    if not is_safe_public_url(url):
        logger.warning("Stealth HTTP blocked unsafe/internal URL: %s", url)
        return None
    try:
        async with _CurlAsyncSession(impersonate="chrome") as session:
            resp = await session.get(url.strip(), timeout=timeout, allow_redirects=True)
            html = (resp.text or "")[: settings.MAX_HTML_BYTES]
            return int(resp.status_code), str(resp.url or url), html
    except Exception as exc:
        logger.info("Stealth HTTP fetch skipped for %s: %s", url, exc)
        return None
