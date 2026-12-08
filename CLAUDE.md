# Working on the News Engine

Backend-only service: a continuous worker plus a REST/MCP API over Postgres. No UI. The consuming app and its
Claude integrate via INTEGRATION.md, which is a contract: keep it accurate when routes, tools or the story shape change.

## Rules
- `engine/service.py` is the single source of behaviour. REST routes (`api/app.py`) and MCP tools
  (`api/mcp_server.py`) are thin wrappers. Add features there first, then expose them in both.
- Story IDs are stable and stored by the app. Never re-key or re-cluster existing stories.
- Never return article `body` or long publisher text from any route or tool. `summary` and `digest` are
  engine-written; `excerpt` is capped at 240 chars. Digests must stay grounded (material only), attributed,
  multi-source where possible, and pass the 15-word copy guard in `engine/digest.py`.
- Thumbnails are drawn by `engine/thumbnail.py` from story data only; never composite publisher photos into them.
- Respect robots.txt and per-domain pacing; don't add code paths that bypass `engine/fetch.py`. The only
  exceptions to robots.txt are the documented APIs in `fetch.API_POLICY_HOSTS`, each approved by the owner
  with the operator's bot-policy link (today: Wikimedia's Action API, for photos).
- Taxonomy values come only from `config/taxonomy.yaml`; `tagger.validate()` drops anything else.
- Timestamps are naive UTC (`db.utcnow()`); API output uses `db.iso()` (Z-suffixed).
- Run `pytest -q` before committing; tests run offline against `tests/fixtures_transport.py`.
- Before a deploy, also run the suite in a fresh venv built only from `requirements.txt`
  (`python -m venv /tmp/v && /tmp/v/bin/pip install -r requirements.txt && /tmp/v/bin/python -m pytest -q`).
  A library installed globally on your machine but missing from requirements.txt crashes the deploy.
  Add fixture routes there rather than hitting the network in tests.
