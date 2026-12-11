# AGENTS.md

## Repo shape

- Python uv workspace (`packages/*`) plus a separate Bun/React app (`apps/web`).
- Dependency direction: `agentbox-harness` (pure agent runtime, pydantic-ai, tools, LSP) <- `agentbox-models` (SQLModel tables/repos, Alembic) <- `agentbox-providers` (LLM resolution) <- `agentbox-api` (FastAPI, routers, auth, AG-UI/ACP/A2A).
- Frontend: React 19 + Vite + Mantine + Bulma + RemixIcons, typed `openapi-fetch` client, TanStack Query, Zustand, `mitt` event bus in `src/lib/bus.ts`.
- Backend uses `loguru.logger` throughout; logging setup is in `agentbox_api/logging.py`.
- There is no module-level FastAPI `app`; build it with `create_app(Settings(...))` or run `python -m agentbox_api.dev_server`.

## Domain vocabulary (mandatory)

Keep this distinction explicit in specs, plans, code identifiers, tool names, tests,
and docs. Ambiguous wording here causes real implementation mistakes.

- **Agent** — a configuration record (`Agent` row / `AgentSpec`): model, instructions, tools, modes. An agent is not a live unit and is not "spawned" or "impersonated".
- **Session** (or **agent session**) — a live instance of an agent configuration: project, history, run, status. Sessions are what run, persist, and are monitored.
- **Subagent** — the agent configuration selected by a parent session for a child session. It is a role, not a running thing.
- **Subagent session** — a child session spawned by a parent session (`SessionRow.parent_session_id`) using a subagent configuration.
- Prefer "start a subagent session using an agent configuration" over "spawn an agent" or "run a subagent".
- Canonical tool names: `list_agents`, `start_subagent_session`, `list_subagent_sessions`, `get_subagent_session`, `cancel_subagent_session`, `wait_subagent_session`, `wait_subagent_sessions`.
- Do not introduce `sub_session`, `start_sub_session`, or `delegate_*` vocabulary in new code or docs. Database columns use `subagent_session_*`; the old `sub_session_*` and `agent.sub_agent_ids` columns are removed by migration.
- **Replace, don't layer.** When rewriting or renaming this area, delete the old modules, symbols, tool names, and tests and update every call site. Do not add aliases, re-exports, shims, or dual code paths; leave exactly one delegation mechanism.
- When reviewing or editing this area, correct ambiguous wording instead of propagating it. See `docs/superpowers/specs/2026-11-22-subagent-session-orchestration-design.md`.

## Setup and local dev

- Requires `uv` and `bun`. Run Python commands from the repo root; run frontend commands from `apps/web`.
- `just dev` generates `.env` with a `JWT_SECRET` of at least 32 chars if missing, installs missing dependencies, and seeds `admin` / `admin`. To run the backend directly, set `JWT_SECRET` in `.env` or the environment first.
- Backend: `uv run python -m agentbox_api.dev_server` (port 8000).
- Frontend: `cd apps/web && bun install && bun run dev` (Vite on 5173; `/api` is proxied to 8000 and the prefix is stripped).
- Database defaults to SQLite at `./agentbox.db`. Copy `agentbox.example.toml` to `agentbox.toml` to select PostgreSQL 16, MySQL 8, or MariaDB 11. `DATABASE_URL`, `DATABASE_*`, and `MEDIA_DIR` override the TOML file.
- `dev_server` uses `SQLModel.create_all` plus seeding, so schema changes need an Alembic migration; existing DBs are not auto-altered. Apply with `uv run alembic -c packages/agentbox-models/alembic.ini upgrade head`. `alembic` uses the same TOML/env resolver as the app.
- `just reset-db` deletes local DB/media artifacts and rebuilds schema v1.
- Avatars, attachments, and A2A cards live under the configured media directory; back it up with the database.
- Vendor conformance tests use testcontainers (`postgres:16`, `mysql:8.0`, `mariadb:11`) against a reachable Docker daemon (`DOCKER_HOST` is honored). Pull the images once; without a daemon these tests fail, they do not skip. Set `AGENTBOX_SKIP_INTEGRATION=1` to run the suite without them.
- `just security-report` writes `reports/security/latest.{html,pdf,json}` (gitignored). It runs PySentry, Bandit, Bun audit, and JS-X-Ray and degrades gracefully when a scanner is unavailable.

## Tests and checks

Backend tests, one package per invocation:

```powershell
uv run pytest packages/agentbox-api -q
uv run pytest packages/agentbox-models -q
uv run pytest packages/agentbox-harness -q
uv run pytest packages/agentbox-providers -q
```

- Single/focused test: `uv run pytest packages/agentbox-api/tests/test_plan_tools.py -q`.
- Do **not** pass multiple package test directories to one pytest run: duplicate `test_scaffold.py` basenames cause an import-mismatch collection error.
- External integration tests (real LSP servers, a real Ollama model, live `ddgs`
  search, containerized vendor databases) **fail, they do not skip**, when their
  prerequisite is missing, and each failure names the command or install step that
  fixes it. A skip means someone chose `AGENTBOX_SKIP_INTEGRATION=1`; it is the
  only opt-out, so a missing prerequisite can never hide behind a green run.
  The live `ddgs` check runs by default and retries its third-party backends
  before failing.
- Timeout management is important in tests: every package sets `timeout = 60` (`pytest-timeout`). Do not remove it. When a test hangs, run the focused test with a smaller `--timeout` (e.g. `--timeout=20`) so pytest dumps the stuck stack instead of blocking the suite; fix the root cause rather than raising the limit.

Checks — prefer the `just` recipes, they are the canonical commands:

```powershell
just fmt      # ruff check --fix + ruff format (packages, scripts), then fix line endings
just lint     # ruff check, ruff format --check, line-ending check, ty check, frontend tsc
just check    # lint + every backend test + frontend tests + security-report tests
```

- Ruff formatting is mandatory and is applied by `just fmt`. Run it before
  committing; never reflow code by hand around it. `just lint` fails when
  `packages` or `scripts` is not ruff-formatted.
- Equivalent commands without `just`:
  `uv run ruff check --fix packages scripts`, `uv run ruff format packages scripts`,
  `uv run ty check packages`, `uv run python scripts/fix_line_endings.py [--check]`.
- Line endings are pinned by `.gitattributes` and enforced by `just lint`:
  `just fix-eol` rewrites the working tree, `just check-eol` only reports. See
  `scripts/fix_line_endings.py`.

Frontend:

```powershell
cd apps/web
bun run test      # Vitest; e2e/ is excluded
bun run build     # tsc --noEmit && vite build
bun run e2e       # wipes e2e.db/e2e-skills and starts stub servers + backend + Vite
```

- `bun run e2e` needs ports 5173, 8000, 9000, and 9999 free.
- Use Bun, not npm/pnpm (`bun.lock`). No CI or pre-commit config; run the checks manually (`just fmt`, then `just check`).
- Security report tooling: `just test-security-report` runs the `scripts/security-report` Bun tests and TypeScript type-check.

## Generated API artifacts

- `apps/web/openapi.json` and `apps/web/src/api/schema.d.ts` are generated; do not hand-edit the schema. After backend route/schema changes:

```powershell
uv run python apps/web/scripts/gen-openapi.py
cd apps/web
bun run codegen
```

## Branches and pull requests

- **Never commit on `main`.** `main` is protected on the remote: it only accepts
  pull requests, and direct pushes are rejected.
- Create a branch off `main` for every change, named with a conventional prefix
  and a short slug, e.g. `fix/harness-duplicate-user-turn`,
  `feat/web-session-panel`, `docs/roadmap-ki-2`, `chore/web-provider-logos`.
- Push the branch and open a pull request against `main`. Keep the branch prefix
  and the commit subjects aligned (`fix/harness-...` -> `fix(harness): ...`); see
  "Commit messages follow conventional commits" below.
- Keep local `main` a copy of `origin/main` and do the work on the topic branch,
  so nothing ever has to be moved off `main` after the fact (`git branch -f main
  origin/main` while the topic branch is checked out).
- Split unrelated work into separate branches and pull requests rather than
  stacking unrelated commits on one branch; a single PR may still hold several
  commits when they belong to the same change (e.g. a fix plus its formatting pass).

## Repo conventions

- Python: Ruff line length 100, target py311; first-party packages are the `agentbox_*` modules.
- Line endings: `.gitattributes` pins the project's text file types to LF (`*`
  falls back to `text=auto`, so nothing else is converted blindly) and CRLF only
  for `*.ps1`/`*.bat`/`*.cmd`; binary assets are marked `binary`. Never commit a
  file of a listed type with CRLF or mixed endings, whatever `core.autocrlf` says:
  `just fmt` normalizes the working tree and `just lint` fails on drift. When you
  add a new text file type, add it to `.gitattributes` and run `just fix-eol`;
  after changing `.gitattributes`, renormalize the repository once with
  `git add --renormalize .`.
- Feature work follows the paired design spec + plan files under `docs/superpowers/specs/` and `docs/superpowers/plans/`. `docs/ROADMAP.md` tracks spec coverage; update it when a feature lands.
- Commit messages follow conventional commits, e.g. `feat(web): ...`, `fix(harness): ...`, `docs(roadmap): ...`.

## Python documentation

- Production Python under `packages/*/src` uses Google-style docstrings for
  modules, public classes, and public functions/methods.
- See `docs/contributing/python-documentation.md`.
- Enforce with `just lint` (`uv run ruff check packages`).
