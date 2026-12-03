"""Demo fixtures matching AgroNIT OpenAPI shapes.

Used only when live DS2 connectors return auth/network errors and
DS2_FIXTURE_FALLBACK is enabled (default: true).
Clearly marked so the UI/agent never present fixtures as live DS2 facts
without disclosure.
"""

from __future__ import annotations

FIXTURE_YIELD = [
    {
        "fieldId": "65a1b2c3d4e5f67890123401",
        "fieldUuid": "PL10.1",
        "year": y,
        "dbProject": "palaiopanagia_db",
        "crop": "ΕΛΙΕΣ",
        "normalizedCrop": "olive",
        "varieties": ["Χονδρολιά"],
        "product": "olive_fruit",
        "areaStremma": 12.5,
        "areaSource": "recorded",
        "polygonAreaStremma": 12.4,
        "areaDiscrepancy": False,
        "yieldKgPerStremma": round(280 + (y - 2020) * 8 + (3 if y % 2 == 0 else -12), 2),
        "yieldKg": None,
        "datasetVersion": "field-yield-v1",
    }
    for y in range(2020, 2026)
] + [
    {
        "fieldId": "65a1b2c3d4e5f67890123402",
        "fieldUuid": "PL07.3",
        "year": y,
        "dbProject": "palaiopanagia_db",
        "crop": "ΑΜΠΕΛΙ",
        "normalizedCrop": "grape",
        "varieties": ["Ασύρτικο"],
        "product": "wine_grapes",
        "areaStremma": 8.0,
        "areaSource": "recorded",
        "polygonAreaStremma": 8.1,
        "areaDiscrepancy": False,
        "yieldKgPerStremma": round(920 + (y - 2020) * 15, 2),
        "yieldKg": None,
        "datasetVersion": "field-yield-v1",
    }
    for y in range(2020, 2026)
]

for row in FIXTURE_YIELD:
    row["yieldKg"] = round(row["yieldKgPerStremma"] * row["areaStremma"], 2)


def _season(field_id: str, field_uuid: str, crop: str, norm: str, year: int, area: float, volume: float):
    n_events = 6 if norm == "olive" else 9
    per = round(volume / n_events, 2)
    events = []
    month0 = 4
    for i in range(n_events):
        day = 5 + i * 12
        month = month0 + (day - 1) // 28
        d = ((day - 1) % 28) + 1
        events.append(
            {
                "eventIndex": i + 1,
                "date": f"{year}-{month:02d}-{d:02d}",
                "volumeM3": per if i < n_events - 1 else round(volume - per * (n_events - 1), 2),
            }
        )
    return {
        "datasetVersion": "field-irrigation-v2",
        "fieldId": field_id,
        "fieldUuid": field_uuid,
        "dbProject": "palaiopanagia_db",
        "crop": crop,
        "normalizedCrop": norm,
        "year": year,
        "seasonStart": f"{year}-04-01",
        "seasonEnd": f"{year}-09-30",
        "areaStremma": area,
        "areaSource": "recorded",
        "targetEventCount": n_events,
        "efficiency": 0.9,
        "status": "complete",
        "reason": None,
        "seasonalTotals": {
            "et0Mm": 620.0,
            "etcMm": 480.0,
            "rainMm": 95.0 if year != 2024 else 40.0,
            "effectiveRainMm": 70.0 if year != 2024 else 28.0,
            "volumeM3": volume,
        },
        "events": events,
    }


FIXTURE_IRRIGATION = [
    _season("65a1b2c3d4e5f67890123401", "PL10.1", "ΕΛΙΕΣ", "olive", y, 12.5, round(900 + (y - 2020) * 40, 2))
    for y in range(2020, 2026)
] + [
    _season("65a1b2c3d4e5f67890123402", "PL07.3", "ΑΜΠΕΛΙ", "grape", y, 8.0, round(1100 + (y - 2020) * 55, 2))
    for y in range(2020, 2026)
]


def fixture_sensors(field_id: str = "65a1b2c3d4e5f67890123401", measurement: str = "WATERMARK"):
    rows = []
    # July 2024 daily series — wet soil early, then dry; rain mid-month overlapping irrigation window
    for day in range(1, 32):
        ts = f"2024-07-{day:02d}T10:00:00Z"
        if measurement == "WATERMARK":
            # low = wet on watermark resistance heuristic
            val = 12 + day * 1.8
            if 14 <= day <= 16:
                val = 8  # very wet after rain
        elif measurement == "RAINMM":
            val = 18.0 if day in (14, 15) else (3.0 if day == 16 else 0.0)
        elif measurement == "AIRTEMP":
            val = 28 + (day % 5) * 0.7
        elif measurement == "SOILTEMP":
            val = 24 + (day % 4) * 0.5
        else:
            val = 50.0
        rows.append({"timestamp": ts, "value": round(val, 2), "fieldId": field_id, "measurement": measurement})
    return rows


FIXTURE_SCHEMA_KEYS = {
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
        "areaStremma",
        "seasonalTotals",
        "events",
        "seasonalTotals.volumeM3",
        "events[].date",
        "events[].volumeM3",
    ],
    "sensors": ["timestamp", "value", "fieldId", "measurement"],
}
