import asyncio
import json
import logging
import random
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from .blood_browser import render_html_with_blood
from .cleaner import distill_with_bm25, extract_clean_article, is_captcha_or_blocked
from .stealth_http import stealth_fetch
from .config import settings
from .crypto import decrypt_aes_gcm, sign_callback_hmac
from .db import db
from .semantic import compute_similarities

logger = logging.getLogger("shared-research.worker")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# Skip video/social/marketplace/coupon-spam domains that lack real editorial review content
BLOCKED_DOMAINS = {
    "youtube.com", "youtu.be", "tiktok.com", "facebook.com", "instagram.com",
    "pinterest.com", "twitter.com", "x.com", "linkedin.com", "quora.com",
    "amazon.com", "ebay.com", "walmart.com", "target.com", "bestbuy.com",
    "aliexpress.com", "temu.com", "shein.com", "etsy.com", "homedepot.com",
    "lowes.com", "retailmenot.com", "groupon.com", "couponfollow.com",
    "simplycodes.com", "knoji.com", "worthepenny.com", "wethrift.com",
    "trustpilot.com", "bbb.org", "sitejabber.com",
}

# Prioritize trusted US editorial review & tech/consumer news outlets
PREFERRED_DOMAINS = {
    "theverge.com", "tomsguide.com", "techradar.com", "rtings.com",
    "nytimes.com", "cnet.com", "pcmag.com", "engadget.com", "mashable.com",
    "9to5mac.com", "9to5google.com", "androidauthority.com", "zdnet.com",
    "wired.com", "cnn.com", "forbes.com", "businessinsider.com",
    "goodhousekeeping.com", "popularmechanics.com", "caranddriver.com",
    "motortrend.com", "gearpatrol.com", "outdoorgearlab.com", "soundguys.com",
    "notebookcheck.net", "tomshardware.com", "techcrunch.com", "npr.org",
    "reddit.com", "consumerreports.org",
}


def _root_domain(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        parts = host.split(".")
        return ".".join(parts[-2:]) if len(parts) >= 2 else host
    except Exception:
        return ""


def _filter_and_rank_urls(urls: list[str], exclude_url: str = "") -> list[str]:
    """Remove non-editorial/spam domains and rank trusted US editorial/review sources first."""
    exclude_dom = _root_domain(exclude_url) if exclude_url else ""
    tier1: list[str] = []
    tier2: list[str] = []
    seen: set[str] = set()
    for u in urls:
        if not u or u in seen:
            continue
        dom = _root_domain(u)
        if not dom or dom in BLOCKED_DOMAINS:
            continue
        if exclude_dom and dom == exclude_dom:
            continue
        seen.add(u)
        if dom in PREFERRED_DOMAINS:
            tier1.append(u)
        else:
            tier2.append(u)
    return tier1 + tier2


_GENERIC_STOPWORDS = {
    "review", "reviews", "best", "guide", "deal", "deals", "coupon", "coupons",
    "promo", "code", "codes", "discount", "official", "site", "website", "home",
    "shop", "store", "product", "products", "online", "buy", "price", "pros",
    "cons", "alternatives", "comparison", "reddit", "news", "update", "launch",
    "with", "from", "that", "this", "your", "have", "more", "2024", "2025", "2026",
}


def _extract_match_tokens(store_name: str, subject: str, explicit_keyword: str) -> tuple[str, list[str]]:
    brand_norm = re.sub(r"[^a-z0-9\s]", " ", (store_name or "").lower()).strip()
    brand_norm = re.sub(r"\s+", " ", brand_norm)
    combined = f"{subject} {explicit_keyword}".lower()
    raw_tokens = re.findall(r"[a-z0-9]{3,}", combined)
    brand_words = set(brand_norm.split())
    product_tokens: list[str] = []
    for tok in raw_tokens:
        if tok in _GENERIC_STOPWORDS or tok in brand_words:
            continue
        if tok not in product_tokens:
            product_tokens.append(tok)
    return brand_norm, product_tokens[:8]


def _classify_article_relevance(
    art: dict[str, Any],
    url: str,
    brand_norm: str,
    product_tokens: list[str],
) -> tuple[str, int]:
    """Return (tier: 'EXACT'|'RELATED'|'OFF_TOPIC', score)."""
    title_l = re.sub(r"[^a-z0-9\s]", " ", (art.get("title") or "").lower())
    text_l = (art.get("clean_text") or "").lower()
    lead_l = title_l + " " + text_l[:2500]

    brand_in_title = bool(brand_norm and len(brand_norm) >= 3 and brand_norm in title_l)
    brand_mentions = text_l.count(brand_norm) if (brand_norm and len(brand_norm) >= 3) else 0
    token_hits = sum(1 for t in product_tokens if t in lead_l)
    title_token_hits = sum(1 for t in product_tokens if t in title_l)

    domain_bonus = 20 if _root_domain(url) in PREFERRED_DOMAINS else 0

    # Tier 1: EXACT match (brand explicitly reviewed or heavily mentioned with product match)
    if brand_in_title or (brand_mentions >= 2 and (token_hits >= 1 or not product_tokens)) or brand_mentions >= 3:
        score = (60 if brand_in_title else 30) + min(brand_mentions, 6) * 5 + token_hits * 10 + domain_bonus
        return "EXACT", score

    # Tier 2: RELATED category match (only if strong product-keyword overlap in title/lead)
    needed_tokens = max(2, (len(product_tokens) * 3 + 4) // 5) if len(product_tokens) >= 2 else 99
    if token_hits >= needed_tokens and title_token_hits >= 1:
        score = token_hits * 10 + title_token_hits * 8 + domain_bonus
        return "RELATED", score

    return "OFF_TOPIC", 0


class TwoLaneWorker:
    def __init__(self) -> None:
        self.crawl_sem = asyncio.Semaphore(settings.CRAWL_CONCURRENCY)
        self.writer_sem = asyncio.Semaphore(settings.AI_WRITER_CONCURRENCY)
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[Any]] = []

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._poll_loop(), name="job-poller"),
            asyncio.create_task(self._zombie_loop(), name="zombie-sweeper"),
        ]

    async def stop(self) -> None:
        self._stop.set()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _zombie_loop(self) -> None:
        while not self._stop.is_set():
            try:
                recovered = await db.recover_zombie_jobs()
                if recovered > 0:
                    logger.warning("Recovered %d zombie research_jobs", recovered)
            except Exception as e:
                logger.error("Zombie sweep error: %s", e)
            await asyncio.sleep(120)

    async def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = await db.claim_next_pending()
                if job:
                    asyncio.create_task(self._process_job(job))
                    continue
            except Exception as e:
                logger.error("Poll loop error: %s", e)
            await asyncio.sleep(1.5)

    async def _process_job(self, job: dict[str, Any]) -> None:
        job_id = int(job["id"])
        payload = json.loads(job["input_payload"]) if isinstance(job["input_payload"], str) else job["input_payload"]
        callback_url = job.get("callback_url")
        enc_key = job.get("encrypted_site_key") or ""
        site_api_key = decrypt_aes_gcm(enc_key, settings.AES_KEY_SECRET) if enc_key else ""

        try:
            # --- LANE 1: CRAWL & SEARCH (0 credits, Semaphore(1) for SearXNG) ---
            async with self.crawl_sem:
                brief = job.get("research_brief")
                if isinstance(brief, str):
                    brief = json.loads(brief)
                if not brief:
                    brief = await self._run_lane1_research(job_id, payload)
                    if brief.get("needs_manual_input"):
                        await db.update_stage(
                            job_id,
                            status="NEEDS_MANUAL_INPUT",
                            stage="CRAWLING",
                            research_brief=brief,
                            error_code="PRIMARY_URL_BLOCKED",
                            error_message="Primary URL returned CAPTCHA/403; paste text manually.",
                        )
                        await self._send_callback(job_id, callback_url, job["external_job_id"], "NEEDS_MANUAL_INPUT", brief, None, 0)
                        return
                    await db.update_stage(job_id, status="RUNNING", stage="WRITING", research_brief=brief)

            # --- LANE 2: AI WRITER VIA CORE-HUB (Semaphore(2-3)) ---
            async with self.writer_sem:
                result, credits_used, paused_402 = await self._run_lane2_writer(job_id, payload, brief, site_api_key)
                if paused_402:
                    await db.update_stage(
                        job_id,
                        status="PAUSED_OUT_OF_CREDITS",
                        stage="WRITING",
                        credits_charged=credits_used,
                        error_code="OUT_OF_CREDITS",
                        error_message="Core Hub returned 402 Payment Required. Top up credits and resume.",
                    )
                    await self._send_callback(job_id, callback_url, job["external_job_id"], "PAUSED_OUT_OF_CREDITS", brief, None, credits_used)
                    return

                await db.update_stage(
                    job_id,
                    status="COMPLETED",
                    stage="CALLBACK_SENT",
                    result_payload=result,
                    credits_charged=credits_used,
                    wipe_site_key=True,
                )
                await self._send_callback(job_id, callback_url, job["external_job_id"], "COMPLETED", brief, result, credits_used)
        except Exception as e:
            err_msg = (str(e).strip() or f"{type(e).__name__}: AI writer timeout or network error")[:500]
            logger.exception("Job #%d failed: %s", job_id, err_msg)
            await db.update_stage(
                job_id,
                status="FAILED",
                stage="FAILED",
                error_code="WORKER_EXCEPTION",
                error_message=err_msg,
            )
            await self._send_callback(job_id, callback_url, job["external_job_id"], "FAILED", None, None, 0, err_msg)

    @staticmethod
    def _clean_subject_from_crawl(store_name: str, primary_data: dict[str, Any]) -> str:
        """Derive a clean, search-friendly 2-5 word subject from crawled page (0 Credit)."""
        products = primary_data.get("products") or []
        raw_candidate = ""
        if isinstance(products, list) and products:
            first = products[0]
            if isinstance(first, dict):
                raw_candidate = str(first.get("name") or first.get("title") or "").strip()
            elif isinstance(first, str):
                raw_candidate = first.strip()
        if not raw_candidate:
            raw_candidate = str(primary_data.get("title") or "").strip()

        # Take primary segment before | / — / : and remove punctuation that hurts search engines
        seg = re.split(r"\s*[|–—:]\s*", raw_candidate)[0].strip()
        seg = re.sub(r"[^a-zA-Z0-9\s\-]", " ", seg)
        seg = re.sub(r"\s+", " ", seg).strip()
        words = seg.split()[:4]  # keep concise 2-4 words for crisp SearXNG recall
        short_phrase = " ".join(words)
        if len(words) >= 2 and short_phrase.lower() not in {"home", "welcome", "example domain", "official site"}:
            if store_name and store_name.lower() not in short_phrase.lower():
                return f"{store_name} {short_phrase}"[:60].strip()
            return short_phrase[:60]
        return store_name or short_phrase[:60]

    async def _run_lane1_research(self, job_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        job_type = str(payload.get("job_type") or "BRAND_LAUNCH").upper()
        store_name = payload.get("store_name", "").strip()
        target_url = payload.get("affiliate_url") or payload.get("source_url") or ""
        explicit_keyword = (payload.get("target_keyword") or "").strip()

        async with httpx.AsyncClient(follow_redirects=True, timeout=10.0, headers=HEADERS) as client:
            primary_data: dict[str, Any] = {}
            primary_blocked = False
            if target_url:
                try:
                    resp = await client.get(target_url)
                    html = resp.text[: settings.MAX_HTML_BYTES]
                    if is_captcha_or_blocked(html, resp.status_code):
                        # Tier-1.5 Stealth Chrome TLS (curl_cffi) -> Tier-2 Blood Browser JS fallback
                        stealth_res = await stealth_fetch(str(resp.url), timeout=10.0)
                        if stealth_res and not is_captcha_or_blocked(stealth_res[2], stealth_res[0]):
                            primary_data = extract_clean_article(stealth_res[2], stealth_res[1])
                            logger.info(
                                "Job #%d recovered via Stealth Chrome TLS (%d words, %d images)",
                                job_id,
                                primary_data.get("word_count", 0),
                                len(primary_data.get("images", [])),
                            )
                        else:
                            rendered_html = await render_html_with_blood(str(resp.url))
                            if rendered_html and not is_captcha_or_blocked(rendered_html, 200):
                                primary_data = extract_clean_article(rendered_html, str(resp.url))
                                logger.info(
                                    "Job #%d recovered via Blood Browser JS render (%d words, %d images)",
                                    job_id,
                                    primary_data.get("word_count", 0),
                                    len(primary_data.get("images", [])),
                                )
                            else:
                                # For single-article News Rewrite, stop & ask for manual text;
                                # for Brand Launch, fall back gracefully to SearXNG reviews!
                                if job_type == "NEWS_REWRITE":
                                    return {"needs_manual_input": True, "source_url": str(resp.url), "http_status": resp.status_code}
                                primary_blocked = True
                                logger.info("Job #%d primary URL blocked (%s); falling back to SearXNG reviews", job_id, resp.status_code)
                    else:
                        primary_data = extract_clean_article(html, str(resp.url))
                        # If httpx hit a JS-heavy SPA (sparse text or 0 images), enrich with Blood Browser
                        if primary_data.get("word_count", 0) < 120 or not primary_data.get("images"):
                            rendered_html = await render_html_with_blood(str(resp.url))
                            if rendered_html and not is_captcha_or_blocked(rendered_html, 200):
                                js_data = extract_clean_article(rendered_html, str(resp.url))
                                merged_imgs = list(dict.fromkeys([*(js_data.get("images") or []), *(primary_data.get("images") or [])]))
                                if js_data.get("word_count", 0) > primary_data.get("word_count", 0):
                                    js_data["images"] = merged_imgs[:12]
                                    primary_data = js_data
                                elif merged_imgs:
                                    primary_data["images"] = merged_imgs[:12]
                                logger.info(
                                    "Job #%d enriched JS page via Blood Browser (%d words, %d images)",
                                    job_id,
                                    primary_data.get("word_count", 0),
                                    len(primary_data.get("images", [])),
                                )
                except Exception as e:
                    logger.warning("Primary crawl failed for job #%d (%s): %s", job_id, target_url, e)
                    rendered_html = await render_html_with_blood(target_url)
                    if rendered_html and not is_captcha_or_blocked(rendered_html, 200):
                        primary_data = extract_clean_article(rendered_html, target_url)

            # Derive smart search queries from crawled product/title (0 Credit)
            subject = self._clean_subject_from_crawl(store_name, primary_data)
            derived_keyword = explicit_keyword or f"{subject} review"
            page_type = primary_data.get("page_type", "BRAND_HOME")
            is_news_mode = job_type == "NEWS_REWRITE" or bool(re.search(r"\b(news|launch|announced|release|update)\b", derived_keyword, re.I))
            brand_norm, product_tokens = _extract_match_tokens(store_name, subject, explicit_keyword)

            if is_news_mode:
                queries = [f'"{store_name}" {derived_keyword}' if store_name else derived_keyword, f"{subject} news"]
            else:
                queries = []
                if store_name:
                    # Exact quoted brand query FIRST for maximum precision
                    queries.append(f'"{store_name}" {derived_keyword}')
                    queries.append(f'"{store_name}" review pros cons')
                else:
                    queries.append(f"{derived_keyword} pros cons")
                if page_type == "BRAND_HOME":
                    queries.append(f'"{store_name}" reddit review' if store_name else f"{subject} reddit review")
                else:
                    queries.append(f"{subject} review")

            await db.update_stage(job_id, status="RUNNING", stage="SEARCHING")

            # Query SearXNG with jittered delay, filter out spam/marketplace, rank trusted US sources first
            raw_urls: list[str] = []
            for q in queries:
                await asyncio.sleep(random.uniform(settings.SEARXNG_MIN_DELAY, settings.SEARXNG_MAX_DELAY))
                found = await self._search_searxng(
                    client,
                    q,
                    categories="news" if is_news_mode else "general",
                    time_range="month" if is_news_mode else None,
                )
                raw_urls.extend(found)
                ranked_so_far = _filter_and_rank_urls(raw_urls, exclude_url=target_url)
                if len(ranked_so_far) >= 6:
                    break

            urls = _filter_and_rank_urls(raw_urls, exclude_url=target_url)

            images: list[str] = list(primary_data.get("images", []))
            fetched_candidates: list[tuple[str, dict[str, Any]]] = []

            async def fetch_one(u: str) -> None:
                try:
                    r = await client.get(u, timeout=8.0)
                    if r.status_code == 200 and not is_captcha_or_blocked(r.text, r.status_code):
                        art = extract_clean_article(r.text[: settings.MAX_HTML_BYTES], str(r.url))
                        if art["word_count"] >= 150:
                            fetched_candidates.append((str(r.url), art))
                except Exception:
                    pass

            await asyncio.gather(*(fetch_one(u) for u in urls[:8]))

            # Hybrid ML Semantic Scoring (FastEmbed ONNX cosine similarity + Lexical Brand Match)
            anchor_parts = [store_name, subject, explicit_keyword, primary_data.get("title", ""), (primary_data.get("clean_text") or "")[:400]]
            anchor_text = " ".join(p.strip() for p in anchor_parts if p and p.strip())
            cand_texts = [f"{art.get('title', '')}. {(art.get('clean_text') or '')[:800]}" for _, art in fetched_candidates]
            sem_scores = await asyncio.to_thread(compute_similarities, anchor_text, cand_texts) if fetched_candidates else []

            exact_articles: list[tuple[int, str, dict[str, Any]]] = []
            related_articles: list[tuple[int, str, dict[str, Any]]] = []
            dropped_off_topic = 0

            for idx_c, (u, art) in enumerate(fetched_candidates):
                tier, lex_score = _classify_article_relevance(art, u, brand_norm, product_tokens)
                sim = sem_scores[idx_c] if (sem_scores is not None and idx_c < len(sem_scores)) else None

                if sim is not None:
                    # Semantic veto: reject clearly off-topic pages even if a stray word matched
                    if sim < 0.48:
                        dropped_off_topic += 1
                        continue
                    # Semantic promotion: high cosine similarity (>= 0.72) qualifies as RELATED category context
                    if tier == "OFF_TOPIC" and sim >= 0.72:
                        tier = "RELATED"
                        lex_score = 20
                    combined_score = lex_score + int(sim * 100)
                else:
                    combined_score = lex_score

                if tier == "EXACT":
                    exact_articles.append((combined_score, u, art))
                elif tier == "RELATED":
                    related_articles.append((combined_score, u, art))
                else:
                    dropped_off_topic += 1

            exact_articles.sort(key=lambda x: x[0], reverse=True)
            related_articles.sort(key=lambda x: x[0], reverse=True)

            docs: list[str] = []
            researched_urls: list[str] = []
            if primary_data.get("clean_text"):
                docs.append("[OFFICIAL PRODUCT / BRAND PAGE]\n" + primary_data["clean_text"])

            if exact_articles:
                research_mode = "EXACT_REVIEWS"
                for idx, (_, u, art) in enumerate(exact_articles[:3], start=1):
                    docs.append(f"[VERIFIED REVIEW SOURCE {idx} — {art.get('title', '')}]\n{art['clean_text']}")
                    researched_urls.append(u)
                    for img in art["images"][:3]:
                        if img not in images:
                            images.append(img)
            elif related_articles:
                research_mode = "RELATED_CONTEXT"
                for idx, (_, u, art) in enumerate(related_articles[:2], start=1):
                    docs.append(f"[CATEGORY CONTEXT ONLY — DO NOT COPY OTHER BRAND SPECS: {art.get('title', '')}]\n{art['clean_text']}")
                    researched_urls.append(u)
            else:
                research_mode = "DIRECT_PRODUCT_DATA"

            logger.info(
                "Job #%d relevance summary: mode=%s exact=%d related=%d dropped_off_topic=%d",
                job_id, research_mode, len(exact_articles), len(related_articles), dropped_off_topic,
            )

        if primary_blocked and not docs:
            return {"needs_manual_input": True, "source_url": target_url, "http_status": 403}

        brief_text = distill_with_bm25(derived_keyword, docs, max_words=1650)
        return {
            "needs_manual_input": False,
            "store_name": store_name,
            "derived_keyword": derived_keyword,
            "research_mode": research_mode,
            "exact_matches": len(exact_articles),
            "related_matches": len(related_articles),
            "dropped_off_topic": dropped_off_topic,
            "search_queries": queries,
            "final_url": primary_data.get("url", target_url),
            "page_type": page_type,
            "title": primary_data.get("title", store_name),
            "products": primary_data.get("products", []),
            "researched_urls": researched_urls,
            "images": images[:15],
            "brief_text": brief_text,
        }

    async def _search_searxng(
        self,
        client: httpx.AsyncClient,
        query: str,
        categories: str = "general",
        time_range: str | None = None,
    ) -> list[str]:
        urls: list[str] = []
        try:
            params: dict[str, str] = {"q": query, "format": "json", "language": "en-US", "categories": categories}
            if time_range:
                params["time_range"] = time_range
            r = await client.get(
                f"{settings.SEARXNG_URL.rstrip('/')}/search",
                params=params,
                timeout=10.0,
            )
            if r.status_code == 200:
                data = r.json()
                for item in data.get("results", []):
                    u = item.get("url", "")
                    if u.startswith("http") and u not in urls:
                        urls.append(u)
            # If SearXNG news category has no enabled engines, fall back to general search
            if not urls and categories != "general":
                fb_params: dict[str, str] = {"q": query, "format": "json", "language": "en-US", "categories": "general"}
                if time_range:
                    fb_params["time_range"] = time_range
                r2 = await client.get(f"{settings.SEARXNG_URL.rstrip('/')}/search", params=fb_params, timeout=10.0)
                if r2.status_code == 200:
                    for item in r2.json().get("results", []):
                        u = item.get("url", "")
                        if u.startswith("http") and u not in urls:
                            urls.append(u)
        except Exception as e:
            logger.warning("SearXNG search failed: %s", e)

        if len(urls) < 3 and settings.BRAVE_API_KEY:
            try:
                br = await client.get(
                    "https://api.search.brave.com/res/v1/web/search",
                    params={"q": query, "count": 5},
                    headers={"X-Subscription-Token": settings.BRAVE_API_KEY, "Accept": "application/json"},
                    timeout=8.0,
                )
                if br.status_code == 200:
                    for item in br.json().get("web", {}).get("results", []):
                        u = item.get("url", "")
                        if u.startswith("http") and u not in urls:
                            urls.append(u)
            except Exception as e:
                logger.warning("Brave fallback search failed: %s", e)
        return urls

    async def _run_lane2_writer(
        self,
        job_id: int,
        payload: dict[str, Any],
        brief: dict[str, Any],
        site_api_key: str,
    ) -> tuple[dict[str, Any], int, bool]:
        if not site_api_key:
            return {"brief_only": True, "brief": brief}, 0, False

        store_name = payload.get("store_name", brief.get("store_name", ""))
        job_type = str(payload.get("job_type", "BRAND_LAUNCH")).upper()
        prompt_settings = payload.get("prompt_settings") or {}
        persona = prompt_settings.get("persona") or "Senior Affiliate Editorial Reviewer"
        tone = prompt_settings.get("tone") or "objective, helpful, trustworthy"
        locale = prompt_settings.get("locale") or "en-US"
        default_min = 550 if job_type == "NEWS_REWRITE" else 900
        default_max = 750 if job_type == "NEWS_REWRITE" else 1200
        min_words = int(prompt_settings.get("minWords") or prompt_settings.get("min_words") or default_min)
        max_words = int(prompt_settings.get("maxWords") or prompt_settings.get("max_words") or default_max)
        if max_words < min_words:
            max_words = min_words + 250
        default_cta = str(prompt_settings.get("defaultCta") or "").strip()
        forbidden_phrases = prompt_settings.get("forbiddenPhrases") or []
        extra_instructions = str(prompt_settings.get("extraSystemInstructions") or "").strip()
        writing_rule_outline = str(prompt_settings.get("writingRuleOutline") or "").strip()

        coupon_count = int(payload.get("coupon_count", 4) or 4)
        include_social = bool(payload.get("include_social", False))
        social_voice_overrides = payload.get("social_voice_overrides") or {}
        secondary_keywords_raw = str(payload.get("secondary_keywords") or "").strip()
        search_intent = str(payload.get("search_intent") or ("INFORMATIONAL_NEWS" if job_type == "NEWS_REWRITE" else "COMMERCIAL_REVIEW")).strip().upper()
        available_categories = [str(c).strip() for c in (payload.get("available_categories") or []) if str(c).strip()]
        target_platforms: list[str] = []
        for raw_p in (payload.get("social_platforms") or []):
            cleaned_p = re.sub(r"[^a-z0-9_-]", "", str(raw_p).strip().lower())
            if cleaned_p and cleaned_p not in target_platforms:
                target_platforms.append(cleaned_p)

        default_social_voices = {
            "facebook": "450-850 chars; Line 1 <=105 chars scroll-stopping hook before 'See more'; weave primary_keyword naturally; 3-4 airy short paragraphs with ✓/→ bullets, concrete product value + 1 honest caveat; end with a comment-sparking question + point to first comment; max 0-2 hashtags; NO raw URL",
            "threads": "160-360 chars (<480 max); ultra-human conversational hot take with primary_keyword that sparks replies/debate; end with a 1-line question; max 0-1 hashtag; NO raw URL",
            "instagram": "300-650 chars; Line 1 <=100 chars benefit hook with primary_keyword (IG Search SEO); 3 scannable value bullets people want to SAVE; 'Save this before you buy 🔖' + bio/comment CTA; 5-8 niche keyword hashtags separated at bottom; NO raw URL",
            "tiktok": "120-280 chars; 3-second hook ('POV:', 'Stop buying X before knowing this:', or 'Honest verdict:'); weave primary_keyword + 1-2 buyer search terms (TikTok Search SEO) + save/comment CTA + 4-6 search-intent hashtags; NO raw URL",
            "pinterest": "200-420 chars; Visual Search SEO Pin description with primary_keyword in first 60 chars, clear buyer benefit, Save/Click CTA + 3-5 keyword hashtags",
            "x": "140-255 chars (<=260 max); crisp 1-line insight + 2 ultra-short takeaways + 1-2 hashtags; NO raw URL",
            "twitter": "140-255 chars (<=260 max); crisp 1-line insight + 2 ultra-short takeaways + 1-2 hashtags; NO raw URL",
            "linkedin": "500-950 chars; punchy 1-line hook + 3 short paragraphs on ROI/quality/productivity + thoughtful closing question + 3-4 industry hashtags; NO raw URL",
            "linkedin-page": "500-950 chars; punchy 1-line hook + 3 short paragraphs on product value & buyer takeaway + 3-4 hashtags; NO raw URL",
            "reddit": "authentic, non-promotional community discussion summary with honest pros/cons and zero hype",
            "youtube": "engaging YouTube community/Shorts description with primary_keyword, key specs, buyer verdict, and clear CTA",
            "bluesky": "140-260 chars; concise conversational buyer take with authentic hook; max 1-2 hashtags",
            "mastodon": "clear community-friendly summary with 2-3 descriptive hashtags",
            "telegram": "scannable deal & review alert with bold highlights and clear call-to-action",
        }

        json_keys = [
            "title (compelling H1 headline containing primary_keyword)",
            "seo_slug (3-6 lowercase hyphenated words containing primary_keyword, e.g. 'nilight-led-light-bar-review')",
            "meta_title (50-60 chars SEO title with primary_keyword front-loaded + year or savings CTR hook)",
            "meta_description (140-155 chars SEO meta with primary_keyword + concrete benefit + click CTA)",
            "primary_keyword (exact buyer-intent focus keyword)",
            "secondary_keywords (array of 6-10 natural semantic/LSI long-tail buyer keywords)",
            "article_tags (array of 4-6 short topic/brand tags)",
            "markdown_content",
            "pros (array of 3-5 specific strengths)",
            "cons (array of 2-3 honest realistic drawbacks for E-E-A-T trust)",
            "article_faqs (array of 3-5 concise People-Also-Ask objects: question, answer)",
            "image_captions (array of 3 concise SEO alt/caption strings naturally containing primary_keyword or brand/product name)",
        ]
        if job_type != "NEWS_REWRITE":
            json_keys.append("rating (realistic editorial score number between 3.9 and 4.9, e.g. 4.6)")
            if available_categories:
                json_keys.append(f"suggested_category (pick the single exact best match from: {', '.join(available_categories[:30])})")
            json_keys.append(
                "store (object with keys: about_store [250-350 word rich markdown with H2/H3 & bullets covering brand story, flagship products, shipping/returns, and how to apply promo codes], "
                "meta_title [50-60 chars CTR title e.g. 'Brand Promo Codes & Coupons (2026) — Up to X% Off'], "
                "meta_description [140-155 chars SEO meta with 'Brand promo codes, verified deals' + top savings], "
                "meta_keywords [comma-separated brand coupon/deal/review keywords], "
                "social_title, social_description, "
                "faqs [array of 4-5 objects: question, answer], "
                "popular_searches [array of 6-8 buyer search queries], "
                "tags [array of 4-6 short category/brand tags])"
            )
            json_keys.append(
                f"offers (array of up to {coupon_count} objects: name [clear savings headline e.g. '20% Off Sitewide at Brand'], "
                "discount_value [e.g. '20% OFF', '$20 OFF', 'FREE SHIP'], code [exact code or empty string], "
                "description [1-2 SEO-friendly sentences explaining how to claim this savings])"
            )

        social_instruction = ""
        # Strictly opt-in: ONLY ask LLM to generate social_snippets when include_social is True AND at least 1 platform is selected
        if include_social and target_platforms:
            json_keys.append(f"social_snippets (object with exact keys: {', '.join(target_platforms)}, first_comment)")
            tone_parts = []
            for p in target_platforms:
                custom_v = str(
                    social_voice_overrides.get(f"voice_{p}")
                    or social_voice_overrides.get(p)
                    or ""
                ).strip()
                voice_rule = custom_v or default_social_voices.get(
                    p,
                    f"native engaging caption tailored to {p}'s audience, formatting style, and character limits",
                )
                tone_parts.append(f"{p} ({voice_rule})")
            social_instruction = (
                " Tailor each social_snippets platform with a DISTINCT, high-retention native voice optimized for SOCIAL SEARCH SEO (weave primary_keyword & 1-2 secondary_keywords naturally) — "
                "STRICT ANTI-AI-SLOP RULES: NEVER use clichés ('In today's fast-paced world', 'Discover the ultimate', 'Game-changer', 'Elevate your', 'Dive into', 'Unlock', 'Look no further'), "
                "max 2-4 purposeful emojis, airy mobile line breaks, scroll-stopping Line 1 hook (<=105 chars), and NO raw http/https URLs in main captions; "
                "include 'first_comment' as a compelling 1-2 line pinned comment mentioning the brand, review/best promo code, and ending with {link}. "
                "Platform specs: " + "; ".join(tone_parts) + "."
            )

        outline_instruction = (
            f" Follow this editorial outline: {writing_rule_outline}."
            if writing_rule_outline
            else (
                " Structure markdown_content for high-converting Google SEO 2026 + Affiliate CRO with clear H2/H3 headings, short 2-4 sentence paragraphs, bold highlights, and a compact Markdown spec/comparison table: "
                "1) Quick Verdict (40-60 word direct buyer answer right at top for Google AI Overview + early conversion link to /store/ or official site), "
                "2) What Makes It Stand Out, "
                "3) Key Features & Specs Table (Markdown table), "
                "4) Real-World Value & Buyer Experience, "
                "5) Honest Pros & Cons (include 2-3 real caveats for E-E-A-T credibility), "
                "6) How to Save (Verified Deals & Promo Guide with dual CTA to Brand Store & Official Store), "
                "7) Final Verdict, "
                "8) Frequently Asked Questions (3-5 concise H3 Q&A items)."
                if job_type != "NEWS_REWRITE"
                else " Structure markdown_content for Google News SEO with clear H2/H3 headings, bold key facts, 40-60 word Key Summary at top, scannable bullets covering What Happened, Key Takeaways, and Why It Matters for Shoppers."
            )
        )
        seo_keyword_rules = (
            " GOOGLE SEO 2026 KEYWORD & ANTI-AI-SLOP RULES (MANDATORY): "
            "1) Place primary_keyword naturally in: meta_title (front-loaded), H1 title, seo_slug, first 100 words of markdown_content, at least 2 H2 headings, meta_description, and image_captions. Keep natural keyword density around 0.8%-1.5% (NEVER keyword-stuff). "
            "2) Naturally weave 6-10 secondary_keywords (LSI/long-tail buyer terms) across H2/H3 headings and body paragraphs. "
            "3) STRICT ANTI-AI-SLOP: NEVER use generic AI clichés ('In today's fast-paced world', 'In conclusion', 'Delve into', 'Testament to', 'Game-changer', 'Elevate your', 'Seamless', 'Look no further', 'Unlock the power', 'Discover the ultimate'). Write like an experienced human product analyst. "
            f"4) Align framing with Search Intent: {search_intent}."
        )
        cta_instruction = f" End with a natural call-to-action aligned with: '{default_cta}'." if default_cta else ""
        forbidden_instruction = (
            f" Strictly avoid these forbidden phrases: {', '.join(str(x) for x in forbidden_phrases)}."
            if isinstance(forbidden_phrases, list) and forbidden_phrases
            else ""
        )
        extra_block = f" Site-specific editorial instructions: {extra_instructions}" if extra_instructions else ""

        internal_links = payload.get("existing_internal_links") or []
        internal_links_target = max(1, min(6, int(prompt_settings.get("internalLinksPerPost") or 3)))
        affiliate_url = str(payload.get("affiliate_url") or payload.get("source_url") or "").strip()
        seo_link_instruction = (
            f" SEO Linking Rule: Naturally weave up to {internal_links_target} contextual Markdown links [descriptive anchor](exact_url) "
            "inside markdown_content using ONLY the exact URLs listed under [APPROVED SEO LINKS] below (prioritizing 1 early conversion link in Quick Verdict, the brand's /store/ page, "
            "and 1-2 affiliate/related links). NEVER invent or guess any URL not listed."
            if (internal_links or affiliate_url)
            else ""
        )

        system_prompt = (
            f"You are a {persona}. Write in {locale} using a {tone} tone. "
            f"Target length for markdown_content: {min_words} to {max_words} words (do not write a short summary under {min_words} words). "
            "Write specific, insightful, human-sounding editorial prose with concrete product details from the brief — avoid generic filler. "
            "Never fabricate prices or statistics not supported by the research brief. "
            f"{seo_keyword_rules}{outline_instruction}{seo_link_instruction}{cta_instruction}{forbidden_instruction}{extra_block} "
            f"Return valid JSON only with keys: {', '.join(json_keys)}."
            f"{social_instruction}"
        )
        manual_offers = payload.get("manual_offers") or []
        offers_hint = ""
        if manual_offers:
            lines = []
            for mo in manual_offers:
                code_str = f" (Code: {mo.get('code')})" if mo.get("code") else ""
                lines.append(f"- {mo.get('discountValue', 'DEAL')}: {mo.get('name', '')}{code_str}")
            offers_hint = "\nVerified Promo Offers from Brand (mention these exact real codes, do NOT invent fake codes):\n" + "\n".join(lines) + "\n"

        seo_links_hint = ""
        link_lines = []
        if affiliate_url:
            link_lines.append(f"- Official/Affiliate CTA URL for {store_name}: {affiliate_url}")
        for lk in internal_links[:8]:
            u = str(lk.get("url") or "").strip()
            t = str(lk.get("title") or "").strip()
            kind = str(lk.get("type") or "INTERNAL").strip()
            if u and t:
                link_lines.append(f"- [{kind}] {t} -> {u}")
        if link_lines:
            seo_links_hint = "\n[APPROVED SEO LINKS] (embed naturally in markdown_content as [anchor](url)):\n" + "\n".join(link_lines) + "\n"
        research_mode = brief.get("research_mode", "EXACT_REVIEWS")
        mode_guidance = ""
        if research_mode == "DIRECT_PRODUCT_DATA":
            mode_guidance = (
                "Research Mode: DIRECT_PRODUCT_DATA (no third-party reviews found for this exact product). "
                "Write a thorough, honest, SEO-ready product review & buying guide strictly grounded in the official product page and verified offers below. "
                "Do NOT fabricate benchmark test numbers or fake user testimonials.\n"
            )
        elif research_mode == "RELATED_CONTEXT":
            mode_guidance = (
                "Research Mode: RELATED_CONTEXT. Base all product specifications strictly on [OFFICIAL PRODUCT / BRAND PAGE]; "
                "use [CATEGORY CONTEXT ONLY] articles purely for general buying criteria and never attribute another brand's specs to this product.\n"
            )

        secondary_kw_line = f"Secondary / LSI Keywords to weave in: {secondary_keywords_raw}\n" if secondary_keywords_raw else ""
        user_prompt = (
            f"Brand/Subject: {store_name}\n"
            f"Page Type: {brief.get('page_type')}\n"
            f"Search Intent: {search_intent}\n"
            f"Target Primary Keyword: {brief.get('derived_keyword') or payload.get('target_keyword') or (store_name + ' review')}\n"
            f"{secondary_kw_line}"
            f"{mode_guidance}"
            f"{offers_hint}"
            f"{seo_links_hint}"
            f"Research Brief:\n{brief.get('brief_text', '')[:12000]}"
        )

        body = {
            "model": payload.get("model", "gpt-6-luna"),
            "reasoning_effort": "none",
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

        async with httpx.AsyncClient(timeout=240.0) as client:
            resp = await client.post(
                f"{settings.CORE_HUB_URL.rstrip('/')}/chat/completions",
                headers={
                    "Authorization": f"Bearer {site_api_key}",
                    "X-Action-Tag": payload.get("action_tag", "post_writer"),
                    "X-Reference-Type": "JOB",
                    "X-Reference-Id": str(job_id),
                },
                json=body,
            )

        credits = int(resp.headers.get("X-Credits-Charged", "0") or 0)
        if resp.status_code == 402:
            return {}, credits, True
        if resp.status_code >= 400:
            raise RuntimeError(f"core-hub returned HTTP {resp.status_code}: {resp.text[:300]}")

        ai_json = resp.json()
        content = ai_json.get("choices", [{}])[0].get("message", {}).get("content", "{}")
        try:
            parsed = json.loads(content)
        except Exception:
            parsed = {"markdown_content": content}

        return {
            "article": parsed,
            "images": brief.get("images", []),
            "researched_urls": brief.get("researched_urls", []),
            "usage": ai_json.get("usage", {}),
        }, credits, False

    async def _send_callback(
        self,
        job_id: int,
        callback_url: str | None,
        external_job_id: str,
        status: str,
        brief: dict[str, Any] | None,
        result: dict[str, Any] | None,
        credits_charged: int,
        error_message: str | None = None,
    ) -> None:
        if not callback_url:
            return
        body = json.dumps(
            {
                "research_job_id": job_id,
                "external_job_id": external_job_id,
                "status": status,
                "credits_charged": credits_charged,
                "brief": brief,
                "result": result,
                "error_message": error_message,
            }
        ).encode("utf-8")
        sig = sign_callback_hmac(body, settings.CALLBACK_HMAC_SECRET)
        delays = [10, 30, 120, 300]

        async with httpx.AsyncClient(timeout=15.0) as client:
            for attempt in range(5):
                try:
                    r = await client.post(
                        callback_url,
                        content=body,
                        headers={
                            "Content-Type": "application/json",
                            "X-Research-Signature": sig,
                        },
                    )
                    if 200 <= r.status_code < 300:
                        return
                except Exception as e:
                    logger.warning("Callback attempt %d failed for job #%d: %s", attempt + 1, job_id, e)
                if attempt < len(delays):
                    await asyncio.sleep(delays[attempt])


worker = TwoLaneWorker()
