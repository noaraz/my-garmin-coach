# Infrastructure — PLAN

## Description

Project scaffolding, Docker Compose for local dev, production Docker build,
and Render deployment. This is the foundation everything else runs on.

Track progress in **STATUS.md**.

---

## Tasks

### Scaffolding
- [ ] Create directory structure: `backend/src/`, `backend/tests/`, root files
- [ ] Write `backend/pyproject.toml` with all dependencies
- [ ] Write `backend/Dockerfile` (dev, with hot reload)
- [ ] Write `docker-compose.yml` (backend service, named volume, hot reload)
- [ ] Write minimal `backend/src/api/app.py` with `/api/health` endpoint
- [ ] Write `.env.example` documenting all env vars
- [ ] Write `.gitignore`
- [ ] Verify: `docker compose up --build` starts backend on :8000
- [ ] Verify: `curl localhost:8000/api/health` returns `{"status":"ok"}`
- [ ] Verify: `docker compose exec backend pytest --co` runs without errors

### Production Docker (after features 2–7 are done)
- [ ] Write `Dockerfile.prod` (multi-stage: build React → serve via FastAPI)
- [ ] Write `docker-compose.prod.yml`
- [ ] Verify: `docker compose -f docker-compose.prod.yml up --build` serves full app
- [ ] Add FastAPI StaticFiles mount for React build

### Database Migrations ✅ Done (2026-03-11)
- [x] Add Alembic to `backend/pyproject.toml` **main** dependencies (not dev-only — needed in prod container)
- [x] Run `alembic init alembic` inside the backend container
- [x] Configure `alembic/env.py`: import all models, set `target_metadata = SQLModel.metadata`, derive sync URL from `DATABASE_URL` env var (strips `+aiosqlite`), set `compare_type=False`
- [x] Generate initial migration from empty DB: `alembic revision --autogenerate -m "initial schema"` — creates all 7 tables from scratch
- [x] Add `import sqlmodel` to the generated migration file (alembic autogenerate omits this import)
- [x] Dockerfile.prod CMD runs `alembic upgrade head` before uvicorn starts — alembic is sole schema authority on first deploy
- [x] Stamp local Docker volume DB: `alembic stamp head` (local DB already had tables from `create_all()`)

> **First Render deploy**: DB is empty. `alembic upgrade head` in the container CMD creates all tables
> via the initial migration. No manual stamping needed — alembic already recorded the revision in `alembic_version`.

> **Going forward**: for any schema change, run `alembic revision --autogenerate -m "desc"` locally,
> review the generated file, add `import sqlmodel` if the file uses `sqlmodel.sql.sqltypes.AutoString`,
> apply locally (`alembic upgrade head`), commit migration file, then the next deploy applies it automatically.

### Security Review (before Render deploy)
- [ ] Run `/code-review` on the full codebase (auth routes, token handling, Garmin OAuth, CORS)
- [ ] Verify: no secrets in code or git history
- [ ] Verify: JWT expiry + refresh flow is correct
- [ ] Verify: Garmin tokens are encrypted at rest (Fernet), never logged
- [ ] Verify: all routes require auth except `/api/health`, `/api/v1/auth/login`, `/api/v1/auth/register`
- [ ] Verify: invite-only registration is enforced
- [ ] Verify: CORS origins locked to production domain in `render.yaml`

### Render Deployment (first deploy)
- [ ] Go to render.com → New Web Service → connect GitHub repo
- [ ] Render auto-detects `render.yaml` — no manual env var setup needed (JWT_SECRET + GARMINCOACH_SECRET_KEY auto-generated, disk provisioned, autoDeploy: false)
- [ ] Push `v0.1.0` tag → CI gate → approve in GitHub → Render deploy hook fires automatically
- [ ] Container starts: `alembic upgrade head` creates all tables, then uvicorn starts
- [ ] Create admin user via Render Shell (first-time only):
  ```bash
  # In Render Shell at /app:
  python3 - <<'EOF'
  import asyncio, os
  from sqlmodel.ext.asyncio.session import AsyncSession
  from sqlalchemy.ext.asyncio import create_async_engine
  from src.auth.models import User
  from src.auth.utils import get_password_hash

  async def main():
      engine = create_async_engine(os.environ["DATABASE_URL"])
      async with AsyncSession(engine) as session:
          user = User(email="your@email.com", hashed_password=get_password_hash("yourpassword"))
          session.add(user)
          await session.commit()
          print(f"Created: {user.email}")

  asyncio.run(main())
  EOF
  ```
- [ ] Verify: `https://garmincoach.onrender.com` loads login page
- [ ] Verify: login works
- [ ] Verify: Garmin connect flow works end-to-end

### Neon PostgreSQL Migration (2026-03-18)

**Problem**: Render free tier has ephemeral storage. SQLite DB wiped on every restart/redeploy.
**Solution**: Neon free PostgreSQL (0.5 GB, no credit card, no pause on inactivity).
Local dev keeps SQLite. `DATABASE_URL` env var handles the split.

- [x] Unit tests: `tests/unit/test_alembic_url.py` — parametrize URL stripping for `+aiosqlite` and `+asyncpg`
- [x] Integration tests: `tests/integration/conftest.py` — accept `TEST_DATABASE_URL` env var (SQLite default unchanged)
- [x] `backend/pyproject.toml`: add `asyncpg>=0.29.0` to main deps
- [x] `backend/alembic/env.py`: fix URL stripping (`+aiosqlite` and `+asyncpg`), make `render_as_batch` conditional on SQLite
- [x] `render.yaml`: remove `disk:` block (was silently ignored on free tier anyway)
- [ ] **Manual**: create Neon project at neon.com → copy connection string → set `DATABASE_URL` in Render dashboard
- [ ] **Verify**: register user → redeploy → login → user persists

> **Connection string format**: `postgresql+asyncpg://user:pass@host.neon.tech/db?ssl=require`
> Do NOT commit the Neon URL to `render.yaml` — set it in the Render dashboard directly.

### Preview DB Isolation via Neon Branching (2026-04-19)

**Problem**: Render Preview deployments share the production Neon DB. `alembic upgrade head`
on preview startup runs against prod — a buggy schema migration in a PR corrupts live data.

**Solution**: Per-PR Neon branches using official `neondatabase/create-branch-action` and
`delete-branch-action`. Each PR gets a fresh copy-on-write snapshot of prod. Branch is
created on PR open and deleted on PR close.

- [x] **Manual**: neon.tech → Account Settings → API Keys → create `NEON_API_KEY`
- [x] **Manual**: render.com → Account Settings → API Keys → create `RENDER_API_KEY`
- [x] **Manual**: GitHub Secrets → add `NEON_API_KEY`, `NEON_PROJECT_ID`, `RENDER_API_KEY`
- [x] Create `.github/workflows/preview-db-isolation.yml` — per-PR branch lifecycle
- [x] Add preview `DATABASE_URL` comment to `render.yaml`
- [x] Document setup in `features/infrastructure/CLAUDE.md` → "Preview DB Isolation" section
- [x] **Verify**: open PR with a new Alembic migration → check Neon `preview/pr-{N}` branch has migration stamped, `main` branch unchanged, branch deleted on PR close

### Release Management
See **`RELEASING.md`** at the repo root — versioning scheme, full workflow, GitHub Release commands.

- [ ] After Render deploy is verified: follow `RELEASING.md` to tag `v1.0.0` and create GitHub Release

### Hybrid Mini PC Primary + Cloudflare Worker Failover ✅ (2026-10-21)
See **`docs/superpowers/specs/2026-10-21-minipc-cloudflare-failover-design.md`** and **`deploy/minipc/README.md`**.

- [x] Bake `frontend/package.json` version into `/app/static/VERSION` in `Dockerfile.prod` and expose normalized `version` in `/api/v1/health` + `X-App-Version` middleware header
- [x] Create Cloudflare Worker (`deploy/cloudflare-worker/worker.mjs`) routing to Mini PC Quick Tunnel (`*.trycloudflare.com`) when online and matching `EXPECTED_VERSION`, falling back to Render (`garmincoach.onrender.com`) with 5-minute hot-standby Render background warming
- [x] Create Mini PC compose stack (`deploy/minipc/docker-compose.minipc.yml` — `uvicorn` only, Render remains sole owner of `alembic upgrade head`), `registrar.py` sidecar, and `setup-windows.ps1`
- [x] Update `.github/workflows/release.yml` to push `ghcr.io/noaraz/my-garmin-coach`, trigger Render deploy, and notify Cloudflare Worker `POST /__minipc/release`

---

## Reference: pyproject.toml

```toml
[project]
name = "garmin-coach"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
    "fastapi>=0.104",
    "uvicorn[standard]>=0.24",
    "sqlmodel>=0.0.14",
    "sqlalchemy[asyncio]>=2.0",
    "aiosqlite>=0.19",
    "garminconnect>=0.2.19",
    "pydantic>=2.5",
    "pydantic-settings>=2.0",
    "httpx>=0.25",
    "python-jose[cryptography]>=3.3",
    "passlib[bcrypt]>=1.7",
    "cryptography>=41.0",
    "alembic>=1.13",   # must be in main deps — used by Dockerfile.prod CMD
]

[project.optional-dependencies]
dev = [
    "pytest>=7.4",
    "pytest-asyncio>=0.23",
    "pytest-cov>=4.1",
    "httpx>=0.25",
    "ruff>=0.1",
]
```

## Reference: docker-compose.yml (Local Dev)

```yaml
services:
  backend:
    build: ./backend
    ports: ["8000:8000"]
    environment:
      - DATABASE_URL=sqlite:///data/garmincoach.db
      - GARMINCOACH_SECRET_KEY=local-dev-secret-change-in-prod
      - JWT_SECRET=local-dev-jwt-secret-change-in-prod
      - ENVIRONMENT=development
    volumes:
      - ./backend/src:/app/src
      - ./backend/tests:/app/tests
      - backend_data:/data
    command: uvicorn src.api.app:app --host 0.0.0.0 --port 8000 --reload

volumes:
  backend_data:
```

## Reference: docker-compose.prod.yml

```yaml
services:
  app:
    build:
      context: .
      dockerfile: Dockerfile.prod
    ports: ["8000:8000"]
    environment:
      - DATABASE_URL=sqlite:///data/garmincoach.db
      - GARMINCOACH_SECRET_KEY=${GARMINCOACH_SECRET_KEY}
      - JWT_SECRET=${JWT_SECRET}
      - ENVIRONMENT=production
      - ALLOWED_ORIGINS=${ALLOWED_ORIGINS}
    volumes: ["app_data:/data"]

volumes:
  app_data:
```

## Reference: Dockerfile.prod

```dockerfile
FROM node:20-alpine AS frontend-build
WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.11-slim
WORKDIR /app
COPY backend/pyproject.toml ./
RUN pip install --no-cache-dir -e "."
COPY backend/src ./src
COPY --from=frontend-build /frontend/dist ./static
RUN mkdir -p /data
EXPOSE 8000
CMD ["uvicorn", "src.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
```

## Reference: Render Setup

1. Connect GitHub repo → New Web Service → Docker
2. Env vars: `GARMINCOACH_SECRET_KEY`, `JWT_SECRET`, `ALLOWED_ORIGINS`, `ENVIRONMENT=production`
3. Persistent disk: mount `/data`, 1 GB
4. Upgrade path: $7/mo for always-on, or Oracle Cloud free tier + Coolify
