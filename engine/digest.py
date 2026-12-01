"""Digests: a 250-500 word, engine-written account of a story that people can read in the app.

How it stays defensible:
- written by the LLM in its own words from the full text of EVERY outlet covering the story (a synthesis,
  not a rewrite of one article); at most one short attributed quote; claims attributed to their outlet
- grounded: only facts present in the material; shorter rather than padded when material is thin
- always shipped with the source links; publisher text itself is never returned

Generation runs in the worker (best stories first, within DIGEST_PER_HOUR) and on demand from the API.
A digest is regenerated when more outlets join the story ("stale").
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import timedelta

from sqlalchemy import func, or_, select

from . import db, llm
from . import settings as S
from .extract import extract
from .fetch import Fetcher

log = logging.getLogger("engine.digest")
VERSION = 2                     # 2: adds why_it_matters + what_you_can_do (the "so what" for readers)
MAX_TOKENS = 4000
MAX_ARTICLES = 4
PER_ARTICLE_CHARS = 4000

PROMPT = """You write news digests for a social-content app. Readers will read your digest INSTEAD of opening
the articles, so it must be accurate, complete on the essentials, and entirely in your own words.

MATERIAL: {n} article(s) about one news event, from {outlets}.
{material}

WRITE a digest of {min_words}-{max_words} words.
Rules:
- Use ONLY facts stated in the material. No outside knowledge, no speculation, no invented numbers or quotes.
- Synthesise across outlets. Attribute claims ("according to Al Jazeera", "Euronews reported"), and note
  where outlets differ.
- Your own sentences only. Never copy a sentence or distinctive phrase. At most ONE direct quote, under
  15 words, attributed to the speaker.
- Neutral, plain English. Absolute dates (e.g. "on 26 November"), not "yesterday".
- Structure: an opening paragraph with the core news; then context, reactions and numbers; then what
  happens next if the material says. 3-6 short paragraphs. No headings, no bullet points in "body".
- If the material is too thin for {min_words} words, write less and set "enough_material": false. Never pad.
- Sensitive stories (deaths, crime, conflict): factual and respectful, no graphic detail.

ALSO WRITE the "so what" for an ordinary reader (this app helps people see what news means for them and act on it):
- why_it_matters: 2-3 plain sentences on who is affected and how (their money, work, health, travel, rights,
  community). Reason only from the material; if the effect is uncertain, say so. No new facts or numbers.
- what_you_can_do: 2-4 short, concrete, useful steps a reader could take (check, prepare, follow, discuss, share,
  learn). Practical and safe. No financial, legal or medical instructions (say "talk to an adviser" instead),
  no political persuasion, nothing that exploits a tragedy. For distant or purely informational news, sensible
  steps are fine (follow updates, understand the context, support verified relief efforts).

Return these fields (through the respond tool):
{{"card_title": "max 70 characters, punchy, accurate, no clickbait",
  "dek": "one sentence, max 30 words, what happened and why it matters",
  "body": "the digest as plain paragraphs separated by blank lines",
  "key_points": ["3 to 5 short factual bullets"],
  "why_it_matters": "2-3 sentences: what this means for ordinary people",
  "what_you_can_do": ["2 to 4 short practical steps, each under 20 words"],
  "enough_material": true}}"""

TAKEAWAYS_PROMPT = """This app helps people see what a news story means for them and act on it. Below is a digest
of one story (already written from the reporting). Using ONLY what it says:
- why_it_matters: 2-3 plain sentences on who is affected and how (money, work, health, travel, rights, community).
  If the effect is uncertain, say so. No new facts or numbers.
- what_you_can_do: 2-4 short, concrete, safe steps a reader could take, each under 20 words. No financial, legal
  or medical instructions (suggest an adviser instead), no political persuasion, nothing that exploits a tragedy.

STORY: {title}
{body}

Return these fields (through the respond tool):
{{"why_it_matters": "...", "what_you_can_do": ["..."]}}"""


def _words(text: str) -> int:
    return len(re.findall(r"\b\w[\w'’-]*\b", text or ""))


def eligible_query(now):
    """Stories the background loop should digest, best first."""
    st = db.stories.c
    return (select(st.id).where(
        or_(st.digest_status.is_(None), st.digest_status.in_(["pending", "stale"])),
        st.digest_attempts < 3, st.tag_status != "pending",      # rule tags are enough to write a digest
        or_(st.is_roundup.is_(None), st.is_roundup.is_(False)),
        st.updated_at >= now - timedelta(hours=S.settings.digest_window_hours))
        .order_by(st.source_count.desc(), st.postability.desc(), st.updated_at.desc()))


def made_last_hour() -> int:
    with db.get_engine().connect() as c:
        return c.execute(select(func.count()).select_from(db.stories).where(
            db.stories.c.digest_at >= db.utcnow() - timedelta(hours=1))).scalar()


async def _material(fetcher: Fetcher, story_id: str) -> tuple[list[dict], str]:
    """Full text of up to MAX_ARTICLES articles (one per outlet first). Fetches pages missing their body."""
    with db.get_engine().connect() as c:
        rows = c.execute(select(db.articles.c.id, db.articles.c.url, db.articles.c.title, db.articles.c.summary,
                                db.articles.c.body, db.articles.c.published_at, db.sources.c.name)
                         .join(db.sources, db.sources.c.id == db.articles.c.source_id)
                         .where(db.articles.c.story_id == story_id)
                         .order_by(db.articles.c.published_at.desc())).all()
    picked, seen = [], set()
    for r in rows:                                   # one article per outlet, newest first
        if r.name not in seen:
            picked.append(r)
            seen.add(r.name)
    picked = picked[:MAX_ARTICLES]
    out = []
    for r in picked:
        body = r.body or ""
        if len(body) < 600:
            resp = await fetcher.get(r.url, retries=1)
            if resp.ok and "html" in (resp.content_type or "html"):
                body = extract(resp.content, resp.url).get("body") or body
                if body:
                    with db.get_engine().begin() as c:
                        c.execute(db.articles.update().where(db.articles.c.id == r.id).values(body=body[:20000]))
        out.append({"outlet": r.name, "url": r.url, "title": r.title, "published_at": db.iso(r.published_at),
                    "text": (body or r.summary or "")[:PER_ARTICLE_CHARS], "full": len(body) >= 600})
    kind = "full_text" if any(a["full"] for a in out) else "excerpts_only"
    return out, kind


def _prompt(arts: list[dict]) -> str:
    blocks = "\n\n".join(f"--- ARTICLE {i + 1} | {a['outlet']} | {a['published_at'] or 'date unknown'}\n"
                         f"Headline: {a['title']}\n{a['text']}" for i, a in enumerate(arts))
    return PROMPT.format(n=len(arts), outlets=", ".join(sorted({a["outlet"] for a in arts})), material=blocks,
                         min_words=S.settings.digest_min_words, max_words=S.settings.digest_max_words)


def _validate(raw: dict, arts: list[dict]) -> dict:
    body = str(raw.get("body") or "").strip()
    body = re.sub(r"\n{3,}", "\n\n", body)
    out = {
        "card_title": str(raw.get("card_title") or "").strip()[:90] or None,
        "dek": str(raw.get("dek") or "").strip()[:300] or None,
        "body": body,
        "key_points": [str(k).strip()[:200] for k in (raw.get("key_points") or []) if str(k).strip()][:5],
        **_takeaways(raw),
        "word_count": _words(body),
        "enough_material": bool(raw.get("enough_material", True)),
        "sources": [{"name": a["outlet"], "url": a["url"]} for a in arts],
        "kind": "multi_source" if len({a["outlet"] for a in arts}) > 1 else "single_source",
        "version": VERSION,
    }
    return out


def _takeaways(raw: dict) -> dict:
    steps = raw.get("what_you_can_do") or []
    if isinstance(steps, str):
        steps = [s.strip(" -•") for s in steps.split("\n")]
    return {"why_it_matters": str(raw.get("why_it_matters") or "").strip()[:700] or None,
            "what_you_can_do": [str(s).strip()[:200] for s in steps if str(s).strip()][:4]}


def _copied(body: str, arts: list[dict]) -> bool:
    """Guard: reject a digest that reproduces any 15-word run (one quote under 15 words is allowed) from the source text."""
    def grams(t):
        w = re.findall(r"\w+", t.lower())
        return {" ".join(w[i:i + 15]) for i in range(max(0, len(w) - 14))}
    src = set()
    for a in arts:
        src |= grams(a["text"])
    return bool(grams(body) & src)


CLAIMABLE = (None, "pending", "stale")      # failed/skipped stay as they are unless an admin forces a rewrite


async def generate(fetcher: Fetcher, story_id: str, force: bool = False) -> dict:
    """Build and store the digest for one story: ONE AI call per story, ever (plus a retry if the draft breaks a rule).
    A story that already has a digest, or is being written by another request, is returned as is with no AI call.
    force=True (admin) rewrites an existing digest. Raises LLMUnavailable without a key."""
    if not llm.available():
        raise llm.LLMUnavailable("digests need ANTHROPIC_API_KEY on the engine")
    why = llm.paused()
    if why:
        raise llm.LLMPaused(why)
    st = db.stories.c
    with db.get_engine().begin() as c:                       # atomic claim: only one writer per story
        before = c.execute(select(st.digest_status, st.digest_attempts).where(st.id == story_id)).first()
        if before is None:
            return {"story_id": story_id, "status": "not_found"}
        cond = [st.id == story_id, st.digest_status.is_distinct_from("working")]
        if not force:
            cond.append(or_(st.digest_status.is_(None), st.digest_status.in_([s for s in CLAIMABLE if s])))
        claimed = c.execute(db.stories.update().where(*cond).values(
            digest_attempts=func.coalesce(st.digest_attempts, 0) + 1, digest_status="working")).rowcount
    if not claimed:
        return {"story_id": story_id, "status": "already_" + str(before.digest_status), "reused": True}
    try:
        return await _write(fetcher, story_id)
    except llm.LLMPaused:
        # the AI account refused (credits, key): put the story back exactly as it was, attempt not counted
        with db.get_engine().begin() as c:
            c.execute(db.stories.update().where(db.stories.c.id == story_id).values(
                digest_status=before.digest_status if before else None,
                digest_attempts=before.digest_attempts if before else 0))
        raise


async def _write(fetcher: Fetcher, story_id: str) -> dict:
    arts, kind = await _material(fetcher, story_id)
    if not arts or not any(a["text"] for a in arts):
        return _store(story_id, None, "skipped", "no article text available")
    prompt = _prompt(arts)
    raw = await asyncio.to_thread(llm.complete_json, prompt, S.settings.digest_model, MAX_TOKENS)
    dg = _validate(raw, arts)
    cfg = S.settings
    if dg["enough_material"] and kind == "full_text" and dg["word_count"] < cfg.digest_min_words * 0.8:
        raw = await asyncio.to_thread(llm.complete_json, prompt + f"\n\nYour previous draft had only "
                                      f"{dg['word_count']} words. The material supports {cfg.digest_min_words}+.",
                                      cfg.digest_model, MAX_TOKENS)
        dg = _validate(raw, arts)
    if _copied(dg["body"], arts):
        raw = await asyncio.to_thread(llm.complete_json, prompt + "\n\nYour previous draft repeated source sentences "
                                      "word for word. Rewrite every sentence in your own words.", cfg.digest_model, MAX_TOKENS)
        dg = _validate(raw, arts)
        if _copied(dg["body"], arts):
            return _store(story_id, None, "failed", "draft kept copying source text")
    if not dg["body"]:
        return _store(story_id, None, "failed", "empty draft")
    dg.update(material=kind, model=cfg.digest_model, generated_at=db.iso(db.utcnow()))
    return _store(story_id, dg, "done", None)


def _store(story_id: str, digest: dict | None, status: str, reason: str | None) -> dict:
    now = db.utcnow()
    values = {"digest_status": status, "digest_at": now}
    if digest is not None:
        values["digest"] = digest
        values["digest_version"] = digest.get("version", VERSION)
        values["ready_at"] = now
    elif reason:
        values["digest"] = {"error": reason}
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == story_id).values(**values))
        if digest is not None:
            from . import webhooks
            webhooks.enqueue(c, "story.ready", {"story_id": story_id, "card_title": digest.get("card_title"),
                                                "ready_at": db.iso(now)})
    return {"story_id": story_id, "status": status, **({"reason": reason} if reason else {}),
            **({"word_count": digest["word_count"]} if digest else {})}


def _failed_try(story_id: str, error: Exception) -> None:
    """A try that errored (bad reply, network). Retried later; after the 3rd try the story is marked failed
    with the reason, instead of sitting in "pending" forever."""
    with db.get_engine().connect() as c:
        attempts = c.execute(select(db.stories.c.digest_attempts).where(db.stories.c.id == story_id)).scalar() or 0
    if attempts >= 3:
        _store(story_id, None, "failed", f"writing failed 3 times ({type(error).__name__})")
    else:
        _store(story_id, None, "pending", None)


async def generate_on_demand(fetcher: Fetcher, story_id: str) -> None:
    """For the API/MCP: write the digest now if we can. Never raises for AI-side problems; the caller re-reads
    the story and get_digest() explains what happened in `reason`."""
    if not llm.available() or llm.paused():
        return
    try:
        await generate(fetcher, story_id)
    except llm.LLMPaused:
        return
    except Exception as e:
        log.warning("on-demand digest failed for %s: %s", story_id, e)
        _failed_try(story_id, e)


async def add_takeaways(story_id: str) -> bool:
    """Upgrade a version-1 digest with why_it_matters + what_you_can_do (one small call, body unchanged)."""
    with db.get_engine().connect() as c:
        r = c.execute(select(db.stories.c.digest, db.stories.c.headline).where(db.stories.c.id == story_id)).first()
    dg = digest_json(r.digest) if r else None
    if not dg or not dg.get("body"):
        return False
    raw = await asyncio.to_thread(llm.complete_json, TAKEAWAYS_PROMPT.format(
        title=dg.get("card_title") or r.headline, body=dg["body"]), S.settings.digest_model, 1500)
    tk = _takeaways(raw)
    if not tk["why_it_matters"]:
        return False
    dg = {**dg, **tk, "version": VERSION}
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == story_id).values(
            digest=dg, digest_version=VERSION, ready_at=db.utcnow()))
    return True


def upgrade_query(now):
    st = db.stories.c
    return (select(st.id).where(st.digest_status.in_(["done", "stale"]),
                                or_(st.digest_version.is_(None), st.digest_version < VERSION),
                                st.updated_at >= now - timedelta(hours=S.settings.digest_window_hours))
            .order_by(st.source_count.desc(), st.updated_at.desc()))


async def digest_pending(fetcher: Fetcher, limit: int | None = None) -> dict:
    """Worker step: write digests for the best eligible stories (several at once), within the hourly budget.
    When every recent story has one, upgrade older digests with the "so what" fields."""
    if not llm.available():
        return {"made": 0, "mode": "off"}
    if llm.paused():
        return {"made": 0, "mode": "paused"}
    cfg = S.settings
    room = cfg.digest_per_hour - made_last_hour()
    if room <= 0:
        return {"made": 0, "mode": "budget_reached"}
    limit = min(limit or cfg.digest_concurrency * 2, room)
    now = db.utcnow()
    with db.get_engine().connect() as c:
        ids = [r.id for r in c.execute(eligible_query(now).limit(limit)).all()]
    sem = asyncio.Semaphore(cfg.digest_concurrency)
    paused = False

    async def one(sid):
        nonlocal paused
        async with sem:
            if paused:
                return None
            try:
                return await generate(fetcher, sid)
            except llm.LLMPaused:
                paused = True                        # account problem: stop, nothing counted against stories
            except Exception as e:
                log.warning("digest failed for %s: %s", sid, e)
                _failed_try(sid, e)
            return None

    made = [m for m in await asyncio.gather(*(one(s) for s in ids)) if m]
    out = {"made": sum(1 for m in made if m["status"] == "done"), "results": made}
    if not ids and not paused:                       # queue empty: upgrade older digests (cheap call each)
        with db.get_engine().connect() as c:
            up = [r.id for r in c.execute(upgrade_query(now).limit(cfg.digest_concurrency * 2)).all()]

        async def upgrade(sid):
            async with sem:
                try:
                    return await add_takeaways(sid)
                except Exception as e:
                    log.warning("takeaways failed for %s: %s", sid, e)
                    return False
        res = await asyncio.gather(*(upgrade(s) for s in up))
        out["upgraded"] = sum(1 for x in res if x)
        if up:
            out["results"] = [{"story_id": s, "status": "upgraded" if ok else "upgrade_failed"} for s, ok in zip(up, res)]
    return out


def mark_stale(conn, story_id: str) -> None:
    """Called when a new outlet joins a story that already has a digest. By default the digest is kept as written
    (one AI call per story); the story's links still list every outlet. DIGEST_REFRESH_ON_NEW_OUTLET=1 rewrites it."""
    if not S.settings.digest_refresh_on_new_outlet:
        return
    conn.execute(db.stories.update().where(db.stories.c.id == story_id, db.stories.c.digest_status == "done")
                 .values(digest_status="stale", digest_attempts=0))


def digest_json(value) -> dict | None:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value
