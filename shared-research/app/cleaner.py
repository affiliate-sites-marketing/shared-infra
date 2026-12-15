import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse

import trafilatura
from rank_bm25 import BM25Okapi
from selectolax.parser import HTMLParser

JUNK_PATTERNS = re.compile(
    r"(accept all cookies|cookie policy|subscribe to our newsletter|sign up for|"
    r"all rights reserved|privacy policy|terms of service|skip to content|"
    r"javascript is required|enable cookies|captcha|are you a robot)",
    re.IGNORECASE,
)

WATERMARK_HINTS = ("shutterstock", "gettyimages", "istockphoto", "alamy", "dreamstime", "123rf", "watermark", "logo-icon")


def is_captcha_or_blocked(html: str, status_code: int) -> bool:
    if status_code in (403, 429, 503):
        return True
    low = (html or "")[:6000].lower()
    markers = ("cf-browser-verification", "just a moment...", "attention required! | cloudflare", "g-recaptcha", "h-captcha", "verify you are human")
    return any(m in low for m in markers)


def extract_clean_article(html: str, url: str) -> dict[str, Any]:
    """4-layer cleaner: Trafilatura + Selectolax metadata + junk sentence strip + image extraction."""
    tree = HTMLParser(html or "")
    title = ""
    if tree.css_first("meta[property='og:title']"):
        title = tree.css_first("meta[property='og:title']").attributes.get("content", "") or ""
    if not title and tree.css_first("title"):
        title = tree.css_first("title").text(strip=True)

    meta_desc = ""
    desc_el = tree.css_first("meta[name='description']") or tree.css_first("meta[property='og:description']")
    if desc_el:
        meta_desc = desc_el.attributes.get("content", "") or ""

    og_image = ""
    og_el = tree.css_first("meta[property='og:image']")
    if og_el:
        og_image = urljoin(url, og_el.attributes.get("content", "") or "")

    # Layer 1-2: Trafilatura main text extraction (strips nav/footer/scripts/popups)
    main_text = trafilatura.extract(html, include_comments=False, include_tables=True, no_fallback=False) or ""
    if not main_text:
        for tag in tree.css("script,style,noscript,svg,nav,footer,header,aside,iframe"):
            tag.decompose()
        main_text = tree.body.text(separator="\n", strip=True) if tree.body else ""

    # Layer 3: Strip junk/boilerplate sentences
    clean_lines: list[str] = []
    for line in main_text.splitlines():
        s = re.sub(r"\s+", " ", line).strip()
        if len(s) < 25:
            continue
        if JUNK_PATTERNS.search(s):
            continue
        clean_lines.append(s)
    clean_text = "\n".join(clean_lines)

    # Layer 4: Extract candidate images (filter obvious icons/watermarks)
    images: list[str] = []
    if og_image and _is_valid_image_url(og_image):
        images.append(og_image)

    for img in tree.css("img"):
        src = img.attributes.get("src") or img.attributes.get("data-src") or ""
        if not src or src.startswith("data:"):
            continue
        w = _parse_int(img.attributes.get("width"))
        h = _parse_int(img.attributes.get("height"))
        if (w is not None and w < 400) or (h is not None and h < 250):
            continue
        full = urljoin(url, src)
        if _is_valid_image_url(full) and full not in images:
            images.append(full)
        if len(images) >= 12:
            break

    # Detect PRODUCT_PAGE vs BRAND_HOME via JSON-LD or URL path
    page_type, jsonld_products = _detect_page_type_and_products(tree, url)

    return {
        "url": url,
        "title": title.strip(),
        "meta_description": meta_desc.strip(),
        "page_type": page_type,
        "clean_text": clean_text,
        "word_count": len(clean_text.split()),
        "images": images,
        "products": jsonld_products,
    }


def distill_with_bm25(query: str, documents: list[str], max_words: int = 1650) -> str:
    """Distill multiple crawled articles into a focused ~1,500-1,800 word ResearchBrief using BM25."""
    chunks: list[str] = []
    for doc in documents:
        for para in doc.splitlines():
            p = para.strip()
            if len(p.split()) >= 12:
                chunks.append(p)

    if not chunks:
        return ""

    tokenized = [re.findall(r"[a-z0-9]+", c.lower()) for c in chunks]
    query_tokens = re.findall(r"[a-z0-9]+", (query or "").lower())
    if not query_tokens:
        return _truncate_words("\n\n".join(chunks), max_words)

    bm25 = BM25Okapi(tokenized)
    scores = bm25.get_scores(query_tokens)
    ranked_indices = sorted(range(len(chunks)), key=lambda i: scores[i], reverse=True)

    selected: list[str] = []
    seen: set[str] = set()
    word_count = 0
    for idx in ranked_indices:
        chunk = chunks[idx]
        sig = chunk[:80].lower()
        if sig in seen:
            continue
        seen.add(sig)
        w = len(chunk.split())
        if word_count + w > max_words and word_count > 600:
            break
        selected.append(chunk)
        word_count += w

    return "\n\n".join(selected)


def _detect_page_type_and_products(tree: HTMLParser, url: str) -> tuple[str, list[dict[str, Any]]]:
    products: list[dict[str, Any]] = []
    is_product = False

    for script in tree.css("script[type='application/ld+json']"):
        raw = script.text(strip=True)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            t = str(item.get("@type", "")).lower()
            if "product" in t:
                is_product = True
                products.append({
                    "name": item.get("name", ""),
                    "sku": item.get("sku", ""),
                    "price": _extract_price(item.get("offers")),
                })
            elif "itemlist" in t and isinstance(item.get("itemListElement"), list):
                for el in item["itemListElement"][:10]:
                    if isinstance(el, dict):
                        name = el.get("name") or (el.get("item", {}).get("name") if isinstance(el.get("item"), dict) else "")
                        if name:
                            products.append({"name": name})

    path = urlparse(url).path.lower()
    if any(seg in path for seg in ("/product/", "/products/", "/dp/", "/item/", "/p/")):
        is_product = True

    return ("PRODUCT_PAGE" if is_product else "BRAND_HOME"), products[:10]


def _extract_price(offers: Any) -> str:
    if isinstance(offers, dict):
        return str(offers.get("price", ""))
    if isinstance(offers, list) and offers and isinstance(offers[0], dict):
        return str(offers[0].get("price", ""))
    return ""


def _is_valid_image_url(url: str) -> bool:
    low = url.lower()
    if not low.startswith(("http://", "https://")):
        return False
    if any(h in low for h in WATERMARK_HINTS):
        return False
    if low.endswith((".svg", ".ico", ".gif")):
        return False
    return True


def _parse_int(val: str | None) -> int | None:
    if not val:
        return None
    m = re.match(r"(\d+)", str(val).strip())
    return int(m.group(1)) if m else None


def _truncate_words(text: str, max_words: int) -> str:
    words = text.split()
    return " ".join(words[:max_words])
