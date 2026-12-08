"""Free-licensed photos for stories, from Wikimedia Commons.

The digest writer suggests a photographable subject (`photo_query`: a place, building, institution, product or a
named public figure). This module searches Commons for it and keeps the first result that is
- a real photo (JPEG/PNG/WebP), at least 800x450, landscape-ish;
- under a licence that allows reuse with credit (CC0, public domain, CC BY, CC BY-SA), with no extra restrictions
  (personality rights, trademarks);
- actually about the subject (every significant word of the query appears in its title or description).

Nothing is downloaded or stored but the metadata: the app shows the Commons thumbnail URL with the credit line.
Stories about private individuals, victims, crime, accidents or disasters get no photo (the drawn card is used).
Requests go through engine/fetch.py like everything else: robots.txt, pacing, identifying User-Agent.
If Commons' robots.txt refuses us, stories simply get no photo (and the log says so).
"""
from __future__ import annotations

import json
import logging
import re
from urllib.parse import urlencode

from .fetch import Fetcher

log = logging.getLogger(__name__)
API = "https://commons.wikimedia.org/w/api.php"
OK_MIME = {"image/jpeg", "image/png", "image/webp"}
MIN_W, MIN_H = 800, 450
STOP = {"the", "and", "for", "with", "from", "into", "over", "near", "india", "indian"}


def licence_ok(short: str) -> bool:
    s = (short or "").strip().lower()
    if not s or "nc" in re.findall(r"[a-z]+", s) or "nd" in re.findall(r"[a-z]+", s):
        return False
    return s.startswith(("cc0", "cc by", "cc-by", "public domain", "pd")) or s in {"pdm", "no restrictions"}


def _plain(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def _words(q: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", q.lower()) if len(w) > 2 and w not in STOP]


def pick(data: dict, query: str) -> dict | None:
    """Choose the best usable photo from a Commons API reply (generator=search + imageinfo)."""
    pages = sorted((data.get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
    need = _words(query)
    for p in pages:
        info = (p.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        val = lambda k: (meta.get(k) or {}).get("value") or ""
        if info.get("mime") not in OK_MIME:
            continue
        w, h = info.get("width") or 0, info.get("height") or 0
        if w < MIN_W or h < MIN_H or not (0.9 <= w / h <= 2.2):
            continue
        lic = _plain(val("LicenseShortName"))
        if not licence_ok(lic) or _plain(val("Restrictions")):
            continue
        about = (p.get("title", "") + " " + _plain(val("ImageDescription"))).lower().replace("_", " ")
        if need and not all(word in about for word in need):
            continue
        author = _plain(val("Artist"))[:120] or "Unknown author"
        return {
            "url": info.get("thumburl") or info.get("url"),
            "width": info.get("thumbwidth") or w, "height": info.get("thumbheight") or h,
            "author": author, "license": lic, "license_url": _plain(val("LicenseUrl")) or None,
            "source_url": info.get("descriptionurl"), "provider": "Wikimedia Commons",
            "credit": f"{author} / {lic}, via Wikimedia Commons",
            "query": query,
        }
    return None


async def find(fetcher: Fetcher, query: str | None) -> dict | None:
    query = (query or "").strip()
    if not query or len(query) > 80:
        return None
    params = {"action": "query", "format": "json", "formatversion": "1", "generator": "search",
              "gsrsearch": f"{query} filetype:bitmap", "gsrnamespace": "6", "gsrlimit": "10",
              "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata", "iiurlwidth": "1200",
              "iiextmetadatafilter": "LicenseShortName|LicenseUrl|Artist|Restrictions|ImageDescription",
              "maxlag": "5"}
    r = await fetcher.get(API + "?" + urlencode(params), retries=1)
    if not r.ok:
        log.info("commons search failed (%s%s) for %r", r.status, ", blocked by robots.txt" if r.status == 451 else "",
                 query)
        return None
    try:
        return pick(json.loads(r.content), query)
    except (ValueError, TypeError) as e:
        log.info("commons reply unreadable for %r: %s", query, e)
        return None
