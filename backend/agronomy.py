"""Agronomic intelligence: Greek units, WUE, over-irrigation, what-if simulator."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

# Greek land unit
STREMMA_TO_M2 = 1000.0
STREMMA_TO_HA = 0.1  # 1 stremma = 0.1 hectares
DEFAULT_WATER_COST_EUR_PER_M3 = 0.18

# Watermark / soil moisture heuristic: higher resistance => drier soil on many Greek Watermark sensors.
# For percentage-style moisture, treat >= HIGH_MOISTURE_PCT as already wet.
HIGH_MOISTURE_PCT = 70.0
# If rain within this window around an irrigation event, flag as inefficient.
RAIN_WINDOW_HOURS = 24


def kg_per_stremma_to_tons_per_ha(kg_per_stremma: Optional[float]) -> Optional[float]:
    """1 stremma = 0.1 ha → tons/ha = (kg/stremma) / 100."""
    if kg_per_stremma is None:
        return None
    return round(kg_per_stremma / 100.0, 4)


def explain_units() -> dict[str, Any]:
    return {
        "stremma_m2": STREMMA_TO_M2,
        "stremma_ha": STREMMA_TO_HA,
        "note": "1 Greek stremma = 1,000 m² = 0.1 hectares. Yield shown as kg/stremma and tons/ha.",
        "conversion": "tons_per_ha = kg_per_stremma / 100",
        "water_note": "1 mm water over 1 stremma ≈ 1 m³",
        "default_pumping_cost_eur_per_m3": DEFAULT_WATER_COST_EUR_PER_M3,
    }


def compute_wue(
    yield_kg: Optional[float],
    water_m3: Optional[float],
    area_stremma: Optional[float] = None,
    yield_kg_per_stremma: Optional[float] = None,
) -> dict[str, Any]:
    """Water Use Efficiency: kg produced / m³ water, plus m³/stremma."""
    kg = yield_kg
    if kg is None and yield_kg_per_stremma is not None and area_stremma:
        kg = yield_kg_per_stremma * area_stremma

    wue = None
    if kg is not None and water_m3 and water_m3 > 0:
        wue = round(kg / water_m3, 4)

    m3_per_stremma = None
    if water_m3 is not None and area_stremma and area_stremma > 0:
        m3_per_stremma = round(water_m3 / area_stremma, 4)

    return {
        "wue_kg_per_m3": wue,
        "m3_per_stremma": m3_per_stremma,
        "yield_kg": kg,
        "water_m3": water_m3,
        "area_stremma": area_stremma,
        "yield_kg_per_stremma": yield_kg_per_stremma,
        "yield_tons_per_ha": kg_per_stremma_to_tons_per_ha(yield_kg_per_stremma),
    }


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        dt = None
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
        except ValueError:
            for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y"):
                try:
                    dt = datetime.strptime(text[:10], fmt)
                    break
                except ValueError:
                    continue
        if dt is None:
            return None
    # Normalize to UTC-aware so sensor (Z) and irrigation (date-only) compare safely.
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def detect_over_irrigation(
    irrigation_seasons: list[dict[str, Any]],
    sensor_readings: list[dict[str, Any]],
    water_cost_eur_per_m3: float = DEFAULT_WATER_COST_EUR_PER_M3,
) -> dict[str, Any]:
    """Cross-correlate irrigation events with soil moisture / rain sensors.

    Flags:
    - irrigating when soil moisture already high
    - irrigating close to significant rainfall
    """
    moisture_points: list[tuple[datetime, float]] = []
    rain_points: list[tuple[datetime, float]] = []

    for row in sensor_readings:
        ts = _parse_dt(row.get("timestamp"))
        if not ts:
            continue
        if row.get("soil_moisture") is not None:
            moisture_points.append((ts, float(row["soil_moisture"])))
        if row.get("rain_mm") is not None:
            rain_points.append((ts, float(row["rain_mm"])))
        # measurement-specific fallbacks
        if row.get("measurement") == "WATERMARK" and row.get("value") is not None:
            moisture_points.append((ts, float(row["value"])))
        if row.get("measurement") == "RAINMM" and row.get("value") is not None:
            rain_points.append((ts, float(row["value"])))

    moisture_points.sort(key=lambda x: x[0])
    rain_points.sort(key=lambda x: x[0])

    flags: list[dict[str, Any]] = []
    savings_m3 = 0.0

    for season in irrigation_seasons:
        for event in season.get("events") or []:
            ev_dt = _parse_dt(event.get("date"))
            volume = event.get("volume_m3")
            if ev_dt is None or volume is None or volume <= 0:
                continue

            reasons: list[str] = []
            window_start = ev_dt - timedelta(hours=36)
            # Nearest prior moisture reading within 36h
            prior_m = [
                (ts, val)
                for ts, val in moisture_points
                if window_start <= ts <= ev_dt
            ]
            if prior_m:
                ts_m, val_m = prior_m[-1]
                # Heuristic: if value looks like % moisture (>=0..100) and high → over-irrigation
                if 0 <= val_m <= 100 and val_m >= HIGH_MOISTURE_PCT:
                    reasons.append(
                        f"Soil moisture already high ({val_m:.1f}%) at {ts_m.isoformat()}"
                    )
                # Watermark kΩ-style: low resistance often means wet soil (<20)
                elif val_m < 20 and val_m >= 0:
                    reasons.append(
                        f"Watermark suggests wet soil ({val_m:.1f}) at {ts_m.isoformat()}"
                    )

            nearby_rain = [
                (ts, val)
                for ts, val in rain_points
                if abs((ts - ev_dt).total_seconds()) <= RAIN_WINDOW_HOURS * 3600 and val >= 2.0
            ]
            if nearby_rain:
                ts_r, val_r = max(nearby_rain, key=lambda x: x[1])
                reasons.append(f"Rain {val_r:.1f} mm near irrigation ({ts_r.date().isoformat()})")

            if reasons:
                # Assume ~40% of that event volume was avoidable when flagged.
                avoidable = round(float(volume) * 0.40, 2)
                savings_m3 += avoidable
                flags.append(
                    {
                        "field_id": season.get("field_id") or season.get("field_uuid"),
                        "year": season.get("year"),
                        "date": event.get("date"),
                        "volume_m3": volume,
                        "avoidable_m3": avoidable,
                        "reasons": reasons,
                    }
                )

    # If no sensor correlation possible, estimate conservative 10% seasonal savings on high m3/stremma fields.
    estimated_without_sensors = False
    if not flags and irrigation_seasons:
        estimated_without_sensors = True
        for season in irrigation_seasons:
            vol = season.get("volume_m3")
            area = season.get("area_stremma")
            if vol and area and area > 0 and (vol / area) > 80:
                avoidable = round(float(vol) * 0.10, 2)
                savings_m3 += avoidable
                flags.append(
                    {
                        "field_id": season.get("field_id") or season.get("field_uuid"),
                        "year": season.get("year"),
                        "date": None,
                        "volume_m3": vol,
                        "avoidable_m3": avoidable,
                        "reasons": [
                            "High seasonal allocation (>80 m³/stremma); conservative 10% efficiency opportunity"
                        ],
                    }
                )

    savings_m3 = round(savings_m3, 2)
    savings_eur = round(savings_m3 * water_cost_eur_per_m3, 2)
    return {
        "flags": flags,
        "flag_count": len(flags),
        "estimated_water_savings_m3": savings_m3,
        "estimated_cost_savings_eur": savings_eur,
        "water_cost_eur_per_m3": water_cost_eur_per_m3,
        "estimated_without_sensors": estimated_without_sensors,
    }


def build_field_efficiency_table(
    yields: list[dict[str, Any]],
    irrigations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    irr_index: dict[tuple[str, Optional[int]], dict[str, Any]] = {}
    for row in irrigations:
        key = ((row.get("field_uuid") or row.get("field_id") or "").lower(), row.get("year"))
        irr_index[key] = row

    rows: list[dict[str, Any]] = []
    for y in yields:
        key = ((y.get("field_uuid") or y.get("field_id") or "").lower(), y.get("year"))
        irr = irr_index.get(key)
        water = irr.get("volume_m3") if irr else None
        area = y.get("area_stremma") or (irr.get("area_stremma") if irr else None)
        metrics = compute_wue(
            yield_kg=y.get("yield_kg"),
            water_m3=water,
            area_stremma=area,
            yield_kg_per_stremma=y.get("yield_kg_per_stremma"),
        )
        rows.append(
            {
                "field_id": y.get("field_id"),
                "field_uuid": y.get("field_uuid"),
                "year": y.get("year"),
                "crop": y.get("crop") or (irr.get("crop") if irr else None),
                **metrics,
                "irrigation_events": len(irr.get("events") or []) if irr else 0,
            }
        )
    return rows


def simulate_irrigation_reduction(
    current_water_m3: float,
    reduction_pct: float,
    water_cost_eur_per_m3: float = DEFAULT_WATER_COST_EUR_PER_M3,
    current_wue_kg_per_m3: Optional[float] = None,
    current_yield_kg: Optional[float] = None,
) -> dict[str, Any]:
    """What-if simulator for irrigation reduction.

    Yield impact rule (conservative, documented):
    - reduction <= 15% and WUE is low (< 2 kg/m³) or unknown → ~0% yield impact
    - reduction 15–25% → mild impact ~2–4%
    - reduction > 25% → impact scales up to ~8%
    """
    reduction_pct = max(0.0, min(50.0, float(reduction_pct)))
    cost = max(0.0, float(water_cost_eur_per_m3))
    water = max(0.0, float(current_water_m3))

    water_saved = round(water * (reduction_pct / 100.0), 2)
    eur_saved = round(water_saved * cost, 2)
    new_water = round(water - water_saved, 2)

    wue = current_wue_kg_per_m3
    if reduction_pct <= 15 and (wue is None or wue < 2.0):
        yield_impact_pct = 0.0
    elif reduction_pct <= 25:
        yield_impact_pct = 2.0 + (reduction_pct - 15) * 0.2
    else:
        yield_impact_pct = 4.0 + (reduction_pct - 25) * 0.16
    yield_impact_pct = round(min(yield_impact_pct, 8.0), 2)

    new_yield = None
    if current_yield_kg is not None:
        new_yield = round(current_yield_kg * (1 - yield_impact_pct / 100.0), 2)

    new_wue = None
    if current_yield_kg is not None and new_water > 0:
        projected_kg = new_yield if new_yield is not None else current_yield_kg
        new_wue = round(projected_kg / new_water, 4)

    return {
        "reduction_pct": reduction_pct,
        "water_cost_eur_per_m3": cost,
        "current_water_m3": water,
        "water_saved_m3": water_saved,
        "eur_saved": eur_saved,
        "new_water_m3": new_water,
        "estimated_yield_impact_pct": yield_impact_pct,
        "current_yield_kg": current_yield_kg,
        "projected_yield_kg": new_yield,
        "current_wue_kg_per_m3": wue,
        "projected_wue_kg_per_m3": new_wue,
        "assumptions": (
            "Conservative Greek pilot rule: ≤15% cut with low WUE assumed near-zero yield loss; "
            "higher cuts increase estimated yield impact up to 8%."
        ),
    }


def aggregate_kpis(
    yields: list[dict[str, Any]],
    irrigations: list[dict[str, Any]],
    over_irrigation: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    fields = {
        (r.get("field_uuid") or r.get("field_id"))
        for r in yields + irrigations
        if (r.get("field_uuid") or r.get("field_id"))
    }
    yield_vals = [r["yield_kg_per_stremma"] for r in yields if r.get("yield_kg_per_stremma") is not None]
    avg_yield = round(sum(yield_vals) / len(yield_vals), 2) if yield_vals else None
    total_water = round(
        sum(r["volume_m3"] for r in irrigations if r.get("volume_m3") is not None),
        2,
    )
    savings = over_irrigation or {}
    return {
        "active_fields": len(fields),
        "avg_yield_kg_per_stremma": avg_yield,
        "avg_yield_tons_per_ha": kg_per_stremma_to_tons_per_ha(avg_yield),
        "total_irrigation_m3": total_water,
        "estimated_water_savings_m3": savings.get("estimated_water_savings_m3", 0),
        "estimated_cost_savings_eur": savings.get("estimated_cost_savings_eur", 0),
        "units": explain_units(),
    }


def build_sensor_chart_series(sensor_readings: list[dict[str, Any]]) -> dict[str, Any]:
    """Align moisture + rain arrays for the Analytics chart (never omit timestamps)."""
    rows = sorted(
        (r for r in sensor_readings if r.get("timestamp")),
        key=lambda r: str(r.get("timestamp")),
    )
    timestamps: list[Any] = []
    moisture: list[Optional[float]] = []
    rain: list[Optional[float]] = []
    air_temp: list[Optional[float]] = []
    rain_points: list[dict[str, Any]] = []
    air_temp_points: list[dict[str, Any]] = []

    for row in rows:
        ts = row.get("timestamp")
        m = row.get("soil_moisture")
        if m is None and row.get("measurement") == "WATERMARK":
            m = row.get("value")
        r = row.get("rain_mm")
        if r is None and row.get("measurement") == "RAINMM":
            r = row.get("value")
        a = row.get("air_temp")
        if a is None and row.get("measurement") == "AIRTEMP":
            a = row.get("value")

        # Skip empty shells that carry no chartable signal.
        if m is None and r is None and a is None:
            continue

        timestamps.append(ts)
        moisture.append(m)
        rain.append(r)
        air_temp.append(a)
        if r is not None:
            rain_points.append({"t": ts, "v": r})
        if a is not None:
            air_temp_points.append({"t": ts, "v": a})

    return {
        "timestamps": timestamps,
        "moisture": moisture,
        "rain": rain,
        "air_temp": air_temp,
        "rain_points": rain_points,
        "air_temp_points": air_temp_points,
        "point_count": len(timestamps),
    }


def analytics_series(
    yields: list[dict[str, Any]],
    irrigations: list[dict[str, Any]],
    field: Optional[str] = None,
    year: Optional[int] = None,
) -> dict[str, Any]:
    def match(row: dict[str, Any]) -> bool:
        if field:
            fl = field.lower()
            ids = {(row.get("field_id") or "").lower(), (row.get("field_uuid") or "").lower()}
            if fl not in ids:
                return False
        if year is not None and row.get("year") != year:
            return False
        return True

    y_rows = [r for r in yields if match(r)]
    i_rows = [r for r in irrigations if match(r)]

    by_year: dict[int, dict[str, Any]] = defaultdict(lambda: {"yield_kg_per_stremma": None, "m3_per_stremma": None})
    for r in y_rows:
        if r.get("year") is None:
            continue
        by_year[int(r["year"])]["yield_kg_per_stremma"] = r.get("yield_kg_per_stremma")
        by_year[int(r["year"])]["crop"] = r.get("crop")
    for r in i_rows:
        if r.get("year") is None:
            continue
        area = r.get("area_stremma")
        vol = r.get("volume_m3")
        m3s = round(vol / area, 2) if vol is not None and area else None
        by_year[int(r["year"])]["m3_per_stremma"] = m3s
        by_year[int(r["year"])]["volume_m3"] = vol

    years = sorted(by_year.keys())
    return {
        "years": years,
        "yield_kg_per_stremma": [by_year[y].get("yield_kg_per_stremma") for y in years],
        "irrigation_m3_per_stremma": [by_year[y].get("m3_per_stremma") for y in years],
        "volume_m3": [by_year[y].get("volume_m3") for y in years],
        "field": field,
        "year_filter": year,
        "yield_records": y_rows,
        "irrigation_records": i_rows,
    }
