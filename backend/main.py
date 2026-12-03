"""FastAPI entrypoint — AgroDS2 Greek Precision Agriculture dashboard."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend import agronomy
from backend.agent import copilot
from backend.ds2_client import ds2_client

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await ds2_client.startup()
    logger.info("DS2 schema inspection complete: %s", {k: v.get("status") for k, v in ds2_client.schema.items()})
    yield
    await ds2_client.shutdown()


app = FastAPI(
    title="AgroDS2",
    description="Make the Pilot Data Make Sense — Greek Precision Agriculture (UTH / CROWN)",
    version="1.0.0",
    lifespan=lifespan,
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1)
    history: Optional[list[dict[str, str]]] = None
    language: Optional[str] = Field(
        None,
        description="UI language preference: en | el (auto-detect from message if omitted)",
    )


class SimulateRequest(BaseModel):
    field: Optional[str] = None
    year: Optional[int] = None
    reduction_pct: float = 20
    water_cost_eur_per_m3: float = agronomy.DEFAULT_WATER_COST_EUR_PER_M3


@app.get("/")
async def index() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="static/index.html missing")
    return FileResponse(index_path)


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return await ds2_client.get_health_status()


@app.get("/api/schema-debug")
async def schema_debug() -> dict[str, Any]:
    return await ds2_client.get_schema_debug()


@app.get("/api/units")
async def units() -> dict[str, Any]:
    return agronomy.explain_units()


@app.get("/api/fields")
async def list_fields() -> dict[str, Any]:
    y = await ds2_client.get_crop_yield(page_size=500)
    i = await ds2_client.get_irrigation_data(page_size=500)
    fields: dict[str, dict[str, Any]] = {}
    for row in (y.get("items") or []) + (i.get("items") or []):
        key = row.get("field_uuid") or row.get("field_id")
        if not key:
            continue
        fields[str(key)] = {
            "field_uuid": row.get("field_uuid"),
            "field_id": row.get("field_id"),
            "crop": row.get("crop"),
            "db_project": row.get("db_project"),
        }
    return {
        "fields": sorted(fields.values(), key=lambda x: str(x.get("field_uuid") or x.get("field_id"))),
        "sources": [
            {"dataset": "yield", "endpoint": y.get("source_endpoint"), "ok": y.get("ok")},
            {"dataset": "irrigation", "endpoint": i.get("source_endpoint"), "ok": i.get("ok")},
        ],
    }


@app.get("/api/years")
async def list_years() -> dict[str, Any]:
    y = await ds2_client.get_crop_yield(page_size=500)
    i = await ds2_client.get_irrigation_data(page_size=500)
    years = sorted(
        {
            r.get("year")
            for r in (y.get("items") or []) + (i.get("items") or [])
            if r.get("year") is not None
        }
    )
    return {"years": years}


@app.get("/api/kpis")
async def kpis() -> dict[str, Any]:
    y = await ds2_client.get_crop_yield(page_size=500)
    i = await ds2_client.get_irrigation_data(page_size=500)
    over = agronomy.detect_over_irrigation(i.get("items") or [], [])
    health = await ds2_client.get_health_status()
    return {
        **agronomy.aggregate_kpis(y.get("items") or [], i.get("items") or [], over),
        "health": health,
        "data_ok": bool(y.get("ok") or i.get("ok")),
        "errors": {
            "yield": None if y.get("ok") else y.get("error"),
            "irrigation": None if i.get("ok") else i.get("error"),
        },
    }


@app.get("/api/analytics")
async def analytics(
    field: Optional[str] = Query(None),
    year: Optional[int] = Query(None),
) -> dict[str, Any]:
    y = await ds2_client.get_crop_yield(page_size=500, field=field)
    i = await ds2_client.get_irrigation_data(page_size=500, field=field)
    series = agronomy.analytics_series(y.get("items") or [], i.get("items") or [], field=field, year=year)

    sensors = await ds2_client.get_sensor_readings(
        field=field,
        page_size=1000,
        measurement="WATERMARK",
    )
    sensor_items = sensors.get("items") or []
    sensor_series = agronomy.build_sensor_chart_series(sensor_items)
    sensor_series["sources"] = [
        {
            "dataset": "sensors",
            "endpoint": sensors.get("source_endpoint"),
            "ok": sensors.get("ok"),
            "fixture": sensors.get("fixture"),
            "aggregated": sensors.get("aggregated"),
        }
    ]
    sensor_series["ok"] = bool(sensor_series.get("point_count"))
    over = agronomy.detect_over_irrigation(i.get("items") or [], sensor_items)

    efficiency = agronomy.build_field_efficiency_table(y.get("items") or [], i.get("items") or [])
    return {
        "series": series,
        "sensors": sensor_series,
        "efficiency": efficiency,
        "over_irrigation": over,
        "sources": [
            {"dataset": "yield", "endpoint": y.get("source_endpoint"), "ok": y.get("ok"), "fixture": y.get("fixture")},
            {"dataset": "irrigation", "endpoint": i.get("source_endpoint"), "ok": i.get("ok"), "fixture": i.get("fixture")},
            {"dataset": "sensors", "endpoint": sensors.get("source_endpoint"), "ok": sensors.get("ok"), "fixture": sensors.get("fixture")},
        ],
    }


@app.post("/api/simulate")
async def simulate(body: SimulateRequest) -> dict[str, Any]:
    irr = await ds2_client.get_irrigation_data(field=body.field, page_size=500)
    yld = await ds2_client.get_crop_yield(field=body.field, page_size=500)
    seasons = irr.get("items") or []
    yields = yld.get("items") or []
    if body.year is not None:
        seasons = [s for s in seasons if s.get("year") == body.year]
        yields = [s for s in yields if s.get("year") == body.year]

    water = sum(s.get("volume_m3") or 0 for s in seasons)
    yield_kg = sum(s.get("yield_kg") or 0 for s in yields) or None
    wue = (yield_kg / water) if yield_kg and water else None
    result = agronomy.simulate_irrigation_reduction(
        current_water_m3=water,
        reduction_pct=body.reduction_pct,
        water_cost_eur_per_m3=body.water_cost_eur_per_m3,
        current_wue_kg_per_m3=wue,
        current_yield_kg=yield_kg,
    )
    return {
        "ok": True,
        "field": body.field,
        "year": body.year,
        "simulation": result,
        "sources": [
            {"dataset": "irrigation", "endpoint": irr.get("source_endpoint"), "ok": irr.get("ok")},
            {"dataset": "yield", "endpoint": yld.get("source_endpoint"), "ok": yld.get("ok")},
        ],
    }


@app.post("/api/chat")
async def chat(body: ChatRequest) -> dict[str, Any]:
    return await copilot.chat(body.message, body.history, preferred_language=body.language)


@app.get("/api/yield")
async def yield_proxy(
    page: int = 1,
    pageSize: int = 100,
    startYear: int = 2020,
    endYear: int = 2025,
    db_project: Optional[str] = None,
    field: Optional[str] = None,
) -> dict[str, Any]:
    return await ds2_client.get_crop_yield(page, pageSize, startYear, endYear, db_project, field)


@app.get("/api/irrigation")
async def irrigation_proxy(
    page: int = 1,
    pageSize: int = 100,
    startYear: int = 2020,
    endYear: int = 2025,
    db_project: Optional[str] = None,
    field: Optional[str] = None,
) -> dict[str, Any]:
    return await ds2_client.get_irrigation_data(page, pageSize, startYear, endYear, db_project, field)


@app.get("/api/sensors")
async def sensors_proxy(
    page: int = 1,
    pageSize: int = 100,
    prefecture: Optional[str] = None,
    field: Optional[str] = None,
    fromTime: Optional[str] = None,
    toTime: Optional[str] = None,
    measurement: str = "WATERMARK",
) -> dict[str, Any]:
    return await ds2_client.get_sensor_readings(
        page=page,
        page_size=pageSize,
        prefecture=prefecture,
        field=field,
        from_time=fromTime,
        to_time=toTime,
        measurement=measurement,
    )
