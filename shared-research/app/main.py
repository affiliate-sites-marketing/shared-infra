from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .blood_browser import is_blood_browser_available, render_html_with_blood
from .cleaner import extract_clean_article, is_captcha_or_blocked
from .stealth_http import is_stealth_http_available, stealth_fetch
from .config import settings
from .crypto import encrypt_aes_gcm
from .db import db
from .worker import HEADERS, worker


@asynccontextmanager
async def lifespan(app_inst: FastAPI):
    app_inst.state.http_client = httpx.AsyncClient(
        follow_redirects=True,
        timeout=15.0,
        headers=HEADERS,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=8),
    )
    await db.init()
    worker.start()
    try:
        yield
    finally:
        await worker.stop()
        await app_inst.state.http_client.aclose()
        await db.close()


app = FastAPI(title="shared-research", version="1.0.0", lifespan=lifespan)


class EnqueueJobRequest(BaseModel):
    external_job_id: str = Field(..., min_length=1, max_length=80)
    site_slug: str = Field(..., min_length=1, max_length=64)
    job_type: str = "BRAND_LAUNCH"
    priority: int = 5
    store_name: str = ""
    affiliate_url: str = ""
    source_url: str = ""
    target_keyword: str = ""
    store_exists: bool = False
    coupon_count: int = 4
    review_count: int = 1
    model: str = "gpt-6-luna"
    action_tag: str = "post_writer"
    prompt_settings: dict[str, Any] = Field(default_factory=dict)
    manual_offers: list[dict[str, Any]] = Field(default_factory=list)
    existing_internal_links: list[dict[str, str]] = Field(default_factory=list)
    include_social: bool = False
    social_platforms: list[str] = Field(default_factory=list)
    social_voice_overrides: dict[str, str] = Field(default_factory=dict)
    site_api_key: str = ""
    callback_url: str | None = None


class ExtractRequest(BaseModel):
    url: str = Field(..., min_length=8)


@app.get("/health")
async def health() -> dict[str, Any]:
    stats = await db.queue_stats()
    return {
        "status": "ok",
        "blood_browser_ready": is_blood_browser_available(),
        "stealth_http_ready": is_stealth_http_available(),
        "queue": stats,
    }


@app.post("/v1/jobs", status_code=202)
async def enqueue_job(req: EnqueueJobRequest) -> dict[str, Any]:
    enc_key = encrypt_aes_gcm(req.site_api_key, settings.AES_KEY_SECRET) if req.site_api_key else ""
    payload = req.model_dump(exclude={"site_api_key"})
    job_id = await db.enqueue_job(
        external_job_id=req.external_job_id,
        site_slug=req.site_slug,
        job_type=req.job_type,
        priority=req.priority,
        input_payload=payload,
        encrypted_site_key=enc_key,
        callback_url=req.callback_url,
    )
    return {"job_id": job_id, "status": "PENDING"}


@app.get("/v1/jobs/{job_id}")
async def get_job(job_id: int) -> dict[str, Any]:
    job = await db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.post("/v1/extract")
async def extract_single_url(req: ExtractRequest) -> dict[str, Any]:
    client: httpx.AsyncClient = app.state.http_client
    try:
        resp = await client.get(req.url, timeout=10.0)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch URL: {e}")
    html = resp.text[: settings.MAX_HTML_BYTES]
    if is_captcha_or_blocked(html, resp.status_code):
        stealth = await stealth_fetch(req.url, timeout=10.0)
        if stealth and not is_captcha_or_blocked(stealth[2], stealth[0]):
            return extract_clean_article(stealth[2], stealth[1])
        rendered = await render_html_with_blood(req.url)
        if rendered and not is_captcha_or_blocked(rendered, 200):
            return extract_clean_article(rendered, req.url)
        raise HTTPException(status_code=422, detail="Target URL returned CAPTCHA or blocked access")
    parsed = extract_clean_article(html, str(resp.url))
    if parsed.get("word_count", 0) < 120 or not parsed.get("images"):
        rendered = await render_html_with_blood(str(resp.url))
        if rendered and not is_captcha_or_blocked(rendered, 200):
            js_parsed = extract_clean_article(rendered, str(resp.url))
            if js_parsed.get("word_count", 0) > parsed.get("word_count", 0) or (
                not parsed.get("images") and js_parsed.get("images")
            ):
                merged_imgs = list(dict.fromkeys([*(js_parsed.get("images") or []), *(parsed.get("images") or [])]))
                js_parsed["images"] = merged_imgs[:12]
                return js_parsed
    return parsed
