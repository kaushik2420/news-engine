import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, select

from engine import db, digest, llm, photos, service
from tests.conftest import ADMIN, READ, full_cycle, run

A = {"Authorization": f"Bearer {ADMIN}"}
R = {"Authorization": f"Bearer {READ}"}
FILLER = ("Officials outlined the plan in detail while analysts weighed what the change could mean for users "
          "businesses and regulators across several markets over the coming months ").split()


def body_of(n_words: int) -> str:
    words = (FILLER * (n_words // len(FILLER) + 1))[:n_words]
    paras = [" ".join(words[i:i + 60]) + "." for i in range(0, len(words), 60)]
    return "\n\n".join(paras)


@pytest.fixture()
def fake_llm(monkeypatch):
    calls = []

    def complete_json(prompt, model, max_tokens=1500, system=None):
        calls.append(prompt)
        return {"card_title": "WhatsApp adds scheduled messages", "dek": "Users can now queue messages up to 14 days ahead.",
                "body": body_of(320), "key_points": ["Scheduling up to 14 days", "Works in groups"],
                "why_it_matters": "People who message across time zones can plan ahead.",
                "what_you_can_do": ["Update WhatsApp to get the feature", "Try scheduling a group reminder"],
                "enough_material": True}
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "complete_json", complete_json)
    return calls


def whatsapp_id():
    return service.list_stories(q="whatsapp", since_hours=72)["items"][0]["id"]


def test_digest_is_generated_from_all_outlets_and_stored(engine_env, fake_llm):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    with db.get_engine().begin() as c:                 # the worker already wrote it in full_cycle: start clean
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(digest=None, digest_status=None))
    out = run(digest.generate(engine_env["fetcher"], sid))
    assert out["status"] == "done" and 300 <= out["word_count"] <= 340
    prompt = fake_llm[-1]
    assert "Inc42" in prompt and "TechCrunch" in prompt and "250-500 words" in prompt   # both outlets, length rule
    s = service.get_story(sid)
    assert s["digest_status"] == "ready" and s["card_title"] == "WhatsApp adds scheduled messages"
    dg = s["digest"]
    assert dg["kind"] == "multi_source" and {x["name"] for x in dg["sources"]} == {"Inc42", "TechCrunch"}
    assert dg["model"] and dg["generated_at"] and len(dg["key_points"]) == 2
    listed = service.list_stories(q="whatsapp", since_hours=72)["items"][0]
    assert "digest" not in listed and listed["dek"]                     # lists stay light unless asked
    assert service.list_stories(q="whatsapp", since_hours=72, include_digest=True)["items"][0]["digest"]["body"]


def test_copy_guard_rejects_drafts_that_reuse_source_sentences(engine_env, monkeypatch):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    with db.get_engine().connect() as c:
        src = c.execute(select(db.articles.c.summary).where(db.articles.c.story_id == sid)).first().summary
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: {"card_title": "x", "dek": "y", "enough_material": True,
                                                                "body": src + "\n\n" + body_of(250), "key_points": []})
    out = run(digest.generate(engine_env["fetcher"], sid))      # the copied sentence is cut, the story kept
    assert out["status"] == "done"
    body = service.get_digest(sid)["digest"]["body"]
    assert not digest._copied(body, [{"text": src}]) and src[:40] not in body
    with db.get_engine().begin() as c:                          # a draft that is mostly copied still fails
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(digest=None, digest_status=None))
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: {"card_title": "x", "dek": "y", "enough_material": True,
                                                                "body": src + "\n\n" + body_of(40), "key_points": []})
    out = run(digest.generate(engine_env["fetcher"], sid))
    assert out["status"] == "failed" and "copying" in out["reason"]
    assert service.get_story(sid)["digest_status"] == "unavailable"


def test_digest_is_written_once(engine_env, fake_llm):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    calls = len(fake_llm)
    for _ in range(3):                                  # reading again (worker, API, MCP) never calls the AI
        assert run(digest.generate(engine_env["fetcher"], sid))["status"] == "already_done"
        run(digest.generate_on_demand(engine_env["fetcher"], sid))
        service.get_digest(sid)
    assert len(fake_llm) == calls
    assert run(digest.generate(engine_env["fetcher"], sid, force=True))["status"] == "done"   # admin rewrite only
    assert len(fake_llm) == calls + 1
    from api.app import create_app
    with TestClient(create_app()) as c:
        assert c.get(f"/v1/stories/{sid}/digest", headers=R).json()["status"] == "ready"
    assert len(fake_llm) == calls + 1


def test_new_outlet_keeps_the_digest(engine_env, fake_llm):
    _new_outlet_joins(engine_env)
    assert service.get_story(whatsapp_id())["digest_status"] == "ready"      # kept: one AI call per story


def test_new_outlet_can_refresh_the_digest_when_enabled(engine_env, fake_llm, monkeypatch):
    from engine import settings
    monkeypatch.setattr(settings.settings, "digest_refresh_on_new_outlet", True)
    _new_outlet_joins(engine_env)
    assert service.get_story(whatsapp_id())["digest_status"] == "updating"   # old digest still served meanwhile


def _new_outlet_joins(engine_env):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    run(digest.generate(engine_env["fetcher"], sid))
    from engine.cluster import Clusterer
    with db.get_engine().begin() as c:          # a third outlet reports the same event
        c.execute(db.sources.insert().values(id="third", name="Third", enabled=False))
        c.execute(db.articles.insert().values(id="x3", source_id="third", url="https://third.example/wa",
                                              title="WhatsApp rolls out message scheduling for chats, up to 14 days ahead",
                                              summary="WhatsApp users can schedule messages 14 days in advance.",
                                              published_at=db.utcnow(), created_at=db.utcnow()))
        sid2, created = Clusterer(c).assign(c, {"id": "x3", "source_id": "third", "title":
                                               "WhatsApp rolls out message scheduling for chats, up to 14 days ahead",
                                               "summary": "WhatsApp users can schedule messages 14 days in advance.",
                                               "published_at": db.utcnow()})
    assert sid2 == sid and not created
    assert service.get_story(sid)["digest"]["body"]


def test_background_digests_respect_budget_and_wait_for_tags(engine_env, fake_llm, monkeypatch):
    full_cycle(engine_env["fetcher"])
    with db.get_engine().begin() as c:        # full_cycle already digested some (LLM mocked): start clean
        c.execute(db.stories.update().values(tag_status="pending", digest=None, digest_status=None, digest_at=None,
                                             digest_attempts=0))
    assert run(digest.digest_pending(engine_env["fetcher"]))["made"] == 0          # untagged: not eligible yet
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().values(tag_status="rules"))                   # rule tags are enough
    from engine import settings
    monkeypatch.setattr(settings.settings, "digest_per_hour", 2)
    assert run(digest.digest_pending(engine_env["fetcher"], limit=5))["made"] == 2
    assert run(digest.digest_pending(engine_env["fetcher"], limit=5))["mode"] == "budget_reached"
    with db.get_engine().connect() as c:                                            # best stories first
        done = c.execute(select(db.stories.c.source_count).where(db.stories.c.digest_status == "done")).all()
    assert all(r.source_count == 2 for r in done)


def test_without_llm_key_digests_are_off(engine_env):
    full_cycle(engine_env["fetcher"])
    assert run(digest.digest_pending(engine_env["fetcher"]))["mode"] == "off"
    from api.app import create_app
    with TestClient(create_app()) as c:
        r = c.get(f"/v1/stories/{whatsapp_id()}/digest", headers=R).json()
        assert r["status"] == "not_ready" and r["digest"] is None


def test_digest_routes_mcp_and_briefs(engine_env, fake_llm):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    from api.app import create_app
    with TestClient(create_app()) as c:
        r = c.get(f"/v1/stories/{sid}/digest", headers=R).json()                 # generated on demand
        assert r["status"] == "ready" and r["digest"]["word_count"] > 250
        assert c.post(f"/v1/stories/{sid}/digest", headers=R).status_code == 403 # regenerate needs admin
        assert c.post(f"/v1/stories/{sid}/digest", headers=A).json()["status"] == "ready"
        b = c.post(f"/v1/stories/{sid}/brief", headers=R, json={"platform": "linkedin"}).json()
        assert "Officials outlined the plan" in b["prompt"]                         # briefs use the digest
        h = {**A, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        m = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "get_story_digest", "arguments": {"story_id": sid}}})
        assert json.loads(m.json()["result"]["content"][0]["text"])["digest"]["card_title"]


def test_thumbnails_are_public_cached_png(engine_env, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://engine.backyardsaas.com")
    from engine import settings
    settings.reload()
    full_cycle(engine_env["fetcher"])
    s = service.list_stories(q="whatsapp", since_hours=72)["items"][0]
    assert s["thumbnail"]["wide"] == f"https://engine.backyardsaas.com/thumbnails/{s['id']}.png"
    from api.app import create_app
    with TestClient(create_app()) as c:
        r = c.get(f"/thumbnails/{s['id']}.png")                                     # no key needed
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        assert Image.open(io.BytesIO(r.content)).size == (1200, 630)
        sq = c.get(f"/thumbnails/{s['id']}.png", params={"size": "square"})
        assert Image.open(io.BytesIO(sq.content)).size == (1080, 1080)
        again = c.get(f"/thumbnails/{s['id']}.png", headers={"If-None-Match": r.headers["etag"]})
        assert again.status_code == 304
        assert c.get("/thumbnails/nope.png").status_code == 404
        assert c.get(f"/thumbnails/{s['id']}.png", params={"size": "huge"}).status_code == 422


def test_every_category_renders(engine_env):
    from engine import tagger, thumbnail
    for cat in tagger.taxonomy()["category"]:
        png = thumbnail.render({"id": cat, "headline": "A headline long enough to wrap onto a few lines of the card "
                                "so that fitting and ellipsis are exercised properly", "tags": {"category": [cat],
                                "region": ["India"]}, "source_count": 3, "sources": ["A", "B", "C", "D"]}, "square")
        assert png[:8] == b"\x89PNG\r\n\x1a\n"


def test_sensitive_stories_get_a_sober_card():
    from engine import thumbnail
    assert thumbnail.is_sensitive({"category": ["Entertainment", "Crime & Justice"]})
    assert thumbnail.is_sensitive({"category": ["World"], "news_type": "Disaster / emergency"})
    assert thumbnail.is_sensitive({"category": ["World"], "tone": "Negative"})
    assert not thumbnail.is_sensitive({"category": ["Sports"], "tone": "Positive"})
    a = thumbnail.render({"id": "x", "headline": "Actor to stand trial", "source_count": 6, "sources": ["A"],
                          "tags": {"category": ["Entertainment", "Crime & Justice"]}}, "wide")
    b = thumbnail.render({"id": "x", "headline": "Actor to stand trial", "source_count": 6, "sources": ["A"],
                          "tags": {"category": ["Entertainment"]}}, "wide")
    assert a != b


def test_missing_digest_explains_why(engine_env):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    r = service.get_digest(sid)
    assert r["status"] == "not_ready" and r["llm_enabled"] is False and "ANTHROPIC_API_KEY" in r["reason"]
    from api.app import create_app
    with TestClient(create_app()) as c:
        h = c.get("/health").json()
        assert h["api_llm_enabled"] is False and "worker_llm_enabled" in h


class _BillingError(Exception):
    status_code = 400


def _out_of_credits(*a, **k):
    e = _BillingError("Error code: 400 - Your credit balance is too low to access the Anthropic API.")
    why = llm.account_problem(e)
    llm.pause(why)
    raise llm.LLMPaused(why)


def test_account_errors_are_recognised():
    assert "credits" in llm.account_problem(_BillingError("Your credit balance is too low"))
    e = Exception("bad key"); e.status_code = 401
    assert "rejected" in llm.account_problem(e)
    e = Exception("overloaded"); e.status_code = 529
    assert llm.account_problem(e) is None                       # ordinary errors still count as a failed try


def test_out_of_credits_pauses_ai_instead_of_failing_stories(engine_env, monkeypatch):
    from engine import ingest, tagger
    full_cycle(engine_env["fetcher"])                          # no key: everything rule-tagged
    with db.get_engine().connect() as c:
        before = dict(c.execute(select(db.stories.c.id, db.stories.c.tag_attempts)).all())
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(tagger, "llm_tag", _out_of_credits)
    out = run(ingest.tag_pending())
    assert out["mode"] == "paused" and out["failed"] == 0
    with db.get_engine().connect() as c:
        rows = c.execute(select(db.stories.c.id, db.stories.c.tag_status, db.stories.c.tag_attempts)).all()
    assert {r.tag_status for r in rows} == {"rules"}
    assert all(r.tag_attempts == before[r.id] for r in rows)    # nobody's attempts used up
    assert run(ingest.tag_pending())["mode"] == "rules"         # stays paused, no AI calls
    sid = whatsapp_id()
    monkeypatch.setattr(llm, "complete_json", _out_of_credits)
    assert run(digest.digest_pending(engine_env["fetcher"]))["mode"] == "paused"
    r = service.get_digest(sid)
    assert r["digest"] is None and "credits" in r["reason"] and r["llm_paused"]


def test_paused_digest_puts_story_back(engine_env, monkeypatch):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "complete_json", _out_of_credits)
    with pytest.raises(llm.LLMPaused):
        run(digest.generate(engine_env["fetcher"], sid))
    with db.get_engine().connect() as c:
        st = c.execute(select(db.stories.c.digest_status, db.stories.c.digest_attempts).where(db.stories.c.id == sid)).first()
    assert st.digest_status is None and not st.digest_attempts
    run(digest.generate_on_demand(engine_env["fetcher"], sid))  # on-demand never raises; reason explains
    assert "paused" in service.get_digest(sid)["reason"]


def test_failed_stories_can_be_requeued_once(engine_env):
    from engine import worker
    full_cycle(engine_env["fetcher"])
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().values(tag_status="failed", tag_attempts=3))
        total = c.execute(select(func.count()).select_from(db.stories)).scalar()
    assert worker.apply_one_off_requeues() == total
    assert worker.apply_one_off_requeues() == 0                 # one-off: never runs twice
    with db.get_engine().connect() as c:
        assert {tuple(r) for r in c.execute(select(db.stories.c.tag_status, db.stories.c.tag_attempts)).all()} == {("rules", 0)}
    from api.app import create_app
    with TestClient(create_app()) as cl:
        assert cl.post("/v1/admin/requeue-failed-tags", headers=R).status_code == 403
        assert cl.post("/v1/admin/requeue-failed-tags", headers=A).json() == {"requeued": 0}


def test_digest_carries_the_so_what(engine_env, fake_llm):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    run(digest.generate(engine_env["fetcher"], sid))
    dg = service.get_digest(sid)["digest"]
    assert dg["why_it_matters"].startswith("People") and len(dg["what_you_can_do"]) == 2 and dg["version"] == digest.VERSION


def test_old_digests_get_panels_and_photo_once_queue_is_empty(engine_env, fake_llm, monkeypatch):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    with db.get_engine().begin() as c:                      # a version-3 digest; nothing else queued
        dg = digest.digest_json(c.execute(select(db.stories.c.digest).where(db.stories.c.id == sid)).scalar())
        old = {k: v for k, v in dg.items() if k not in ("key_facts", "impact", "actions", "bottom_line")} | {"version": 3}
        c.execute(db.stories.update().values(digest_status="skipped"))
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(digest=old, digest_status="done",
                                                                           digest_version=3))
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: {
        "key_facts": [{"label": "Schedule ahead", "value": "14 days", "context": "for chats and groups"}],
        "bottom_line": "Scheduling arrives for WhatsApp users.", "why_it_matters": "Planning gets easier.",
        "impact": [{"who": "Remote teams", "effect": "Can time messages for colleagues abroad.", "direction": "positive"}],
        "actions": [{"text": "Update WhatsApp to the latest version", "type": "check", "timing": "now"}],
        "photo_query": "WhatsApp logo"})
    async def fake_find(fetcher, q):
        return {"url": "https://upload.wikimedia.org/x.jpg", "width": 1200, "height": 800, "credit": "A / CC BY 4.0",
                "author": "A", "license": "CC BY 4.0", "license_url": None, "source_url": "https://commons/x",
                "provider": "Wikimedia Commons"}
    monkeypatch.setattr(photos, "find", fake_find)
    out = run(digest.digest_pending(engine_env["fetcher"]))
    assert out["upgraded"] == 1
    st = service.get_story(sid)
    new = st["digest"]
    assert new["key_facts"][0]["value"] == "14 days" and new["impact"][0]["direction"] == "positive"
    assert new["actions"][0]["type"] == "check" and new["what_you_can_do"] == ["Update WhatsApp to the latest version"]
    assert new["body"] == old["body"] and new["version"] == 4
    assert st["photo"]["license"] == "CC BY 4.0" and st["hero_image"]["kind"] == "photo"
    assert run(digest.digest_pending(engine_env["fetcher"])).get("upgraded") == 0    # done once


def test_digest_errors_end_as_failed_not_stuck_pending(engine_env, monkeypatch):
    full_cycle(engine_env["fetcher"])
    monkeypatch.setattr(llm, "available", lambda: True)

    def broken(*a, **k):
        raise ValueError("Unterminated string")
    monkeypatch.setattr(llm, "complete_json", broken)
    sid = whatsapp_id()
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().values(digest_status="done"))          # only this story is eligible
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(digest_status=None, digest_attempts=0))
    for _ in range(3):
        run(digest.digest_pending(engine_env["fetcher"]))
    r = service.get_digest(sid)
    assert r["status"] == "unavailable" and "failed 3 times" in r["reason"]


def test_structured_reply_comes_from_the_tool_call(monkeypatch):
    class Block:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class Msg:
        stop_reason = "tool_use"
        content = [Block(type="tool_use", input={"body": 'He said "hi"\nand left', "key_points": []})]
    seen = {}

    def fake_call(model, max_tokens, prompt, system, **extra):
        seen.update(extra)
        return Msg()
    monkeypatch.setattr(llm, "_call", fake_call)
    out = llm.complete_json("p", "m")
    assert out["body"].startswith('He said "hi"') and seen["tool_choice"]["name"] == "respond"
    Msg.stop_reason = "max_tokens"
    with pytest.raises(llm.LLMTruncated):
        llm.complete_json("p", "m")


def test_has_digest_and_sync_give_the_app_only_written_stories(engine_env, fake_llm, monkeypatch):
    from datetime import timedelta
    from engine import worker
    full_cycle(engine_env["fetcher"])
    base, tick = db.utcnow(), iter(range(10 ** 6))
    monkeypatch.setattr(db, "utcnow", lambda: base + timedelta(seconds=11 * next(tick)))   # a moving clock
    with db.get_engine().begin() as c:                 # start with nothing written
        c.execute(db.stories.update().values(digest=None, digest_status=None, ready_at=None))
    total = service.list_stories(since_hours=72)["total"]
    assert service.list_stories(since_hours=72, has_digest=True)["total"] == 0
    assert service.sync()["count"] == 0
    sid = whatsapp_id()
    run(digest.generate(engine_env["fetcher"], sid))
    ready = service.list_stories(since_hours=72, has_digest=True, include_digest=True)
    assert ready["total"] == 1 and ready["items"][0]["digest"]["body"] and total > 1
    first = service.sync(limit=1)
    assert first["count"] == 1 and first["items"][0]["id"] == sid and first["items"][0]["digest"]["why_it_matters"]
    again = service.sync(cursor=first["next_cursor"])
    assert again["count"] == 0 and again["next_cursor"] == first["next_cursor"]    # nothing new
    others = [s["id"] for s in service.list_stories(since_hours=72, limit=3)["items"] if s["id"] != sid][:2]
    for o in others:
        run(digest.generate(engine_env["fetcher"], o))
    page = service.sync(cursor=first["next_cursor"], limit=1)
    assert page["count"] == 1 and page["has_more"]
    rest = service.sync(cursor=page["next_cursor"])
    assert {page["items"][0]["id"], *[s["id"] for s in rest["items"]]} == set(others) and not rest["has_more"]
    from api.app import create_app
    with TestClient(create_app()) as c:
        r = c.get("/v1/sync", headers=R).json()
        assert r["count"] == 3 and "body" not in json.dumps([a for s in r["items"] for a in s.get("articles", [])])
        assert c.get("/v1/sync?cursor=nope", headers=R).status_code == 400
        assert c.get("/v1/stories?has_digest=true", headers=R).json()["total"] == 3
    assert worker.release_unfinished_digests() == 0


def test_backfill_reaches_older_stories_after_fresh_ones(engine_env, fake_llm, monkeypatch):
    from datetime import timedelta
    from engine import settings
    full_cycle(engine_env["fetcher"])
    now = db.utcnow()
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().values(digest=None, digest_status=None, digest_attempts=0))
        ids = [r.id for r in c.execute(select(db.stories.c.id)).all()]
    old = whatsapp_id()                                   # a normal, tagged story (ids[0] could be a roundup)
    fresh = [i for i in ids if i != old]
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == old).values(updated_at=now - timedelta(days=4)))
    def eligible():
        with db.get_engine().connect() as c:
            return [r.id for r in c.execute(digest.eligible_query(now)).all()]
    assert old not in eligible()
    monkeypatch.setattr(settings.settings, "digest_backfill_from", db.iso(now - timedelta(days=5)))
    got = eligible()
    assert got[-1] == old and set(got[:-1]) <= set(fresh)                    # catch-up comes after fresh news
    monkeypatch.setattr(settings.settings, "digest_backfill_from", "not a date")
    assert old not in eligible()


def test_journalist_writes_with_a_newsroom_brief_and_fixes_machine_voice(engine_env, monkeypatch):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(digest=None, digest_status=None))
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setenv("BRAND_NAME", "Sowhat")
    calls = []
    robotic = ("In a significant development, WhatsApp has launched scheduling. This underscores a pivotal shift "
               "amid a crowded messaging landscape. ")
    human = "WhatsApp users can now schedule messages up to 14 days ahead, the company said on Tuesday. "

    def fake(prompt, model, max_tokens=1500, system=None):
        calls.append((prompt, system))
        body = (robotic if len(calls) == 1 else human) * 30
        return {"card_title": "WhatsApp lets users schedule messages two weeks ahead", "dek": "A new feature.",
                "body": body, "key_points": ["Scheduling"], "why_it_matters": "If you message across time zones, "
                "you can plan ahead.", "what_you_can_do": ["Update WhatsApp"], "enough_material": True}
    monkeypatch.setattr(llm, "complete_json", fake)
    out = run(digest.generate(engine_env["fetcher"], sid))
    assert out["status"] == "done" and len(calls) == 2
    assert "senior news journalist" in calls[0][1] and "Sowhat" in calls[0][1]          # newsroom persona
    assert "EDITOR'S NOTE" in calls[1][0] and "pivotal" in calls[1][0]                    # told what to fix
    dg = service.get_digest(sid)["digest"]
    assert not digest._tells(dg["body"]) and dg["version"] == digest.VERSION
    assert digest._tells("Amid rising costs, this underscores the point.") == ["amid", "underscore"]
    assert digest._tells("He sat in the pyramid's shadow.") == []                         # whole words only


def test_journalist_copy_never_talks_about_its_sources_and_has_no_subheads(engine_env, monkeypatch):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(digest=None, digest_status=None))
    monkeypatch.setattr(llm, "available", lambda: True)
    calls = []
    para = "WhatsApp users can now schedule messages up to 14 days ahead, the company said on Tuesday. " * 12

    def fake(prompt, model, max_tokens=1500, system=None):
        calls.append(prompt)
        leak = " The material does not say when it reaches India." if len(calls) == 1 else ""
        return {"card_title": "WhatsApp lets users schedule messages", "dek": "A new feature.",
                "body": para + "\n\nRollout begins in India\n\n" + para + leak, "key_points": ["x"],
                "why_it_matters": "If you message across time zones, plan ahead.", "what_you_can_do": ["Update"],
                "enough_material": True}
    monkeypatch.setattr(llm, "complete_json", fake)
    run(digest.generate(engine_env["fetcher"], sid))
    assert len(calls) == 2 and '"the material"' in calls[1]
    body = service.get_digest(sid)["digest"]["body"]
    assert "Rollout begins in India" not in body and "material" not in body


def test_copied_runs_are_named_and_meta_sentences_dropped():
    src = [{"text": "The minister said the new rules on electric scooters would come into force across all cities from January next year"}]
    body = ("Officials confirmed it. The minister said the new rules on electric scooters would come into force across "
            "all cities from January next year, and fines will rise.")
    runs = digest._copied_runs(body, src)
    assert len(runs) == 1 and runs[0].startswith("the minister said") and digest._copied(body, src)
    assert digest._copied_runs("Scooter rules change in January, the minister said.", src) == []
    text = "Police named him. The material does not say why.\n\nThe case continues."
    assert digest._drop_meta_sentences(text) == "Police named him.\n\nThe case continues."


def test_one_offs_retry_copy_failures_and_clean_stored_meta(engine_env, fake_llm):
    from datetime import datetime
    from engine import worker
    full_cycle(engine_env["fetcher"])
    ids = [s["id"] for s in service.list_stories(since_hours=72, limit=3)["items"]]
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == ids[0]).values(
            digest_status="failed", digest_at=datetime(2026, 12, 8, 3), digest={"error": "draft kept copying source text"}))
        c.execute(db.stories.update().where(db.stories.c.id == ids[1]).values(
            digest_status="done", digest_version=3,
            digest={"body": "Police named him. The material does not say why.", "version": 3}))
    assert worker._retry_todays_copy_failures() == 1
    assert worker._clean_meta_in_stored_digests() == 1
    assert service.get_story(ids[0])["digest_status"] == "not_ready"
    assert service.get_digest(ids[1])["digest"]["body"] == "Police named him."


def test_last_copied_sentences_are_cut_not_the_whole_story():
    src = [{"text": "The minister said the new rules on electric scooters would come into force across all cities from January next year"}]
    own = "Scooter riders face new rules from January, the minister announced on Monday. " * 20
    body = own + "\n\nThe minister said the new rules on electric scooters would come into force across all cities from January next year. Fines will rise."
    out = digest._drop_copied_sentences(body, src)
    assert not digest._copied(out, src) and out.endswith("Fines will rise.") and out.startswith("Scooter riders")


def test_recent_old_style_digests_are_rewritten_after_new_stories(engine_env, fake_llm):
    from engine import worker
    full_cycle(engine_env["fetcher"])
    ids = [s["id"] for s in service.list_stories(since_hours=72, limit=3)["items"]]
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().values(digest_status="skipped"))
        c.execute(db.stories.update().where(db.stories.c.id == ids[0]).values(digest_status="done", digest_version=2,
                                                                              digest={"body": "old", "version": 2}))
        c.execute(db.stories.update().where(db.stories.c.id == ids[1]).values(digest_status=None, digest=None))
    assert worker._rewrite_recent_in_journalist_voice() == 1
    assert service.get_story(ids[0])["digest_status"] == "updating"          # old one still shown meanwhile
    with db.get_engine().connect() as c:
        order = [r.id for r in c.execute(digest.eligible_query(db.utcnow())).all()]
    assert order == [ids[1], ids[0]]                                          # unwritten story first
    run(digest.digest_pending(engine_env["fetcher"]))
    assert service.get_digest(ids[0])["digest"]["version"] == digest.VERSION


COMMONS_REPLY = {"query": {"pages": {
    "1": {"index": 1, "title": "File:Logo of something.svg.png", "imageinfo": [{"mime": "image/png", "width": 2000,
          "height": 1000, "thumburl": "https://upload.wikimedia.org/a.png", "descriptionurl": "https://c/a",
          "extmetadata": {"LicenseShortName": {"value": "CC BY 4.0"}, "Restrictions": {"value": "trademarked"}}}]},
    "2": {"index": 2, "title": "File:Reserve Bank of India, Mumbai.jpg", "imageinfo": [{"mime": "image/jpeg",
          "width": 4000, "height": 2600, "thumburl": "https://upload.wikimedia.org/rbi.jpg", "thumbwidth": 1200,
          "thumbheight": 780, "descriptionurl": "https://commons.wikimedia.org/wiki/File:RBI.jpg",
          "extmetadata": {"LicenseShortName": {"value": "CC BY-SA 4.0"}, "LicenseUrl": {"value": "https://cc/by-sa"},
                          "Artist": {"value": "<a href='x'>Jane Doe</a>"}, "Restrictions": {"value": ""}}}]},
    "3": {"index": 3, "title": "File:Reserve Bank of India NC.jpg", "imageinfo": [{"mime": "image/jpeg",
          "width": 4000, "height": 2600, "extmetadata": {"LicenseShortName": {"value": "CC BY-NC 2.0"}}}]},
}}}


def test_commons_photo_pick_respects_licence_restrictions_and_relevance():
    p = photos.pick(COMMONS_REPLY, "Reserve Bank of India")
    assert p["url"] == "https://upload.wikimedia.org/rbi.jpg" and p["author"] == "Jane Doe"
    assert p["credit"] == "Jane Doe / CC BY-SA 4.0, via Wikimedia Commons" and p["width"] == 1200
    assert photos.pick(COMMONS_REPLY, "Federal Reserve Washington") is None        # nothing about the subject
    assert not photos.licence_ok("CC BY-NC 2.0") and not photos.licence_ok("CC BY-ND 4.0")
    assert photos.licence_ok("CC0") and photos.licence_ok("Public domain") and photos.licence_ok("CC BY-SA 3.0")


def test_journalist_panels_are_cleaned_and_sensitive_stories_get_no_photo(engine_env, monkeypatch):
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    pn = digest._panels({"key_facts": [{"label": "Rate", "value": "5%"}, {"label": "", "value": "x"}],
                         "impact": [{"who": "Savers", "effect": "Lower returns", "direction": "bad"}],
                         "actions": ["Ask your bank about fixed-deposit rates"], "photo_query": "null"})
    assert len(pn["key_facts"]) == 1 and pn["impact"][0]["direction"] == "uncertain"
    assert pn["actions"][0]["type"] == "follow" and pn["photo_query"] is None
    called = []

    async def fake_find(fetcher, q):
        called.append(q)
        return {"url": "u"}
    monkeypatch.setattr(photos, "find", fake_find)
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(
            tags={"category": ["Crime & Justice"], "tone": "Negative"}))
    assert run(digest.photo_for(engine_env["fetcher"], sid, "Delhi police headquarters")) is None and not called
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(tags={"category": ["Technology"]}))
    assert run(digest.photo_for(engine_env["fetcher"], sid, "WhatsApp")) == {"url": "u"}
    assert service.get_story(sid)["hero_image"]["kind"] == "illustration"           # no photo stored yet


def test_only_the_documented_wikimedia_api_skips_robots(engine_env):
    from engine.fetch import Fetcher

    async def check():
        f = Fetcher(transport=engine_env["fetcher"].client._transport)
        for root in ("https://commons.wikimedia.org", "http://commons.wikimedia.org"):
            f._robots[root] = (10 ** 12, _disallow_all(), [])
        try:
            api = await f.allowed("https://commons.wikimedia.org/w/api.php?action=query")
            page = await f.allowed("https://commons.wikimedia.org/w/index.php?title=x")
            other = await f.allowed("http://commons.wikimedia.org/w/api.php")
            return api, page, other
        finally:
            await f.close()
    assert run(check()) == (True, False, False)


def _disallow_all():
    import urllib.robotparser
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(["User-agent: *", "Disallow: /"])
    return rp


def test_photo_step_searches_each_story_once(engine_env, fake_llm, monkeypatch):
    from engine import worker
    full_cycle(engine_env["fetcher"])
    sid = whatsapp_id()
    with db.get_engine().begin() as c:
        dg = digest.digest_json(c.execute(select(db.stories.c.digest).where(db.stories.c.id == sid)).scalar())
        c.execute(db.stories.update().values(photo={"url": None, "searched": True}))
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(
            digest={**dg, "photo_query": "WhatsApp logo"}, digest_version=4, photo=None, tags={"category": ["Technology"]}))
    seen = []

    async def fake_find(fetcher, q):
        seen.append(q)
        return {"url": "https://upload.wikimedia.org/w.jpg", "width": 1200, "height": 700, "credit": "c",
                "author": "a", "license": "CC0", "license_url": None, "source_url": "s", "provider": "Wikimedia Commons"}
    monkeypatch.setattr(photos, "find", fake_find)
    assert run(digest.photos_pending(engine_env["fetcher"])) == 1
    assert run(digest.photos_pending(engine_env["fetcher"])) == 0 and seen == ["WhatsApp logo"]
    assert service.get_story(sid)["hero_image"] == {"kind": "photo", "url": "https://upload.wikimedia.org/w.jpg",
                                                    "width": 1200, "height": 700, "credit": "c", "credit_url": "s"}
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(photo=None))
    assert worker._photo_json_null_to_sql_null() == 0
    with db.get_engine().begin() as c:
        c.execute(db.stories.update().where(db.stories.c.id == sid).values(
            photo={"url": None, "searched": True}, ready_at=__import__("datetime").datetime(2026, 12, 8, 5)))
    assert worker._retry_photo_searches_blocked_today() >= 1
    assert service.get_story(sid)["photo"] is None
    assert digest._clip("Families with carried-over adoption credits", 40) == "Families with carried-over adoption"
