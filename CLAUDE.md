# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Odysseus is a self-hosted AI workspace (chat, agents, deep research, documents, email, notes, calendar, model serving) built as a FastAPI backend plus a **no-build** ES6-module frontend. License is AGPL-3.0-or-later.

Branch model: **`dev` is the default branch and where all PRs land**; `main` is the curated/stable branch fast-forwarded at releases. Open PRs against `dev`. Commits follow [Conventional Commits](https://www.conventionalcommits.org): `type(scope): summary` (e.g. `fix(search): ...`, `feat(notes): ...`).

## Commands

```bash
# Run natively (Python 3.11+)
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
python -m uvicorn app:app --host 127.0.0.1 --port 7000

# Run via Docker (recommended for full-stack testing)
cp .env.example .env
docker compose up -d --build          # UI at http://localhost:7000

# Tests — always use the project venv interpreter, not system python
# (system python3 may lack pinned deps like nh3 → bogus collection errors)
./venv/bin/python -m pytest                          # full suite
./venv/bin/python -m pytest tests/test_agent_loop.py # one file
./venv/bin/python -m pytest -m area_security         # taxonomy marker
./venv/bin/python -m pytest -m "area_services and sub_cookbook"

# Focused runner (validates area/sub-area names; pytest args after --)
./venv/bin/python tests/run_focus.py --area services --sub-area cookbook
./venv/bin/python tests/run_focus.py --fast          # fast lane = "not slow"
./venv/bin/python tests/run_focus.py --last-failed
./venv/bin/python tests/run_focus.py --area services -- --maxfail=1 -q

# Order-sensitivity report (report-only, seeded shuffle)
./venv/bin/python tests/run_order_report.py -- tests/cli/ -q

# Syntax checks (mirror blocking CI)
python -m compileall -q app.py core routes src services scripts tests
node --check static/js/<file-you-changed>.js
```

CI (`.github/workflows/ci.yml`): `compileall` and `node --check` are blocking; the pytest job is informational (`continue-on-error`) due to known flaky tests. Tests taxonomy markers (`area_*`, `sub_*`) are applied at collection time from filenames by `tests/conftest.py` + `tests/_taxonomy.py`. Mark a test `slow` only with duration evidence from `run_focus.py --durations`.

## Architecture

`app.py` is a slim orchestrator: logging, middleware, lifespan, and router registration. Request flow is **`routes/` → `src/` → `core/`**; imports in the other direction (`src/` importing `routes/`) are a known code smell confined to runtime (in-function) imports — do not add new ones.

- **`core/`** — infrastructure: `database.py` (all SQLAlchemy models + helpers; ~100 importers, the most depended-upon module — treat changes as high-risk), `auth.py`, `middleware.py`, `session_manager.py`, `atomic_io.py`. `core/constants.py` only re-exports `src/constants.py` for backward compatibility.
- **`routes/`** — flat FastAPI routers, one file per feature (`email_routes.py`, `chat_routes.py`, `cookbook_routes.py`, ...) with `*_helpers.py` siblings for shared logic.
- **`src/`** — domain logic (flat, ~95 files). Key subsystems:
  - **Agent loop**: `agent_loop.py` (multi-round orchestration) with `tool_parsing.py`, `tool_execution.py`, `tool_policy.py`, `tool_security.py` (owner-scoped blocking), `context_budget.py` / `context_compactor.py`.
  - **Tool system**: `tool_schemas.py` (JSON Schema defs) → `tool_index.py` (RAG-based tool retrieval from ChromaDB) → `tool_implementations.py`, which is now a **facade**: high-level `do_*` implementations live in `src/tools/` (system, cookbook, notes, calendar, research, contacts, vault, image, search) and admin tools in `src/agent_tools/admin_tools.py`. Low-level tools (filesystem, subprocess, web, document) live in `src/agent_tools/`. Keep the facade's re-exports working — tests patch `src.tool_implementations.*`.
  - **LLM**: `llm_core.py` (provider calls/streaming/parsing), `endpoint_resolver.py`, `model_discovery.py`, `model_capabilities.py`.
  - **Background**: `task_scheduler.py`, `bg_jobs.py`, `bg_monitor.py`, `event_bus.py`.
  - **Knowledge**: `memory.py` / `memory_vector.py`, `rag_manager.py`, `chroma_client.py`, `embeddings.py`, `deep_research.py`.
- **`services/`** — newer package-style subsystems (`search/`, `memory/`, `hwfit/`, `research/`, `tts/`, `stt/`, `shell/`, `youtube/`).
- **`mcp_servers/`** — MCP servers run as separate processes (email, memory, RAG, image gen).
- **`scripts/`** — `odysseus` dispatcher + `odysseus-*` subcommand CLIs (git-style discovery), plus one-shot maintenance scripts.
- **`static/`** — frontend. `app.js` is the entry orchestrator importing ES6 modules from `static/js/` (no bundler; `static/lib/` is vendored). `chat.js` posts to `/api/chat_stream` and dispatches SSE JSON events by `type` (`delta`, `tool_start`, `tool_output`, `agent_step`, `doc_stream_open`, `research_progress`, ...) to renderers (`streamingRenderer.js`, `chatRenderer.js`). See `static/js/MODULE_SUMMARY.md` for the module map and full event list.

Persistence: SQLite (`data/app.db`) via SQLAlchemy, JSON state files, and ChromaDB — all under `DATA_DIR`. Specs and refactor plans live in `specs/architecture-runtime-inventory.md` (module sizes, import graph, agreed split sequence).

## Key Conventions

**Paths and constants** (enforced in review): every persisted file/dir has a named constant in `src/constants.py` (`AUTH_FILE`, `SETTINGS_FILE`, `CHROMA_DIR`, ...). Never build writable paths from `Path(__file__)`, hardcode `/app/...`, or use relative `"data/..."` strings — the source tree is read-only in Docker. `DATA_DIR` is the only place `ODYSSEUS_DATA_DIR` is read; use it directly only for dynamic per-owner paths. Missing constant? Add it to `src/constants.py`. For internal/loopback URLs use `internal_api_base()` from `src.constants`, never `http://localhost:7000`.

**Visual style** (PRs ignoring it get closed): reuse existing CSS variables (`--red`, `--fg`, `--bg`, `--card`, `--border`, ...) — no new color values, font sizes, or spacing units. **No Unicode emoji in UI or code**; use inline SVG matching the monochrome icon style in `static/index.html`. Primary UI text is monospaced (`Fira Code`); dark theme is the default and light-mode goes through the theme system. Extend existing widgets instead of adding parallel components. Any visual change needs a screenshot from the running app.

**Testing** (see `tests/TESTING_STANDARD.md` and `tests/README.md`):
- Behavior-first: call the function/route and assert the outcome; avoid `read_text()`/AST source-text assertions except where runtime exercise is impractical (say why in the docstring).
- Isolation: never mutate `sys.modules`/parent-package attributes at module scope — use `tests.helpers.import_state` helpers or `monkeypatch`; env vars via `monkeypatch.setenv`; no cwd assumptions. Root `conftest.py` defaults `DATABASE_URL` to in-memory SQLite; opt into a file-backed DB via `tests.helpers.sqlite_db.make_temp_sqlite`.
- Never add `skip`/`xfail` or weaken assertions to make CI green. Order-sensitivity is a bug to fix, not encode.
- Keep the root `conftest.py` minimal; extract helpers only for proven duplication, as plain functions in `tests/helpers/`.

**PR discipline**: one kind of change per PR — never mix file moves with logic changes, or refactors with behavior changes. Refactor slices follow the guardrails in `specs/architecture-runtime-inventory.md` §7 (compatibility shims, no behavior change, `core/database.py` last). Keep PRs small; broad rewrites and formatting-only changes are unwelcome.
