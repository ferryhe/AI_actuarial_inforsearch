# Service Start Guide

This guide covers the current FastAPI + React service shape.

PostgreSQL 16 is required for every application process. Set `DATABASE_URL`
before starting the API or database-backed CLI. The `paths.data` setting in the
active YAML independently controls downloads, logs, upload batches, and RAG
artifacts; use an absolute path such as `D:/AI_actuarial_inforsearch/data` to
store local files on another drive.

## Local Development

Use Node.js `^20.19.0` or `>=22.12.0`; the Vite 7 frontend toolchain no longer supports Node 18.

### 1. Install Python Dependencies

Install uv. The repository selects Python 3.14 by default and supports Python 3.13.
The lockfile includes runtime and development dependencies.

```powershell
uv sync --locked
```

### 2. Install Frontend Dependencies

```powershell
npm install
```

### 3. Start FastAPI

Use port `8000` for local Vite proxy compatibility:

```powershell
$env:DATABASE_URL = 'postgresql://<user>:<password>@127.0.0.1:5432/ai_actuarial'
uv run --locked python -m ai_actuarial api --host 127.0.0.1 --port 8000
```

Health check:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health
```

### 4. Start React

```powershell
npm run dev
```

Open `http://127.0.0.1:5173/`. Vite proxies `/api/*` to FastAPI.

If `http://127.0.0.1:5173/` returns `404`, a different Node process is probably listening on that port. Restart the UI from this repository and use the URL printed by Vite:

```powershell
npm run dev
```

If Vite selects a different port, keep the browser on that printed URL. The API should still be `http://127.0.0.1:8000` unless you also changed `vite.config.ts`.

## Agentic RAG Local Checks

After the API has a populated database with knowledge-base chunk data, build a KB-scoped ready_data manifest:

```powershell
uv run --locked python -m ai_actuarial.agentic_rag.ready_data_builder --kb-id <kb-id> --profile general --validate
uv run --locked python -m ai_actuarial.agentic_rag.ready_data_builder --kb-id <kb-id> --profile regulation --validate
uv run --locked python -m ai_actuarial.agentic_rag.ready_data_builder --kb-id <kb-id> --profile formula --validate
```

Run the deterministic Agentic eval smoke, which does not require provider keys:

```powershell
uv run --locked python -m ai_actuarial.agentic_rag.eval --mode agentic --cases eval/agentic_cases.jsonl --output-dir eval/fixtures/agentic_ready_data --profile formula --json
```

In the UI:

1. Open Knowledge and choose a KB `manifest_profile`.
2. Build the Agentic manifest.
3. Open Chat, switch from Standard to Agentic RAG, and select exactly one KB whose Agentic manifest is ready.

## Docker Compose

Start the development frontend and its API dependency:

```bash
docker compose -f docker-compose.yml up --build frontend
```

Open [the development UI](http://localhost:5173/) or
[check API health](http://localhost:5173/api/health). Vite listens on loopback
port 5173 and proxies `/api` to the API on port 5000 inside Docker.
The development command starts only the frontend and API.

Production-style override:

```bash
bash scripts/ensure_postgres_network.sh &&
  docker compose -f docker-compose.yml -f docker-compose.override.yml up -d --build
```

Set production secrets before using the override:

```bash
export FASTAPI_SESSION_SECRET=<strong-random-key>
export CONFIG_WRITE_AUTH_TOKEN=<strong-random-token>
export TOKEN_ENCRYPTION_KEY=<fernet-key>
export CONFIG_PATH=/var/lib/aiinforsearch/config/sites.yaml
export RUNTIME_CONFIG_DIR=/var/lib/aiinforsearch/config
export CONFIG_FILENAME=sites.yaml
export FASTAPI_CORS_ORIGINS=https://<public-app-host>
export VITE_API_BASE_URL=https://<public-app-host>/api
export CADDY_APP_SITE_HOSTS=<public-app-host>[,www.<public-app-host>]
export CADDY_APP_REDIRECT_HOSTS='app.example.test www.app.example.test'
export CADDY_APP_REDIRECT_ORIGIN=https://www.app.example.test
```

## Update Helper

The update helper lives at `scripts/deploy_update.sh`. For the first upgrade from
an older checkout, follow the [network bootstrap in the deployment runbook](../deployment-runbook.md#updating-the-service)
before invoking the helper with any of these options.

```bash
APP_SERVICE_NAME=api bash scripts/deploy_update.sh
```

Useful overrides:

```bash
COMPOSE_FILE=docker-compose.yml APP_SERVICE_NAME=api bash scripts/deploy_update.sh
RELOAD_CADDY=true CADDY_CONTAINER=ai-caddy APP_SERVICE_NAME=api bash scripts/deploy_update.sh
```

## Common Environment Variables

- `FASTAPI_SESSION_SECRET`: required for session login.
- `TOKEN_ENCRYPTION_KEY`: required for decrypting database-stored provider credentials.
- `CONFIG_PATH`: authoritative external writable `sites.yaml`; required by native production processes, backups, and deployment tooling.
- `RUNTIME_CONFIG_DIR` / `CONFIG_FILENAME`: mount the same host file into Compose at `/app/runtime-config/<filename>`.
- `FASTAPI_CORS_ORIGINS`: comma-separated public frontend origins allowed to call the API.
- `VITE_API_BASE_URL`: public API URL embedded into the frontend build.
- `CADDY_APP_SITE_HOSTS`: public hostnames Caddy should serve for the main app.
- `CADDY_APP_REDIRECT_HOSTS`: space-separated HTTP hosts that receive the permanent redirect.
- `CADDY_APP_REDIRECT_ORIGIN`: fixed HTTPS redirect origin without a trailing slash.
- `features.require_auth` in `CONFIG_PATH`: set to `true` to require authentication.
- `FASTAPI_ENV`: optional deployment override. If unset, FastAPI uses `CONFIG_PATH -> server.fastapi_env`.
- `BOOTSTRAP_ADMIN_TOKEN`: optional local admin bootstrap token.
- Provider credentials: create them from Settings so they are stored encrypted in the DB.

## Troubleshooting

- Port in use: change FastAPI with `--port` and keep `vite.config.ts` proxy aligned.
- Missing provider key: add or repair the encrypted provider credential in Settings, then run `python scripts/diagnose_secrets_runtime.py --json`.
- Auth issues: check `features.require_auth`, `FASTAPI_SESSION_SECRET`, and `BOOTSTRAP_ADMIN_TOKEN`.
- Agentic RAG says no ready KB: build the KB's Agentic manifest from Knowledge or with `ready_data_builder --kb-id <kb-id> --profile <profile> --validate`.
- Agentic Chat rejects the request: select exactly one ready KB and remove direct selected-document context; Agentic mode intentionally does not combine with `document_sources`.
