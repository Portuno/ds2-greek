# AgroDS2 — Make the Pilot Data Make Sense

Greek Precision Agriculture pilot (UTH DigiAgro / CROWN AgroScience) for the DS2 Hackathon.

## Stack

- **Backend:** FastAPI + httpx + pandas + OpenAI-compatible Nan Builders client
- **Frontend:** `static/index.html` (Tailwind, Chart.js, Lucide via CDN)
- **Port:** `8000` (Docker / DS2 Marketplace CONT ready)

## Configure

Copy `.env.example` to `.env` and set:

- `YIELD_ENDPOINT_URL` / `YIELD_TOKEN`
- `IRRIGATION_ENDPOINT_URL` / `IRRIGATION_TOKEN`
- `SENSORS_ENDPOINT_URL` / `SENSORS_TOKEN`
- `NAN_BASE_URL` / `NAN_API_KEY` / `NAN_MODEL`

Marketplace dataplane (required for Identity Hub JWTs):

- All three datasets: `https://ds2dataplane.idt.digiagro.ds2.agronit.gr/api/public`
- The **token** selects Yield vs Irrigation vs Sensors (same URL).
- Authorization header uses the **exact** token string from `.env` (no `Bearer` prefix).

Legacy `https://ds2.agronit.gr/...` URLs are auto-rewritten to the dataplane by `backend/ds2_client.py`. Sensors must use `limit`/`offset`/`interval`/`measurements` (not `page`/`field`/`fromTime`). If a connector hard-fails, `DS2_FIXTURE_FALLBACK=1` (default) keeps the demo alive (badge: *Fixtures*).

## Run locally

```powershell
python -m pip install -r requirements.txt
python -m uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
```

Open http://localhost:8000

Useful debug routes:

- `GET /api/health`
- `GET /api/schema-debug`

## Docker (sin Docker Desktop en Windows)

La imagen **linux/amd64** se publica con GitHub Actions en GHCR:

- `ghcr.io/portuno/agrods2:1.0.0`
- `ghcr.io/portuno/agrods2:latest`
- también etiquetada como `ghcr.io/portuno/ds2-greek:1.0.0`

Push a `main` (o *Actions → Build and publish Docker image → Run workflow*) dispara el build (~5–10 min). El `.env` local **no** se sube (está en `.gitignore`); los secretos van por ConfigMap/env en CONT.

Tras el primer publish, si el paquete queda privado:  
[Package settings → Change visibility → Public](https://github.com/users/Portuno/packages/container/agrods2/settings)

```bash
# Pull público (sin login si el package es Public)
docker pull ghcr.io/portuno/agrods2:1.0.0
docker run --env-file .env -p 8000:8000 ghcr.io/portuno/agrods2:1.0.0
```

Build local (opcional, requiere Docker):

```bash
docker build --platform linux/amd64 -t agrods2:1.0.0 .
docker run --env-file .env -p 8000:8000 agrods2:1.0.0
```
