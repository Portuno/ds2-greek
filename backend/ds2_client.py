"""DS2 / AgroNIT data connector with live schema inspection and TTL cache."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections import defaultdict
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from dotenv import load_dotenv

from backend import fixtures

load_dotenv()

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 300
DEFAULT_TIMEOUT = 45.0
DATAPLANE_PUBLIC = "https://ds2dataplane.idt.digiagro.ds2.agronit.gr/api/public"
FIXTURE_FALLBACK = os.getenv("DS2_FIXTURE_FALLBACK", "1").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
# Sensor dataplane rejects page/pageSize/fromTime/field query combos (HTTP 500).
SENSOR_SAFE_MEASUREMENTS = "WATERMARK,RAINMM,SOILTEMP,AIRTEMP,AIRHUMID"

FIELD_ID_KEYS = (
    "fieldId",
    "field_id",
    "fieldUuid",
    "field_uuid",
    "field",
    "uuid",
    "parcel_id",
    "parcelId",
    "FieldID",
    "_id",
)
YEAR_KEYS = ("year", "Year", "harvestYear", "harvest_year", "seasonYear")
CROP_KEYS = ("normalizedCrop", "crop", "Crop", "cropType", "crop_type", "variety")
YIELD_PER_STREMMA_KEYS = (
    "yieldKgPerStremma",
    "yield_kg_per_stremma",
    "kg_per_stremma",
    "yieldPerStremma",
    "yield",
    "yield_rate",
)
TOTAL_KG_KEYS = ("yieldKg", "yield_kg", "totalKg", "total_kg", "harvestedKg", "massKg")
AREA_KEYS = ("areaStremma", "area_stremma", "stremma", "area", "acres")
WATER_M3_KEYS = (
    "volumeM3",
    "volume_m3",
    "water_m3",
    "waterM3",
    "m3",
    "irrigation_m3",
    "irrigationVolume",
)
TIMESTAMP_KEYS = (
    "timestamp",
    "time",
    "datetime",
    "date",
    "ts",
    "observedAt",
    "fromTime",
)
MOISTURE_KEYS = (
    "soilMoisture",
    "soil_moisture",
    "WATERMARK",
    "watermark",
    "moisture",
    "soil_moisture_pct",
    "value",
)
SOIL_TEMP_KEYS = ("soilTemp", "soil_temp", "SOILTEMP", "soilTemperature")
AIR_TEMP_KEYS = ("airTemp", "air_temp", "AIRTEMP", "temperature", "temp")
RAIN_KEYS = ("rainMm", "rain_mm", "RAINMM", "precipitation", "rainfall")
HUMIDITY_KEYS = ("airHumidity", "air_humidity", "AIRHUMID", "humidity", "relativeHumidity")


def _now() -> float:
    return time.time()


def _is_placeholder_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return (not u) or u.startswith("pega_") or "placeholder" in u or not u.startswith("http")


def _normalize_endpoint_url(url: str) -> str:
    """Map legacy AgroNIT paths to the Marketplace dataplane public URL.

    DS2 Identity Hub JWTs are bound to ``…/api/public``; calling
    ``https://ds2.agronit.gr/fields/...`` directly returns 401.
    """
    u = (url or "").strip()
    if not u:
        return u
    lower = u.lower()
    if "dataplane" in lower and "/api/public" in lower:
        # Token selects the dataset; path suffixes are ignored by the gateway.
        parsed = urlparse(u)
        return f"{parsed.scheme}://{parsed.netloc}/api/public"
    if "ds2.agronit.gr" in lower and "dataplane" not in lower:
        return DATAPLANE_PUBLIC
    return u


def _is_dataplane_url(url: str) -> bool:
    lower = (url or "").lower()
    return "dataplane" in lower or lower.rstrip("/").endswith("/api/public")


def _pick(record: dict[str, Any], keys: tuple[str, ...], default: Any = None) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    lower_map = {str(k).lower(): k for k in record.keys()}
    for key in keys:
        real = lower_map.get(key.lower())
        if real is not None and record[real] is not None:
            return record[real]
    return default


def _as_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> Optional[int]:
    f = _as_float(value)
    return int(f) if f is not None else None


def unwrap_items(payload: Any) -> tuple[list[Any], Optional[int], dict[str, Any]]:
    """Handle direct lists and paginated envelopes ({items}|{data}|{results})."""
    meta: dict[str, Any] = {}
    if isinstance(payload, list):
        return payload, len(payload), meta
    if not isinstance(payload, dict):
        return [], 0, meta

    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    for key in ("items", "data", "results", "records", "rows"):
        value = payload.get(key)
        if isinstance(value, list):
            total = payload.get("total")
            if total is None and isinstance(meta, dict):
                total = meta.get("total")
            return value, _as_int(total), meta
        if isinstance(value, dict):
            nested_items, nested_total, nested_meta = unwrap_items(value)
            if nested_items:
                return nested_items, nested_total, {**meta, **nested_meta}
    return [], _as_int(payload.get("total")), meta


def extract_keys(records: list[Any], limit: int = 5) -> list[str]:
    keys: set[str] = set()
    for row in records[:limit]:
        if not isinstance(row, dict):
            continue
        keys.update(str(k) for k in row.keys())
        for nested_name in ("seasonalTotals", "events", "metrics", "readings", "measurements"):
            nested = row.get(nested_name)
            if isinstance(nested, dict):
                keys.update(f"{nested_name}.{k}" for k in nested.keys())
            elif isinstance(nested, list) and nested and isinstance(nested[0], dict):
                keys.update(f"{nested_name}[].{k}" for k in nested[0].keys())
    return sorted(keys)


class TTLCache:
    def __init__(self, ttl_seconds: int = CACHE_TTL_SECONDS) -> None:
        self.ttl = ttl_seconds
        self._store: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Any:
        hit = self._store.get(key)
        if not hit:
            return None
        expires, value = hit
        if _now() > expires:
            self._store.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any) -> None:
        self._store[key] = (_now() + self.ttl, value)

    def clear(self) -> None:
        self._store.clear()


class DS2Client:
    def __init__(self) -> None:
        self.yield_url = _normalize_endpoint_url(os.getenv("YIELD_ENDPOINT_URL", ""))
        self.yield_token = os.getenv("YIELD_TOKEN", "").strip()
        self.irrigation_url = _normalize_endpoint_url(os.getenv("IRRIGATION_ENDPOINT_URL", ""))
        self.irrigation_token = os.getenv("IRRIGATION_TOKEN", "").strip()
        self.sensors_url = _normalize_endpoint_url(os.getenv("SENSORS_ENDPOINT_URL", ""))
        self.sensors_token = os.getenv("SENSORS_TOKEN", "").strip()
        self.cache = TTLCache()
        self.schema: dict[str, Any] = {
            "yield": {"keys": [], "sample": None, "status": "unknown", "error": None},
            "irrigation": {"keys": [], "sample": None, "status": "unknown", "error": None},
            "sensors": {"keys": [], "sample": None, "status": "unknown", "error": None},
        }
        self._client: Optional[httpx.AsyncClient] = None

    async def startup(self) -> None:
        self.reload_env()
        self._client = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=True)
        await self.inspect_all_schemas()

    async def shutdown(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=True)
        return self._client

    def _auth_headers(self, token: str) -> dict[str, str]:
        # Dataplane expects the raw JWT in Authorization (Bearer prefix → 403).
        return {"Authorization": token, "Accept": "application/json"}

    def reload_env(self) -> None:
        """Re-read endpoint URLs/tokens from environment (useful after .env edits)."""
        load_dotenv(override=True)
        self.yield_url = _normalize_endpoint_url(os.getenv("YIELD_ENDPOINT_URL", ""))
        self.yield_token = os.getenv("YIELD_TOKEN", "").strip()
        self.irrigation_url = _normalize_endpoint_url(os.getenv("IRRIGATION_ENDPOINT_URL", ""))
        self.irrigation_token = os.getenv("IRRIGATION_TOKEN", "").strip()
        self.sensors_url = _normalize_endpoint_url(os.getenv("SENSORS_ENDPOINT_URL", ""))
        self.sensors_token = os.getenv("SENSORS_TOKEN", "").strip()
        self.cache.clear()

    def _cache_key(self, dataset: str, params: dict[str, Any]) -> str:
        raw = json.dumps({"dataset": dataset, "params": params}, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()

    def _with_query(self, url: str, params: dict[str, Any]) -> str:
        parsed = urlparse(url)
        existing = dict(parse_qsl(parsed.query, keep_blank_values=True))
        for key, value in params.items():
            if value is None or value == "":
                continue
            existing[key] = str(value)
        return urlunparse(parsed._replace(query=urlencode(existing)))

    def _pagination_params(
        self,
        page: int = 1,
        page_size: int = 100,
        start_year: Optional[int] = None,
        end_year: Optional[int] = None,
        db_project: Optional[str] = None,
        **extra: Any,
    ) -> dict[str, Any]:
        offset = max(0, (page - 1) * page_size)
        params: dict[str, Any] = {
            "page": page,
            "pageSize": page_size,
            "limit": page_size,
            "offset": offset,
        }
        if start_year is not None:
            params["startYear"] = start_year
        if end_year is not None:
            params["endYear"] = end_year
        if db_project:
            params["db_project"] = db_project
        params.update({k: v for k, v in extra.items() if v is not None and v != ""})
        return params

    async def _request(
        self,
        dataset: str,
        url: str,
        token: str,
        params: Optional[dict[str, Any]] = None,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        if _is_placeholder_url(url):
            return {
                "ok": False,
                "status_code": None,
                "error": f"{dataset} endpoint URL is missing or placeholder",
                "items": [],
                "total": 0,
                "raw": None,
                "endpoint": url,
            }
        if not token:
            return {
                "ok": False,
                "status_code": None,
                "error": f"{dataset} token missing",
                "items": [],
                "total": 0,
                "raw": None,
                "endpoint": url,
            }

        params = params or {}
        cache_key = self._cache_key(dataset, {"url": url, **params})
        if use_cache:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return cached

        full_url = self._with_query(url, params)
        client = self._ensure_client()
        try:
            resp = await client.get(full_url, headers=self._auth_headers(token))
            # Only retry Bearer on non-dataplane hosts (dataplane rejects Bearer → 403).
            if (
                resp.status_code == 401
                and not token.lower().startswith("bearer ")
                and not _is_dataplane_url(url)
            ):
                resp = await client.get(
                    full_url,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )

            if resp.status_code >= 400:
                result = {
                    "ok": False,
                    "status_code": resp.status_code,
                    "error": resp.text[:500],
                    "items": [],
                    "total": 0,
                    "raw": None,
                    "endpoint": full_url,
                }
            else:
                payload = resp.json()
                items, total, meta = unwrap_items(payload)
                result = {
                    "ok": True,
                    "status_code": resp.status_code,
                    "error": None,
                    "items": items,
                    "total": total if total is not None else len(items),
                    "meta": meta,
                    "raw": payload,
                    "endpoint": full_url,
                }
        except Exception as exc:  # noqa: BLE001
            logger.exception("DS2 request failed for %s", dataset)
            result = {
                "ok": False,
                "status_code": None,
                "error": str(exc),
                "items": [],
                "total": 0,
                "raw": None,
                "endpoint": full_url,
            }

        if use_cache and result.get("ok"):
            self.cache.set(cache_key, result)
        return result

    async def inspect_all_schemas(self) -> dict[str, Any]:
        await self._inspect_dataset("yield", self.yield_url, self.yield_token)
        await self._inspect_dataset("irrigation", self.irrigation_url, self.irrigation_token)
        await self._inspect_sensors_schema()
        return self.schema

    async def _inspect_dataset(self, name: str, url: str, token: str) -> None:
        params = self._pagination_params(page=1, page_size=20, start_year=2020, end_year=2025)
        result = await self._request(name, url, token, params, use_cache=False)
        if result["ok"] and result["items"]:
            first = result["items"][0]
            sample = first if isinstance(first, dict) else {"value": first}
            self.schema[name] = {
                "keys": extract_keys(result["items"]),
                "sample": sample,
                "status": "ok",
                "error": None,
                "endpoint": result["endpoint"],
                "total": result["total"],
            }
        else:
            self.schema[name] = {
                "keys": [],
                "sample": None,
                "status": "error",
                "error": result.get("error"),
                "endpoint": result.get("endpoint") or url,
                "status_code": result.get("status_code"),
                "total": 0,
            }

    async def _inspect_sensors_schema(self) -> None:
        url = self.sensors_url
        if _is_placeholder_url(url):
            self.schema["sensors"] = {
                "keys": [],
                "sample": None,
                "status": "error",
                "error": "sensors endpoint URL is missing or placeholder",
                "endpoint": url,
            }
            return

        if _is_dataplane_url(url):
            params = {
                "limit": 20,
                "offset": 0,
                "interval": "1d",
                "measurements": SENSOR_SAFE_MEASUREMENTS,
            }
            result = await self._request("sensors", url, self.sensors_token, params, use_cache=False)
            if result["ok"] and result["items"]:
                first = result["items"][0]
                sample = first if isinstance(first, dict) else {"value": first}
                keys = set(extract_keys(result["items"], limit=20))
                meta = result.get("meta") or {}
                for m in meta.get("measurements") or []:
                    keys.add(f"measurements.{m}")
                self.schema["sensors"] = {
                    "keys": sorted(keys),
                    "sample": sample,
                    "status": "ok",
                    "error": None,
                    "endpoint": result["endpoint"],
                    "total": result["total"],
                    "mode": "dataplane_timeseries",
                    "meta_measurements": meta.get("measurements"),
                    "note": (
                        "Prefecture timeseries envelope {timestamp, field_id, measurements{…}}. "
                        "Use limit/offset/interval/measurements only — page/field/fromTime cause 500."
                    ),
                }
                return
            self.schema["sensors"] = {
                "keys": [],
                "sample": None,
                "status": "error",
                "error": result.get("error"),
                "endpoint": result.get("endpoint") or url,
                "status_code": result.get("status_code"),
                "total": 0,
            }
            return

        params = self._pagination_params(page=1, page_size=20)
        params["fromTime"] = "2024-01-01T00:00:00Z"
        params["toTime"] = "2024-12-31T23:59:59Z"
        result = await self._request("sensors", url, self.sensors_token, params, use_cache=False)

        if result["ok"] and result["items"]:
            first = result["items"][0]
            sample = first if isinstance(first, dict) else {"value": first}
            self.schema["sensors"] = {
                "keys": extract_keys(result["items"]),
                "sample": sample,
                "status": "ok",
                "error": None,
                "endpoint": result["endpoint"],
                "total": result["total"],
            }
            return

        fields_result = await self._request(
            "sensors_fields",
            url.rstrip("/"),
            self.sensors_token,
            {"limit": 5, "offset": 0, "page": 1, "pageSize": 5},
            use_cache=False,
        )
        if fields_result["ok"] and fields_result["items"]:
            sample = fields_result["items"][0]
            self.schema["sensors"] = {
                "keys": extract_keys(fields_result["items"])
                + ["nodehistory.timestamp", "nodehistory.value", "measurement"],
                "sample": sample if isinstance(sample, dict) else {"value": sample},
                "status": "ok",
                "error": None,
                "endpoint": fields_result["endpoint"],
                "mode": "fields_base_plus_nodehistory",
                "note": "Use /{fieldId}/nodehistory/timeseries?measurement=WATERMARK|SOILTEMP|AIRTEMP|RAINMM",
                "total": fields_result["total"],
            }
            return

        self.schema["sensors"] = {
            "keys": [],
            "sample": None,
            "status": "error",
            "error": result.get("error") or fields_result.get("error"),
            "endpoint": result.get("endpoint") or url,
            "status_code": result.get("status_code") or fields_result.get("status_code"),
            "total": 0,
        }

    def normalize_yield(self, record: dict[str, Any]) -> dict[str, Any]:
        field_id = _pick(record, FIELD_ID_KEYS)
        field_uuid = record.get("fieldUuid") or record.get("field_uuid") or field_id
        area = _as_float(_pick(record, AREA_KEYS))
        kg_stremma = _as_float(_pick(record, YIELD_PER_STREMMA_KEYS))
        total_kg = _as_float(_pick(record, TOTAL_KG_KEYS))
        if total_kg is None and kg_stremma is not None and area:
            total_kg = kg_stremma * area
        return {
            "field_id": str(field_id) if field_id is not None else None,
            "field_uuid": str(field_uuid) if field_uuid is not None else None,
            "year": _as_int(_pick(record, YEAR_KEYS)),
            "crop": _pick(record, CROP_KEYS),
            "area_stremma": area,
            "yield_kg_per_stremma": kg_stremma,
            "yield_kg": total_kg,
            "db_project": record.get("dbProject") or record.get("db_project"),
            "raw": record,
        }

    def normalize_irrigation(self, record: dict[str, Any]) -> dict[str, Any]:
        field_id = _pick(record, FIELD_ID_KEYS)
        field_uuid = record.get("fieldUuid") or record.get("field_uuid") or field_id
        area = _as_float(_pick(record, AREA_KEYS))
        seasonal = record.get("seasonalTotals") if isinstance(record.get("seasonalTotals"), dict) else {}
        volume = _as_float(_pick(seasonal, WATER_M3_KEYS) if seasonal else None)
        if volume is None:
            volume = _as_float(_pick(record, WATER_M3_KEYS))
        if volume is None and isinstance(record.get("events"), list):
            vols = [_as_float(ev.get("volumeM3") if isinstance(ev, dict) else None) for ev in record["events"]]
            nums = [v for v in vols if v is not None]
            volume = sum(nums) if nums else None
        rain_mm = _as_float(seasonal.get("rainMm") or seasonal.get("effectiveRainMm"))
        events = []
        for ev in record.get("events") or []:
            if not isinstance(ev, dict):
                continue
            events.append(
                {
                    "date": ev.get("date"),
                    "volume_m3": _as_float(ev.get("volumeM3") or ev.get("volume_m3") or ev.get("m3")),
                    "event_index": ev.get("eventIndex") or ev.get("event_index"),
                }
            )
        return {
            "field_id": str(field_id) if field_id is not None else None,
            "field_uuid": str(field_uuid) if field_uuid is not None else None,
            "year": _as_int(_pick(record, YEAR_KEYS)),
            "crop": _pick(record, CROP_KEYS),
            "area_stremma": area,
            "volume_m3": volume,
            "rain_mm": rain_mm,
            "events": events,
            "db_project": record.get("dbProject") or record.get("db_project"),
            "raw": record,
        }

    def normalize_sensor(self, record: dict[str, Any], measurement: Optional[str] = None) -> dict[str, Any]:
        measurements = record.get("measurements") if isinstance(record.get("measurements"), dict) else {}
        flat = {**record, **measurements}
        field_id = _pick(flat, FIELD_ID_KEYS)
        ts = _pick(flat, TIMESTAMP_KEYS)
        value = _as_float(flat.get("value"))
        moisture = _as_float(_pick(flat, MOISTURE_KEYS))
        soil_temp = _as_float(_pick(flat, SOIL_TEMP_KEYS))
        air_temp = _as_float(_pick(flat, AIR_TEMP_KEYS))
        rain = _as_float(_pick(flat, RAIN_KEYS))
        humidity = _as_float(_pick(flat, HUMIDITY_KEYS))
        # Dataplane nested measurements (preferred).
        if moisture is None:
            moisture = _as_float(measurements.get("WATERMARK"))
        if soil_temp is None:
            soil_temp = _as_float(measurements.get("SOILTEMP"))
        if air_temp is None:
            air_temp = _as_float(measurements.get("AIRTEMP"))
        if rain is None:
            rain = _as_float(measurements.get("RAINMM"))
        if humidity is None:
            humidity = _as_float(measurements.get("AIRHUMID"))
        meas = measurement or record.get("measurement")
        if meas == "WATERMARK" and moisture is None:
            moisture = value
        if meas == "SOILTEMP" and soil_temp is None:
            soil_temp = value
        if meas == "AIRTEMP" and air_temp is None:
            air_temp = value
        if meas == "RAINMM" and rain is None:
            rain = value
        if meas == "AIRHUMID" and humidity is None:
            humidity = value
        if value is None and meas == "WATERMARK":
            value = moisture
        elif value is None and meas == "RAINMM":
            value = rain
        elif value is None and meas == "SOILTEMP":
            value = soil_temp
        elif value is None and meas == "AIRTEMP":
            value = air_temp
        return {
            "field_id": str(field_id) if field_id is not None else None,
            "timestamp": ts,
            "measurement": meas,
            "value": value,
            "soil_moisture": moisture,
            "soil_temp": soil_temp,
            "air_temp": air_temp,
            "rain_mm": rain,
            "humidity": humidity,
            "measurements": measurements or None,
            "prefecture": record.get("prefecture") or record.get("Prefecture"),
            "raw": record,
        }

    def _filter_field(self, items: list[dict[str, Any]], field: Optional[str]) -> list[dict[str, Any]]:
        if not field:
            return items
        field_l = field.lower()
        return [
            r
            for r in items
            if (r.get("field_id") or "").lower() == field_l
            or (r.get("field_uuid") or "").lower() == field_l
        ]

    def _fixture_yield(self, start_year: int, end_year: int, field: Optional[str]) -> dict[str, Any]:
        raw = [
            r
            for r in fixtures.FIXTURE_YIELD
            if start_year <= int(r["year"]) <= end_year
        ]
        items = self._filter_field([self.normalize_yield(r) for r in raw], field)
        return {
            "ok": True,
            "status_code": 200,
            "error": None,
            "items": items,
            "total": len(items),
            "raw": {"data": raw, "meta": {"fixture": True}},
            "endpoint": "fixture://yield",
            "dataset": "yield",
            "source_endpoint": "fixture://yield",
            "fixture": True,
        }

    def _fixture_irrigation(self, start_year: int, end_year: int, field: Optional[str]) -> dict[str, Any]:
        raw = [
            r
            for r in fixtures.FIXTURE_IRRIGATION
            if start_year <= int(r["year"]) <= end_year
        ]
        items = self._filter_field([self.normalize_irrigation(r) for r in raw], field)
        return {
            "ok": True,
            "status_code": 200,
            "error": None,
            "items": items,
            "total": len(items),
            "raw": {"data": raw, "meta": {"fixture": True}},
            "endpoint": "fixture://irrigation",
            "dataset": "irrigation",
            "source_endpoint": "fixture://irrigation",
            "fixture": True,
        }

    def _fixture_sensors(self, field: Optional[str], measurement: str) -> dict[str, Any]:
        field_id = field or "65a1b2c3d4e5f67890123401"
        raw = fixtures.fixture_sensors(field_id=field_id, measurement=measurement)
        items = [self.normalize_sensor(r, measurement=measurement) for r in raw]
        return {
            "ok": True,
            "status_code": 200,
            "error": None,
            "items": items,
            "total": len(items),
            "raw": raw,
            "endpoint": "fixture://sensors",
            "dataset": "sensors",
            "source_endpoint": "fixture://sensors",
            "measurement": measurement,
            "fixture": True,
        }

    async def get_crop_yield(
        self,
        page: int = 1,
        page_size: int = 200,
        start_year: int = 2020,
        end_year: int = 2025,
        db_project: Optional[str] = None,
        field: Optional[str] = None,
    ) -> dict[str, Any]:
        params = self._pagination_params(page, page_size, start_year, end_year, db_project)
        result = await self._request("yield", self.yield_url, self.yield_token, params)
        if not result.get("ok") and FIXTURE_FALLBACK:
            return self._fixture_yield(start_year, end_year, field)
        items = [self.normalize_yield(r) for r in result["items"] if isinstance(r, dict)]
        items = self._filter_field(items, field)
        return {
            **result,
            "items": items,
            "dataset": "yield",
            "source_endpoint": self.yield_url,
            "fixture": False,
        }

    async def get_irrigation_data(
        self,
        page: int = 1,
        page_size: int = 200,
        start_year: int = 2020,
        end_year: int = 2025,
        db_project: Optional[str] = None,
        field: Optional[str] = None,
    ) -> dict[str, Any]:
        params = self._pagination_params(page, page_size, start_year, end_year, db_project)
        result = await self._request("irrigation", self.irrigation_url, self.irrigation_token, params)
        if not result.get("ok") and FIXTURE_FALLBACK:
            return self._fixture_irrigation(start_year, end_year, field)
        items = [self.normalize_irrigation(r) for r in result["items"] if isinstance(r, dict)]
        items = self._filter_field(items, field)
        return {
            **result,
            "items": items,
            "dataset": "irrigation",
            "source_endpoint": self.irrigation_url,
            "fixture": False,
        }

    async def get_sensor_readings(
        self,
        page: int = 1,
        page_size: int = 200,
        prefecture: Optional[str] = None,
        field: Optional[str] = None,
        from_time: Optional[str] = None,
        to_time: Optional[str] = None,
        measurement: str = "WATERMARK",
    ) -> dict[str, Any]:
        """Fetch soil/weather sensors.

        Supports:
        1) DS2 dataplane prefecture timeseries (``/api/public`` + sensors token)
        2) Direct list connector (page/pageSize/prefecture/field/fromTime/toTime)
        3) AgroNIT field nodehistory timeseries when SENSORS_ENDPOINT_URL ends with /fields
        """
        url = self.sensors_url.rstrip("/")
        mode = (self.schema.get("sensors") or {}).get("mode")

        if _is_dataplane_url(url) or mode == "dataplane_timeseries":
            return await self._get_dataplane_sensors(
                page_size=page_size,
                field=field,
                measurement=measurement,
            )

        # Prefer field-specific nodehistory when a field is provided and URL looks like fields base.
        if field and (mode == "fields_base_plus_nodehistory" or url.endswith("/fields")):
            return await self._get_nodehistory(
                field_id=field,
                from_time=from_time or "2024-06-01T00:00:00Z",
                to_time=to_time or "2024-09-30T23:59:59Z",
                measurement=measurement,
            )

        params = self._pagination_params(page, page_size)
        if prefecture:
            params["prefecture"] = prefecture
        if field:
            params["field"] = field
        if from_time:
            params["fromTime"] = from_time
        if to_time:
            params["toTime"] = to_time

        result = await self._request("sensors", url, self.sensors_token, params)
        if result["ok"]:
            items = [
                self.normalize_sensor(r, measurement=measurement)
                for r in result["items"]
                if isinstance(r, dict)
            ]
            return {
                **result,
                "items": items,
                "dataset": "sensors",
                "source_endpoint": self.sensors_url,
                "fixture": False,
            }

        # Fallback: if we can resolve a field id from yields, fetch nodehistory for WATERMARK/RAINMM.
        if field:
            nh = await self._get_nodehistory(
                field_id=field,
                from_time=from_time or "2024-06-01T00:00:00Z",
                to_time=to_time or "2024-09-30T23:59:59Z",
                measurement=measurement,
            )
            if nh.get("ok") and nh.get("items"):
                return {**nh, "fixture": False}
            if FIXTURE_FALLBACK:
                return self._fixture_sensors(field, measurement)
            return {**nh, "fixture": False}

        if FIXTURE_FALLBACK:
            return self._fixture_sensors(field, measurement)

        return {
            **result,
            "items": [],
            "dataset": "sensors",
            "source_endpoint": self.sensors_url,
            "fixture": False,
        }

    async def _get_dataplane_sensors(
        self,
        page_size: int = 500,
        field: Optional[str] = None,
        measurement: str = "WATERMARK",
    ) -> dict[str, Any]:
        """Pull dataplane soil/weather timeseries with safe query params only."""
        url = self.sensors_url.rstrip("/") or DATAPLANE_PUBLIC
        page_limit = max(50, min(int(page_size or 500), 1000))
        field_l = (field or "").lower().strip() or None

        collected: list[dict[str, Any]] = []
        offset = 0
        last_result: dict[str, Any] = {
            "ok": False,
            "status_code": None,
            "error": "no sensor pages fetched",
            "items": [],
            "total": 0,
            "endpoint": url,
        }
        # Daily buckets (~2k rows fleet-wide) keep charts populated without 37k hourly rows.
        max_pages = 8
        for _ in range(max_pages):
            params = {
                "limit": page_limit,
                "offset": offset,
                "interval": "1d",
                "measurements": SENSOR_SAFE_MEASUREMENTS,
            }
            result = await self._request(
                f"sensors_dataplane_{offset}",
                url,
                self.sensors_token,
                params,
            )
            last_result = result
            if not result.get("ok"):
                break
            batch = [r for r in (result.get("items") or []) if isinstance(r, dict)]
            if not batch:
                break
            collected.extend(batch)
            meta = result.get("meta") or {}
            next_offset = meta.get("nextOffset")
            total = _as_int(meta.get("total"))
            if next_offset is None:
                returned = _as_int(meta.get("returned")) or len(batch)
                if returned < page_limit:
                    break
                offset = offset + returned
            else:
                if next_offset == offset:
                    break
                offset = int(next_offset)
            if total is not None and len(collected) >= total:
                break

        if not collected and FIXTURE_FALLBACK:
            return self._fixture_sensors(field, measurement)

        items = [self.normalize_sensor(r, measurement=measurement) for r in collected]
        if field_l:
            filtered = [
                r
                for r in items
                if (r.get("field_id") or "").lower() == field_l
            ]
            # If the selected field has no timeseries in-range, aggregate fleet mean
            # so the Analytics chart is never blank.
            if filtered:
                items = filtered
                aggregated = False
            else:
                items = self._aggregate_sensor_by_timestamp(items)
                aggregated = True
        else:
            items = self._aggregate_sensor_by_timestamp(items)
            aggregated = True

        return {
            **last_result,
            "ok": bool(items) or bool(last_result.get("ok")),
            "items": items,
            "total": last_result.get("total") if not field_l else len(items),
            "dataset": "sensors",
            "source_endpoint": self.sensors_url,
            "measurement": measurement,
            "fixture": False,
            "aggregated": aggregated,
            "mode": "dataplane_timeseries",
        }

    def _aggregate_sensor_by_timestamp(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Mean moisture/rain/temps across fields for each timestamp bucket."""
        buckets: dict[str, dict[str, list[float]]] = defaultdict(
            lambda: {"moisture": [], "rain": [], "soil_temp": [], "air_temp": [], "humidity": []}
        )
        for row in items:
            ts = row.get("timestamp")
            if not ts:
                continue
            key = str(ts)
            if row.get("soil_moisture") is not None:
                buckets[key]["moisture"].append(float(row["soil_moisture"]))
            if row.get("rain_mm") is not None:
                buckets[key]["rain"].append(float(row["rain_mm"]))
            if row.get("soil_temp") is not None:
                buckets[key]["soil_temp"].append(float(row["soil_temp"]))
            if row.get("air_temp") is not None:
                buckets[key]["air_temp"].append(float(row["air_temp"]))
            if row.get("humidity") is not None:
                buckets[key]["humidity"].append(float(row["humidity"]))

        def _mean(vals: list[float]) -> Optional[float]:
            return round(sum(vals) / len(vals), 4) if vals else None

        out: list[dict[str, Any]] = []
        for ts in sorted(buckets.keys()):
            b = buckets[ts]
            moisture = _mean(b["moisture"])
            rain = _mean(b["rain"])
            out.append(
                {
                    "field_id": None,
                    "timestamp": ts,
                    "measurement": "AGGREGATE",
                    "value": moisture,
                    "soil_moisture": moisture,
                    "soil_temp": _mean(b["soil_temp"]),
                    "air_temp": _mean(b["air_temp"]),
                    "rain_mm": rain,
                    "humidity": _mean(b["humidity"]),
                    "measurements": None,
                    "prefecture": None,
                    "raw": {"aggregated": True, "timestamp": ts},
                }
            )
        return out

    async def _get_nodehistory(
        self,
        field_id: str,
        from_time: str,
        to_time: str,
        measurement: str = "WATERMARK",
    ) -> dict[str, Any]:
        base = self.sensors_url.rstrip("/")
        if base.endswith("/fields"):
            url = f"{base}/{field_id}/nodehistory/timeseries"
        else:
            # Derive AgroNIT host if sensors URL is a list endpoint elsewhere.
            parsed = urlparse(base)
            url = f"{parsed.scheme}://{parsed.netloc}/fields/{field_id}/nodehistory/timeseries"

        params = {
            "start": from_time,
            "end": to_time,
            "measurement": measurement,
            "interval": "1d",
        }
        result = await self._request(
            f"sensors_nodehistory_{measurement}",
            url,
            self.sensors_token,
            params,
        )
        items = []
        for row in result["items"]:
            if isinstance(row, dict):
                enriched = {**row, "fieldId": field_id, "measurement": measurement}
                items.append(self.normalize_sensor(enriched, measurement=measurement))
            else:
                continue
        # If unwrap failed because payload is already a list of {timestamp,value}, items set above.
        if not items and isinstance(result.get("raw"), list):
            for row in result["raw"]:
                if isinstance(row, dict):
                    enriched = {**row, "fieldId": field_id, "measurement": measurement}
                    items.append(self.normalize_sensor(enriched, measurement=measurement))

        return {
            **result,
            "ok": result.get("ok", False) or bool(items),
            "items": items,
            "dataset": "sensors",
            "source_endpoint": url,
            "measurement": measurement,
        }

    async def get_health_status(self) -> dict[str, Any]:
        statuses = {}
        for name in ("yield", "irrigation", "sensors"):
            entry = self.schema.get(name) or {}
            statuses[name] = {
                "status": entry.get("status"),
                "error": entry.get("error"),
                "status_code": entry.get("status_code"),
                "endpoint": entry.get("endpoint"),
                "keys_found": len(entry.get("keys") or []),
            }
        live = all(v.get("status") == "ok" for v in statuses.values())
        partial = any(v.get("status") == "ok" for v in statuses.values())
        using_fixtures = FIXTURE_FALLBACK and not live
        if live:
            overall = "live"
        elif using_fixtures:
            overall = "fixture"
        elif partial:
            overall = "partial"
        else:
            overall = "down"
        return {
            "live": live,
            "partial": partial and not live,
            "fixture_fallback": using_fixtures,
            "overall": overall,
            "connectors": statuses,
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    async def get_schema_debug(self) -> dict[str, Any]:
        # Refresh lightly from cache/schema; force re-inspect if all unknown/error.
        if all((self.schema.get(k) or {}).get("status") in (None, "unknown", "error") for k in self.schema):
            await self.inspect_all_schemas()
        return {
            "schema": self.schema,
            "expected_agronit_keys": {
                "yield": [
                    "fieldId",
                    "fieldUuid",
                    "year",
                    "dbProject",
                    "crop",
                    "normalizedCrop",
                    "areaStremma",
                    "yieldKgPerStremma",
                    "yieldKg",
                ],
                "irrigation": [
                    "fieldId",
                    "fieldUuid",
                    "year",
                    "crop",
                    "normalizedCrop",
                    "areaStremma",
                    "seasonalTotals.volumeM3",
                    "seasonalTotals.rainMm",
                    "events[].date",
                    "events[].volumeM3",
                ],
                "sensors": [
                    "timestamp",
                    "value",
                    "measurement",
                    "fieldId",
                    "WATERMARK",
                    "SOILTEMP",
                    "AIRTEMP",
                    "RAINMM",
                ],
            },
            "auth_note": (
                "Authorization uses the exact token from .env (no Bearer prefix). "
                "Marketplace JWTs must call the DigiAgro dataplane "
                f"({DATAPLANE_PUBLIC}); legacy https://ds2.agronit.gr/... is rewritten automatically."
            ),
            "resolved_endpoints": {
                "yield": self.yield_url,
                "irrigation": self.irrigation_url,
                "sensors": self.sensors_url,
            },
            "health": await self.get_health_status(),
        }


ds2_client = DS2Client()
