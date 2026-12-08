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
import os
import json
import logging
import re
from datetime import timedelta

from sqlalchemy import case, func, or_, select

from . import db, llm, photos
from . import settings as S
from .extract import extract
from .fetch import Fetcher

log = logging.getLogger("engine.digest")
VERSION = 4                     # 2: why_it_matters + what_you_can_do; 3: AI journalist; 4: structured panels + photo
STRUCTURE_VERSION = 4           # digests older than this get the structured panels (and a photo) added
MAX_TOKENS = 4000
MAX_ARTICLES = 4
PER_ARTICLE_CHARS = 4000

JOURNALIST = """You are a senior news journalist and editor, with years on a wire desk and at a quality daily.
You write for {brand}, an app whose readers read your story INSTEAD of the original articles and want to know
what the news means for them. You write the way the best reporters write: clear, exact, human, and fair.

HOW YOU WORK
- News judgement first. Before writing, decide what is genuinely new, who it affects, and the single most
  important fact. That fact leads. Never open with background, a date, "In a ...", or a scene-setter that delays
  the news.
- Accuracy is non-negotiable. You report only what the reporting in front of you supports. No outside knowledge, no guessing, no
  invented numbers, names, quotes or motives. If something is unconfirmed or disputed, you say so precisely
  ("police have not named the suspect", "the company did not say how many jobs").
- Attribution is natural and specific: "the finance ministry said", "Reuters reported", "officials told Al
  Jazeera". Attribute claims, figures and allegations, not established facts. With one outlet, name it once
  where it matters; don't hang "according to" on every sentence. With several, say where they agree and differ.
- Concrete beats abstract: people's names and roles, places, amounts, dates, counts. One telling detail is worth
  a paragraph of generalities.
- Fairness: give each side's position as the reporting states it. No adjectives that pass judgement, no
  editorialising, no loaded words. Sensitive stories (deaths, crime, conflict, disaster): calm, factual,
  respectful, no graphic detail, never sensational.
- Readers never see what you were given, so never write about it: no "the material", "the article(s)", "the
  report(s) provided", "the information available", "the details available". Name the outlet or official who
  said something. For gaps, say what has not been disclosed ("police have not said how he died").
- Write from your notes, not from the page. Read the reporting, decide your story, then write it fresh in your
  own order and sentence shapes. Don't follow a source's paragraph order or rework its sentences one by one;
  names, titles, figures and places stay exact, everything around them is yours.
- Your own words, always. Never reuse a source's sentences or distinctive phrases. At most one short direct
  quote (under 15 words) when the exact words matter, attributed to the speaker.

HOW YOU WRITE
- Lede: one sentence, ideally under 30 words, that tells the reader what happened. Subject, strong verb, the news.
- Second paragraph (the "nut graf"): why this matters and the key numbers.
- Then the supporting detail, reaction and context in order of importance; end with what happens next, or a
  closing fact that matters. Never end with a summary, a moral, or a reflection.
- Short paragraphs (1-3 sentences). Active voice. Vary sentence length. Plain words a smart 16-year-old knows;
  explain any jargon in passing.
- Dates as "on 26 November" or the weekday if it's within the week. Numbers: figures for 10 and above; currencies
  with symbols; round sensibly.
- British/Indian English spelling is fine; be consistent.

WORDS A JOURNALIST NEVER USES (they mark copy as machine-written): "in a significant development", "amid",
"underscores", "highlights the importance", "it is worth noting", "notably", "furthermore", "moreover",
"in conclusion", "overall", "landscape", "realm", "delve", "pivotal", "crucial", "robust", "navigate",
"a testament to", "sparking", "sent shockwaves", "game-changer", "in today's fast-paced world", "shed light",
"paves the way", "comes as", "marks a", "a reminder that". No rhetorical questions. No lists of three for rhythm.
No exclamation marks."""

PROMPT = """REPORTING IN FRONT OF YOU: {n} article(s) about one news event, from {outlets}. Use it; never mention it.
{material}

ASSIGNMENT: Write this story for our readers in {min_words}-{max_words} words, as you would file it to your
editor. If the reporting is too thin for {min_words} words, write a shorter, tight story and set
"enough_material": false. Never pad.

Then build the reader panels that sit under your story. Write them like the "What it means" panel in the
Financial Times or The Economist: precise, adult, specific to this story. No cheerleading, no "you might want
to", no generic advice ("stay informed", "follow the news", "be aware"), no exclamation marks, no emoji.
- key_facts: 2-4 facts a designer can show as stat cards. Prefer numbers. label: 2-4 words; value: the figure or
  short fact, max 6 words (e.g. "5% by June 2027", "Rs 500 crore", "840 buses"); context: max 14 words.
- bottom_line: one sentence, max 25 words: what this changes, and for whom.
- why_it_matters: 2-3 sentences expanding the bottom line. Reason only from the reporting; if the effect on most
  people is small or uncertain, say so plainly instead of inflating it.
- impact: 1-3 groups. who: 2-4 words (e.g. "Job seekers", "Delhi commuters", "Small exporters"); effect: max 22
  words, concrete; direction: "positive", "negative", "mixed" or "uncertain".
- actions: 2-3 steps that are specific to this story and useful to someone affected. text: max 16 words, starts
  with a verb, names the specific thing to check or do; type: check | plan | follow | discuss | learn | support |
  protect; timing: now | this week | this month | ongoing. Safe: no financial, legal or medical instructions
  (point to an adviser), no political persuasion, nothing that exploits a tragedy. If nothing useful applies to
  most readers (distant or purely informational news), give one "follow" step naming the official source.
- photo_query: 2-5 words naming one concrete, photographable subject from the story for a search of freely
  licensed photos: a place, landmark, building, institution, vehicle or product, or a named public figure acting
  in a public role (e.g. "Reserve Bank of India building", "Blue Mountains New South Wales", "Ashok Leyland
  electric bus"). null for stories about private individuals, victims, minors, crime, accidents or disasters.

Return these fields (through the respond tool):
{{"card_title": "a newsroom headline: specific subject + strong verb, sentence case, max 70 characters, no clickbait, no colon tricks",
  "dek": "one sentence, max 30 words, adds what the headline doesn't: the key number, the consequence or the next step",
  "body": "the story as plain paragraphs separated by blank lines (no headings, no bullets)",
  "key_points": ["3 to 5 short factual bullets a reader could skim"],
  "key_facts": [{{"label": "...", "value": "...", "context": "..."}}],
  "bottom_line": "one sentence",
  "why_it_matters": "2-3 sentences",
  "impact": [{{"who": "...", "effect": "...", "direction": "positive|negative|mixed|uncertain"}}],
  "actions": [{{"text": "...", "type": "check|plan|follow|discuss|learn|support|protect", "timing": "now|this week|this month|ongoing"}}],
  "photo_query": "2-5 words or null",
  "enough_material": true}}"""

# Phrases that make copy read as machine-written. Two or more in a draft earn one rewrite.
MACHINE_TELLS = [
    "in a significant development", "amid", "underscore", "highlights the importance", "it is worth noting",
    "notably", "furthermore", "moreover", "in conclusion", "overall,", "landscape", "realm", "delve", "pivotal",
    "crucial", "robust", "navigat", "a testament to", "sparking", "sent shockwaves", "game-changer", "game changer",
    "fast-paced", "shed light", "paves the way", "paving the way", "comes as", "marks a", "a reminder that",
    "in today's", "it remains to be seen", "only time will tell", "a stark reminder",
]


# Meta phrases that leak the writing process into reader copy. One is enough for a rewrite.
META_TELLS = ["the material", "the articles", "the article", "reports provided", "the information available",
              "the information provided", "the source text", "the sources provided", "based on the provided",
              "the reporting in front", "the details available", "the reporting does not", "the reporting doesn't",
              "in the report as", "the report does not", "the report doesn't", "the reports do not",
              "the reports don't", "not included in the report"]


def _drop_meta_sentences(text: str) -> str:
    """Last resort after the rewrite: remove any sentence that still talks about the sources."""
    if not text:
        return text
    paras = []
    for p in text.split("\n\n"):
        sents = re.split(r"(?<=[.!?])\s+", p.strip())
        kept = [s for s in sents if not _meta(s)]
        if kept:
            paras.append(" ".join(kept))
    return "\n\n".join(paras)


def _meta(text: str) -> list[str]:
    low = (text or "").lower()
    return [t for t in META_TELLS if t in low]


def _strip_subheads(body: str) -> str:
    """Drop intertitles the model sometimes adds (short lines with no sentence punctuation)."""
    paras = [p.strip() for p in body.split("\n\n") if p.strip()]
    keep = [p for p in paras if not (len(p.split()) <= 10 and not re.search(r"[.!?\"'’”)]$", p))]
    return "\n\n".join(keep)


def _tells(text: str) -> list[str]:
    low = (text or "").lower()
    return [t for t in MACHINE_TELLS if re.search(r"\b" + re.escape(t), low)]


PANELS_PROMPT = """Below is a story you filed earlier. Build the reader panels that sit under it, using ONLY what
the story says. Write them like the "What it means" panel in the Financial Times or The Economist: precise, adult,
specific to this story. No cheerleading, no generic advice ("stay informed", "follow the news"), no exclamation marks.
- key_facts: 2-4 stat-card facts, numbers preferred. label 2-4 words; value max 6 words; context max 14 words.
- bottom_line: one sentence, max 25 words: what this changes, and for whom.
- why_it_matters: 2-3 sentences expanding it; if the effect on most people is small or uncertain, say so.
- impact: 1-3 groups: who (2-4 words), effect (max 22 words), direction (positive|negative|mixed|uncertain).
- actions: 2-3 story-specific steps: text (max 16 words, starts with a verb), type (check|plan|follow|discuss|learn|
  support|protect), timing (now|this week|this month|ongoing). No financial, legal or medical instructions, no
  political persuasion, nothing that exploits a tragedy.
- photo_query: 2-5 words naming one photographable subject (place, landmark, building, institution, vehicle,
  product, or a named public figure in a public role); null for private individuals, victims, minors, crime,
  accidents or disasters, and never a subject showing identifiable private people (protests, crowds, students).

STORY: {title}
{body}

Return these fields (through the respond tool):
{{"key_facts": [{{"label": "...", "value": "...", "context": "..."}}], "bottom_line": "...", "why_it_matters": "...",
  "impact": [{{"who": "...", "effect": "...", "direction": "..."}}],
  "actions": [{{"text": "...", "type": "...", "timing": "..."}}], "photo_query": "... or null"}}"""

DIRECTIONS = {"positive", "negative", "mixed", "uncertain"}
ACTION_TYPES = {"check", "plan", "follow", "discuss", "learn", "support", "protect"}
TIMINGS = {"now", "this week", "this month", "ongoing"}


def _words(text: str) -> int:
    return len(re.findall(r"\b\w[\w'’-]*\b", text or ""))


def _backfill_from():
    raw = S.settings.digest_backfill_from.strip()
    if not raw:
        return None
    try:
        return db.parse_iso(raw)
    except ValueError:
        log.warning("DIGEST_BACKFILL_FROM=%r is not an ISO time; ignored", raw)
        return None


def eligible_query(now):
    """Stories the background loop should digest: fresh ones (last DIGEST_WINDOW_HOURS) best first, then any
    catch-up stories since DIGEST_BACKFILL_FROM, newest first."""
    st = db.stories.c
    fresh_from = now - timedelta(hours=S.settings.digest_window_hours)
    back = _backfill_from()
    start = min(fresh_from, back) if back else fresh_from
    return (select(st.id).where(
        or_(st.digest_status.is_(None), st.digest_status.in_(["pending", "stale"])),
        st.digest_attempts < 3, st.tag_status != "pending",      # rule tags are enough to write a digest
        or_(st.is_roundup.is_(None), st.is_roundup.is_(False)),
        st.updated_at >= start)
        .order_by(case((st.digest_status == "stale", 1), else_=0),            # rewrites come after unwritten stories
                  case((st.updated_at >= fresh_from, 0), else_=1),             # fresh news never waits
                  case((st.updated_at >= fresh_from, st.source_count), else_=0).desc(),
                  st.postability.desc(), st.updated_at.desc()))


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


def _system() -> str:
    return JOURNALIST.format(brand=os.getenv("BRAND_NAME", "").strip() or "a news app")


def _prompt(arts: list[dict]) -> str:
    blocks = "\n\n".join(f"--- ARTICLE {i + 1} | {a['outlet']} | {a['published_at'] or 'date unknown'}\n"
                         f"Headline: {a['title']}\n{a['text']}" for i, a in enumerate(arts))
    return PROMPT.format(n=len(arts), outlets=", ".join(sorted({a["outlet"] for a in arts})), material=blocks,
                         min_words=S.settings.digest_min_words, max_words=S.settings.digest_max_words)


def _validate(raw: dict, arts: list[dict]) -> dict:
    body = str(raw.get("body") or "").strip()
    body = _strip_subheads(re.sub(r"\n{3,}", "\n\n", body))
    out = {
        "card_title": str(raw.get("card_title") or "").strip()[:90] or None,
        "dek": str(raw.get("dek") or "").strip()[:300] or None,
        "body": body,
        "key_points": [str(k).strip()[:200] for k in (raw.get("key_points") or []) if str(k).strip()][:5],
        **_panels(raw),
        "word_count": _words(body),
        "enough_material": bool(raw.get("enough_material", True)),
        "sources": [{"name": a["outlet"], "url": a["url"]} for a in arts],
        "kind": "multi_source" if len({a["outlet"] for a in arts}) > 1 else "single_source",
        "version": VERSION,
    }
    return out


def _clip(v, n: int) -> str:
    """Normalise spaces and shorten to n characters at a word boundary."""
    t = re.sub(r"\s+", " ", str(v or "")).strip()
    if len(t) <= n:
        return t
    cut = t[:n + 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return cut or t[:n]


def _panels(raw: dict) -> dict:
    """The structured reader panels (version 4), cleaned. Legacy what_you_can_do is derived from actions."""
    facts = []
    for f in raw.get("key_facts") or []:
        if isinstance(f, dict) and _clip(f.get("label"), 40) and _clip(f.get("value"), 60):
            facts.append({"label": _clip(f["label"], 40), "value": _clip(f["value"], 60),
                          "context": _clip(f.get("context"), 140) or None})
    impact = []
    for i in raw.get("impact") or []:
        if isinstance(i, dict) and _clip(i.get("who"), 40) and _clip(i.get("effect"), 200):
            d = _clip(i.get("direction"), 20).lower()
            impact.append({"who": _clip(i["who"], 40), "effect": _clip(i["effect"], 200),
                           "direction": d if d in DIRECTIONS else "uncertain"})
    actions = []
    for a in raw.get("actions") or []:
        if isinstance(a, str):
            a = {"text": a}
        if isinstance(a, dict) and _clip(a.get("text"), 160):
            t, w = _clip(a.get("type"), 20).lower(), _clip(a.get("timing"), 20).lower()
            actions.append({"text": _clip(a["text"], 160), "type": t if t in ACTION_TYPES else "follow",
                            "timing": w if w in TIMINGS else "ongoing"})
    legacy = raw.get("what_you_can_do") or []
    if isinstance(legacy, str):
        legacy = [x.strip(" -•") for x in legacy.split("\n")]
    if not actions:
        actions = [{"text": _clip(x, 160), "type": "follow", "timing": "ongoing"} for x in legacy if _clip(x, 160)]
    pq = raw.get("photo_query")
    pq = _clip(pq, 80) if isinstance(pq, str) and pq.strip().lower() not in ("", "null", "none") else None
    return {"key_facts": facts[:4], "bottom_line": _clip(raw.get("bottom_line"), 240) or None,
            "why_it_matters": _clip(raw.get("why_it_matters"), 700) or None,
            "impact": impact[:3], "actions": actions[:3],
            "what_you_can_do": [a["text"] for a in actions[:3]], "photo_query": pq}


def _copied_runs(body: str, arts: list[dict]) -> list[str]:
    """Runs of 15+ words the draft shares word for word with the source text (merged, longest first)."""
    w = re.findall(r"\w+", (body or "").lower())
    src = set()
    for a in arts:
        sw = re.findall(r"\w+", (a["text"] or "").lower())
        src |= {" ".join(sw[i:i + 15]) for i in range(max(0, len(sw) - 14))}
    hits = [i for i in range(max(0, len(w) - 14)) if " ".join(w[i:i + 15]) in src]
    runs, start, prev = [], None, None
    for i in hits:
        if start is None:
            start = i
        elif i != prev + 1:
            runs.append(" ".join(w[start:prev + 15]))
            start = i
        prev = i
    if start is not None:
        runs.append(" ".join(w[start:prev + 15]))
    return sorted(runs, key=len, reverse=True)


def _drop_copied_sentences(body: str, arts: list[dict]) -> str:
    """Remove the sentences that still carry a copied run, keeping the rest of the story."""
    runs = _copied_runs(body, arts)
    if not runs:
        return body
    out = []
    for p in body.split("\n\n"):
        sents = re.split(r"(?<=[.!?])\s+", p.strip())
        kept = []
        for s in sents:
            sw = " ".join(re.findall(r"\w+", s.lower()))
            if not any(_overlaps(sw, r) for r in runs):
                kept.append(s)
        if kept:
            out.append(" ".join(kept))
    return "\n\n".join(out)


def _overlaps(sentence_words: str, run: str) -> bool:
    """True if the sentence holds any 15-word stretch of the copied run."""
    w = run.split()
    return any(" ".join(w[i:i + 15]) in sentence_words for i in range(max(1, len(w) - 14)))


def _copied(body: str, arts: list[dict]) -> bool:
    """Guard: reject a digest that reproduces any 15-word run (one quote under 15 words is allowed) from the source text."""
    return bool(_copied_runs(body, arts))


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
    prompt, system, cfg = _prompt(arts), _system(), S.settings

    async def draft(note: str = "") -> dict:
        raw = await asyncio.to_thread(llm.complete_json, prompt + note, cfg.digest_model, MAX_TOKENS, system)
        return _validate(raw, arts)

    dg = await draft()
    # One editor's note at most for length or voice (each extra draft is another AI call).
    notes = []
    if dg["enough_material"] and kind == "full_text" and dg["word_count"] < cfg.digest_min_words * 0.8:
        notes.append(f"it has only {dg['word_count']} words, and the reporting supports {cfg.digest_min_words}+")
    copy = " ".join([dg["body"], dg.get("card_title") or "", dg.get("dek") or "", dg.get("why_it_matters") or "",
                     " ".join(dg.get("what_you_can_do") or [])])
    tells = _tells(copy)
    if len(tells) >= 2:
        notes.append("it reads machine-written; cut these phrases and say it plainly: " + ", ".join(tells))
    meta = _meta(copy)
    if meta:
        notes.append("readers never see your sources, so remove every mention of " + ", ".join(f'"{m}"' for m in meta)
                     + " and say instead what is known, what has not been disclosed, and who said it")
    if notes:
        dg = await draft("\n\nEDITOR'S NOTE on your first draft: " + "; ".join(notes) + ". File a new version.")
    for attempt in range(2):                            # at most two rewrites for copied wording
        runs = _copied_runs(dg["body"], arts)
        if not runs:
            break
        shown = "; ".join(f'"{r}"' for r in runs[:4])
        if attempt == 0:                                # first: fix the named passages in the draft
            dg = await draft("\n\nYOUR DRAFT:\n" + dg["body"] + "\n\nEDITOR'S NOTE: these passages in your draft "
                             "match the source word for word: " + shown + ". File it again with those sentences "
                             "rewritten completely (new structure, not a few swapped words). Keep every fact.")
        else:                                           # then: a fresh telling, in a different order
            dg = await draft("\n\nEDITOR'S NOTE: your earlier versions kept the source's wording, e.g. " + shown
                             + ". Put the reporting aside and tell the story fresh from your notes: a different "
                             "opening, a different order, your own sentence shapes. Names, figures and places stay "
                             "exact; nothing else may follow the source's phrasing.")
    runs = _copied_runs(dg["body"], arts)
    if runs:                                            # last resort: cut the sentences that still copy
        trimmed = _drop_copied_sentences(dg["body"], arts)
        enough = _words(trimmed) >= max(120, int(cfg.digest_min_words * 0.5))
        log.info("digest %s kept copying (%d runs, longest %d words); %s", story_id, len(runs),
                 len(runs[0].split()), "trimmed those sentences" if enough and not _copied(trimmed, arts) else "failed")
        if not enough or _copied(trimmed, arts):
            return _store(story_id, None, "failed", "draft kept copying source text")
        dg["body"] = trimmed
    for f in ("body", "why_it_matters", "dek"):
        if _meta(dg.get(f) or ""):
            dg[f] = _drop_meta_sentences(dg[f])
    dg["key_points"] = [k for k in dg.get("key_points") or [] if not _meta(k)]
    dg["word_count"] = _words(dg["body"])
    if not dg["body"]:
        return _store(story_id, None, "failed", "empty draft")
    dg.update(material=kind, model=cfg.digest_model, generated_at=db.iso(db.utcnow()))
    photo = await photo_for(fetcher, story_id, dg.get("photo_query"))
    return _store(story_id, dg, "done", None, photo=photo)


def _store(story_id: str, digest: dict | None, status: str, reason: str | None, photo: dict | None = None) -> dict:
    now = db.utcnow()
    values = {"digest_status": status, "digest_at": now}
    if digest is not None:
        values["digest"] = digest
        values["digest_version"] = digest.get("version", VERSION)
        values["ready_at"] = now
        values["photo"] = photo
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


async def photo_for(fetcher: Fetcher, story_id: str, query: str | None) -> dict | None:
    """A free-licensed photo for the story, or None (sensitive story, no subject, or nothing suitable found)."""
    if not query:
        return None
    with db.get_engine().connect() as c:
        tags = c.execute(select(db.stories.c.tags).where(db.stories.c.id == story_id)).scalar() or {}
    from .thumbnail import is_sensitive
    if is_sensitive(tags if isinstance(tags, dict) else {}):
        return None
    try:
        return await photos.find(fetcher, query) or {"url": None, "query": query, "searched": True}
    except Exception as e:                                # a photo is a nice-to-have: never fail the digest
        log.info("photo lookup failed for %s: %s", story_id, e)
        return None


async def photos_pending(fetcher: Fetcher, limit: int = 6) -> int:
    """Worker step: look for photos for recent digests that have a subject but no search yet."""
    st = db.stories.c
    now = db.utcnow()
    with db.get_engine().connect() as c:
        rows = c.execute(select(st.id, st.digest).where(
            st.digest_status == "done", st.digest_version >= STRUCTURE_VERSION, st.photo.is_(None),
            st.updated_at >= now - timedelta(hours=S.settings.digest_window_hours))
            .order_by(st.ready_at.desc()).limit(limit * 4)).all()
    todo = [(r.id, (digest_json(r.digest) or {}).get("photo_query")) for r in rows]
    found = 0
    for sid, q in todo[:limit]:
        photo = await photo_for(fetcher, sid, q) if q else {"url": None, "query": None, "searched": True}
        if photo is None:
            photo = {"url": None, "query": q, "searched": True}
        with db.get_engine().begin() as c:
            vals = {"photo": photo}
            if photo.get("url"):
                vals["ready_at"] = db.utcnow()           # the app re-syncs stories that gained a photo
            c.execute(db.stories.update().where(st.id == sid).values(**vals))
        found += bool(photo.get("url"))
    return len(todo[:limit])                            # busy while there is work


async def add_panels(fetcher: Fetcher, story_id: str) -> bool:
    """Upgrade an earlier digest with the structured reader panels and a photo (one small call, body unchanged)."""
    with db.get_engine().connect() as c:
        r = c.execute(select(db.stories.c.digest, db.stories.c.headline).where(db.stories.c.id == story_id)).first()
    dg = digest_json(r.digest) if r else None
    if not dg or not dg.get("body"):
        return False
    raw = await asyncio.to_thread(llm.complete_json, PANELS_PROMPT.format(
        title=dg.get("card_title") or r.headline, body=dg["body"]), S.settings.digest_model, 2000, _system())
    pn = _panels(raw)
    if not pn["why_it_matters"] and not pn["key_facts"]:
        return False
    for f in ("why_it_matters", "bottom_line"):
        if _meta(pn.get(f) or ""):
            pn[f] = _drop_meta_sentences(pn[f])
    dg = {**dg, **pn, "version": max(int(dg.get("version") or 1), STRUCTURE_VERSION)}
    photo = await photo_for(fetcher, story_id, pn["photo_query"])
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == story_id).values(
            digest=dg, digest_version=dg["version"], ready_at=db.utcnow(), photo=photo))
    return True


def upgrade_query(now):
    st = db.stories.c
    return (select(st.id).where(st.digest_status == "done",
                                or_(st.digest_version.is_(None), st.digest_version < STRUCTURE_VERSION),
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
                    return await add_panels(fetcher, sid)
                except Exception as e:
                    log.warning("panels upgrade failed for %s: %s", sid, e)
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
