# AgroDS2 — Project Status

**Generated:** 2026-12-03  
**App:** Greek Precision Agriculture pilot (UTH DigiAgro / CROWN) for the DS2 Hackathon  
**Runtime:** FastAPI on `http://localhost:8000`  
**Live badge:** **Live DS2** (`/api/health` → `overall: "live"`)

> Secrets redacted: all tokens / API keys appear as `***REDACTED***`.

---

## 1. Directory tree

```
ds2hack/
├── .dockerignore
├── .env
├── .env.example
├── Dockerfile
├── PROJECT_STATUS.md
├── README.md
├── requirements.txt
├── backend/
│   ├── __init__.py
│   ├── agent.py          # Nan Builders agronomic copilot
│   ├── agronomy.py       # WUE, over-irrigation, simulator, chart series
│   ├── ds2_client.py     # DS2 dataplane connector + TTL cache
│   ├── fixtures.py       # Demo fallback (AgroNIT-shaped)
│   └── main.py           # FastAPI entrypoint
└── static/
    └── index.html        # Dashboard UI (Tailwind / Chart.js / Lucide)
```

---

## 2. Live DS2 connector diagnostics

### Root cause of previous `Fixtures` fallback

1. Marketplace Identity Hub JWTs must call the DigiAgro **dataplane**  
   `https://ds2dataplane.idt.digiagro.ds2.agronit.gr/api/public`  
   Legacy AgroNIT hosts (`https://ds2.agronit.gr/fields/...`) return **401** for these tokens.
2. Each dataset is selected by its **token**, not by URL path (all three env URLs point at the same `/api/public`).
3. Sensors reject `page` / `pageSize` / `field` / `fromTime` / `toTime` (HTTP **500**). Safe params: `limit`, `offset`, `interval`, `measurements`.
4. Auth must be **raw JWT** in `Authorization` (no `Bearer` prefix → **403** `Failed to decode token`).

The client now rewrites legacy AgroNIT URLs → dataplane, uses bare Authorization, and fetches sensors with dataplane-safe params + nested `measurements` normalization.

### Auth matrix (diagnostic)

| Mode | Result |
|------|--------|
| `Authorization: <token>` | **200** (all 3 datasets) |
| `Authorization: Bearer <token>` | **403** `{"errors":["Failed to decode token"]}` |

### Yield

| Item | Value |
|------|--------|
| Env URL | `YIELD_ENDPOINT_URL` → resolved `https://ds2dataplane.idt.digiagro.ds2.agronit.gr/api/public` |
| Token | `YIELD_TOKEN=***REDACTED***` |
| HTTP | **200** |
| `meta.total` | **1584** |
| Envelope | `{ "data": [ ... ], "meta": { ... } }` |
| Record keys | `areaDiscrepancy`, `areaSource`, `areaStremma`, `crop`, `datasetVersion`, `dbProject`, `fieldId`, `fieldUuid`, `normalizedCrop`, `polygonAreaStremma`, `product`, `varieties`, `year`, `yieldKg`, `yieldKgPerStremma` |
| Meta keys | `coverage`, `datasetVersion`, `endYear`, `limit`, `offset`, `returned`, `startYear`, `total` |
| Fixture? | **No** (`fixture: false`, source ≠ `fixture://yield`) |

### Irrigation

| Item | Value |
|------|--------|
| Env URL | `IRRIGATION_ENDPOINT_URL` → same dataplane `/api/public` |
| Token | `IRRIGATION_TOKEN=***REDACTED***` |
| HTTP | **200** |
| `meta.total` | **1584** |
| Envelope | `{ "data": [ ... ], "meta": { ... } }` |
| Record keys | `areaSource`, `areaStremma`, `crop`, `datasetVersion`, `dbProject`, `efficiency`, `events`, `fieldId`, `fieldUuid`, `normalizedCrop`, `reason`, `seasonEnd`, `seasonStart`, `seasonalTotals`, `status`, `targetEventCount`, `year` |
| Nested | `events[].date`, `events[].eventIndex`, `events[].volumeM3`; `seasonalTotals.et0Mm`, `etcMm`, `rainMm`, `effectiveRainMm`, `volumeM3` |
| Fixture? | **No** |

### Sensors (soil / weather timeseries)

| Item | Value |
|------|--------|
| Env URL | `SENSORS_ENDPOINT_URL` → same dataplane `/api/public` |
| Token | `SENSORS_TOKEN=***REDACTED***` |
| HTTP (safe params) | **200** with `limit` / `offset` / `interval=1d` / `measurements=...` |
| HTTP (unsafe) | **500** with `page`/`pageSize`/`field`/`fromTime`/`start`/`end`/`prefecture` |
| `meta.total` | **37704** (hourly default) / **1979** (`interval=1d`) |
| Envelope | `{ "data": [ { timestamp, field_id, measurements } ], "meta": { ... } }` |
| Top-level keys | `field_id`, `timestamp`, `measurements` |
| `measurements.*` (from meta) | `AIRTEMP`, `AIRHUMID`, `ATM_PRESS`, `CHILL_HOURS`, `CHILL_UNITS`, `GDH_ANDERSON`, `LEAFWET`, `PHOTORAW`, `SOILTEMP`, `WATERMARK`, `AVG_WINDDIRECTION`, `AVG_WINDSPEEDKMH`, `EVAPOTRANSPIRATION`, `EVAPO_DAILY`, `RAINMM`, `WINDDIRECTION`, `WINDSPEEDKMH`, `SOLARRADIATION` |
| Chart | Moisture (`WATERMARK`) + Rain (`RAINMM`) populated (~8 daily points per field / fleet aggregate) |
| Fixture? | **No** (`mode: dataplane_timeseries`) |

### Verified local API

| Route | Result |
|-------|--------|
| `GET /api/health` | `overall: "live"`, `live: true`, `fixture_fallback: false` |
| `GET /api/schema-debug` | yield/irrigation/sensors all `status: "ok"` |
| `GET /api/analytics?field=<id>` | `sources[].fixture: false`; `sensors.point_count > 0` |

---

## 3. FastAPI surface, agronomy & frontend

### Endpoints (`/api/*`)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/` | Serves `static/index.html` |
| GET | `/api/health` | Connector live / partial / fixture / down |
| GET | `/api/schema-debug` | Discovered keys, samples, resolved endpoints |
| GET | `/api/units` | Stremma ↔ ha / m² notes |
| GET | `/api/fields` | Distinct fields from yield + irrigation |
| GET | `/api/years` | Available harvest years |
| GET | `/api/kpis` | Active fields, avg yield, total irrigation m³, savings |
| GET | `/api/analytics` | Yield/irrigation series, sensor moisture/rain chart, efficiency, over-irrigation |
| POST | `/api/simulate` | What-if irrigation reduction |
| POST | `/api/chat` | Agronomic copilot (Nan Builders) |
| GET | `/api/yield` | Proxy + normalize yield records |
| GET | `/api/irrigation` | Proxy + normalize irrigation seasons/events |
| GET | `/api/sensors` | Proxy + normalize soil/weather timeseries |

### Agronomic formulas (`backend/agronomy.py`)

| Function | Formula / rule |
|----------|----------------|
| Units | 1 stremma = 1000 m² = 0.1 ha; `tons/ha = (kg/stremma) / 100`; ~1 mm over 1 stremma ≈ 1 m³ |
| WUE | `wue_kg_per_m3 = yield_kg / water_m3`; `m3_per_stremma = water_m3 / area_stremma` |
| Over-irrigation | Flag events when soil already wet (high % moisture or low Watermark) or rain ≥ 2 mm within ±24 h; avoidable ≈ 40% of flagged event volume; fallback 10% on seasons > 80 m³/stremma |
| Cost | `savings_eur = savings_m3 × water_cost_eur_per_m3` (default **0.18 €/m³**) |
| Simulator | Water saved = `current × reduction%`; yield impact 0% if cut ≤15% and WUE &lt; 2 (or unknown); mild 2–4% for 15–25%; up to ~8% above 25% |
| Sensor chart | Align `WATERMARK` → moisture and `RAINMM` → rain by timestamp; fleet mean aggregate when no field / empty field |

### Frontend features (`static/index.html`)

- Single-page dashboard: KPIs, field/year selectors, Analytics charts, Simulator, Copilot
- Status badge: **DS2 Live** (green) / Partial / Fixtures / Offline
- Charts (Chart.js): Yield kg/stremma + irrigation m³/stremma; Moisture + Rain mm
- EN / EL i18n toggle
- What-if sliders (reduction %, €/m³) with live local preview + `/api/simulate`
- Copilot chat grounded in DS2 tools (Nan Builders)

---

## 4. Docker / Helm (CONT) packaging notes

### Status (2026-12-03 13:45 CET)

| Item | Status |
|------|--------|
| Helm chart CONT | **Ready** at `c:\Users\Lautaro.Sarni\dev\agrods2\` |
| Base chart | `./charts/ds2modulebase4` (Marketplace) |
| Component | `agrods2app` (no hyphens) · port **8000** |
| Image ref in chart | `image.name: agrods2` · `tag: "1.0.0"` |
| Env config | 10 vars in `values.yaml` → ConfigMap (`app.env: true`) |
| Docker Desktop | **Not installed** on this machine — block for build/push |
| `ds2-eu/helmreleases` | **Private** (404) — chart rebuilt from CONT docs + public IDM pattern |

### Chart files

```
../agrods2/
├── Chart.yaml                 # name: agrods2, version: 1.0.0
├── values.yaml                # agrods2app.config (tokens from local .env)
├── values.example.yaml
├── PACKAGING.md
├── scripts/build-push-image.ps1
└── templates/
    ├── _helpers.tpl
    └── agrods2app.yaml
```

### Current `Dockerfile`

```dockerfile
FROM python:3.11-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt
COPY backend ./backend
COPY static ./static
EXPOSE 8000
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

### Environment variables (names only)

| Variable | Required | Notes |
|----------|----------|-------|
| `YIELD_ENDPOINT_URL` | yes | Dataplane public URL |
| `YIELD_TOKEN` | yes | Dataset-bound JWT (`***REDACTED***`) |
| `IRRIGATION_ENDPOINT_URL` | yes | Same dataplane public URL |
| `IRRIGATION_TOKEN` | yes | |
| `SENSORS_ENDPOINT_URL` | yes | Same dataplane public URL |
| `SENSORS_TOKEN` | yes | |
| `NAN_BASE_URL` | yes (copilot) | e.g. `https://api.nan.builders/v1` |
| `NAN_API_KEY` | yes (copilot) | |
| `NAN_MODEL` | optional | default `qwen3.8-flash` |
| `DS2_FIXTURE_FALLBACK` | optional | `"1"`/`"0"` — must be quoted |

### Build / push via GitHub Actions (recommended — no Docker Desktop)

Repo: https://github.com/Portuno/ds2-greek  
Workflow: `.github/workflows/docker-publish.yml` → push `main` or `workflow_dispatch`  
Image (public once visibility flipped): `ghcr.io/portuno/agrods2:1.0.0` (+ `:latest`)

```powershell
# After Actions succeeds and package is Public:
docker pull ghcr.io/portuno/agrods2:1.0.0
```

### Build / push local (optional, needs Docker)

```powershell
cd c:\Users\Lautaro.Sarni\dev\ds2hack
docker login ghcr.io
docker build --platform linux/amd64 -t ghcr.io/portuno/agrods2:1.0.0 .
docker push ghcr.io/portuno/agrods2:1.0.0
```

### Local run

```powershell
python -m pip install -r requirements.txt
python -m uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

---

## 5. Fix summary (this iteration)

- Pointed connectors at Marketplace dataplane; auto-rewrite legacy AgroNIT URLs.
- Auth: raw JWT only on dataplane (no Bearer retry there).
- Sensors: dataplane timeseries path with `limit`/`offset`/`interval`/`measurements`; expand nested `measurements`; client-side field filter + fleet aggregate so Moisture/Rain chart is never blank.
- Fixed naive/aware datetime compare in over-irrigation detection.
- Analytics builds a single aligned sensor series for Chart.js.
- Confirmed `/api/health` → **live** and `/api/schema-debug` → all three datasets **ok**.
