"""Conversational Agronomic Copilot powered by Nan Builders (OpenAI-compatible)."""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Optional

from dotenv import load_dotenv
from openai import AsyncOpenAI

from backend import agronomy
from backend.ds2_client import ds2_client

load_dotenv()
logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are AgroDS2 Copilot, an agronomic assistant for the Greek Precision Agriculture pilot (UTH DigiAgro / CROWN AgroScience) in the DS2 Hackathon.

Rules:
1. NEVER invent numeric figures. Every number must come from tool results grounded in live DS2 / AgroNIT records.
2. If tools return empty or errors, say so clearly and suggest checking /api/health.
3. Convert Greek units: 1 stremma = 1,000 m² = 0.1 ha. Show kg/stremma AND tons/ha when discussing yield.
4. Give actionable advice for farmers (e.g. "Irrigate Field PL10.1 with ~12 m³ (~X hours at typical drip)" — only if volumes come from data).
5. LANGUAGE (critical): Reply in the SAME language the farmer used.
   - Greek script or Greek intent → full reply in Ελληνικά (natural farming Greek, not transliteration).
   - English → full reply in English.
   - If UI preference is Greek (el) and the message is short/ambiguous, prefer Ελληνικά.
   - Spanish only if the user writes/asks in Spanish.
   Never mix languages in one answer except for proper nouns / field IDs / units (kg/stremma, m³).
6. Cite sources briefly: which dataset answered (yield / irrigation / sensors) and the endpoint when available.
7. Prefer concise, clear answers with bullet points for recommendations.
8. If tool payloads include "fixture": true or endpoints like fixture://..., disclose clearly that figures are demo fixtures (AgroNIT schema-shaped) because live DS2 auth/EDR is not yet connected — do not present them as live connector facts.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_crop_yield",
            "description": "Fetch Greek crop yield annual records (kg/stremma, total kg) from DS2 yield endpoint.",
            "parameters": {
                "type": "object",
                "properties": {
                    "field": {"type": "string", "description": "Field id or uuid filter"},
                    "start_year": {"type": "integer", "default": 2020},
                    "end_year": {"type": "integer", "default": 2025},
                    "page_size": {"type": "integer", "default": 100},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_irrigation_data",
            "description": "Fetch Greek irrigation seasons and dated events (m³) from DS2 irrigation endpoint.",
            "parameters": {
                "type": "object",
                "properties": {
                    "field": {"type": "string"},
                    "start_year": {"type": "integer", "default": 2020},
                    "end_year": {"type": "integer", "default": 2025},
                    "page_size": {"type": "integer", "default": 100},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_sensor_readings",
            "description": "Fetch soil moisture / weather sensor readings (WATERMARK, SOILTEMP, AIRTEMP, RAINMM).",
            "parameters": {
                "type": "object",
                "properties": {
                    "field": {"type": "string"},
                    "prefecture": {"type": "string"},
                    "from_time": {"type": "string", "description": "ISO UTC start"},
                    "to_time": {"type": "string", "description": "ISO UTC end"},
                    "measurement": {
                        "type": "string",
                        "enum": ["WATERMARK", "SOILTEMP", "AIRTEMP", "RAINMM", "AIRHUMID"],
                        "default": "WATERMARK",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate_field_efficiency",
            "description": "Compute WUE (kg/m³), m³/stremma, over-irrigation flags and estimated savings for fields.",
            "parameters": {
                "type": "object",
                "properties": {
                    "field": {"type": "string"},
                    "start_year": {"type": "integer", "default": 2020},
                    "end_year": {"type": "integer", "default": 2025},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "simulate_irrigation",
            "description": "What-if irrigation reduction simulator: water saved m³, € saved, yield impact.",
            "parameters": {
                "type": "object",
                "properties": {
                    "field": {"type": "string"},
                    "year": {"type": "integer"},
                    "reduction_pct": {"type": "number", "default": 20},
                    "water_cost_eur_per_m3": {"type": "number", "default": 0.18},
                },
            },
        },
    },
]


_GREEK_LATIN_HINTS = re.compile(
    r"\b(stremma|stremmata|nero|ardeusi|arrodefsi|chorafi|elia|elies|"
    r"apodosi|exikonomisi|yperardeusi|kalliergeia)\b",
    re.I,
)
_GREEK_WORDS = re.compile(
    r"\b(ποιο|ποια|πόσο|πόσα|πόση|άρδευση|νερό|στρέμμα|στρέμματα|απόδοση|"
    r"εξοικονόμηση|χωράφι|ελιά|ελιές|υπερ|βροχή|αποδοτικότητα)\b",
    re.I,
)


def detect_language(text: str, preferred: Optional[str] = None) -> str:
    """Detect reply language from message content, with optional UI preference."""
    preferred_norm = (preferred or "").strip().lower()
    if preferred_norm in {"el", "greek", "ell", "ελληνικά"}:
        preferred_norm = "el"
    elif preferred_norm in {"en", "english"}:
        preferred_norm = "en"
    elif preferred_norm in {"es", "spanish", "español"}:
        preferred_norm = "es"
    else:
        preferred_norm = None

    # Strong signals from the message itself always win.
    if re.search(r"[\u0370-\u03FF\u1F00-\u1FFF]", text) or _GREEK_WORDS.search(text):
        return "el"
    if re.search(
        r"\b(hola|gracias|riego|rendimiento|ahorros?|campo|qué|cuánto|agua)\b",
        text,
        re.I,
    ):
        return "es"
    if re.search(
        r"\b(what|which|where|how|why|yield|irrigation|water|field|save|explain)\b",
        text,
        re.I,
    ):
        return "en"
    if _GREEK_LATIN_HINTS.search(text):
        return "el" if preferred_norm != "en" else "en"
    # Ambiguous / short text → honor UI language switch.
    if preferred_norm in {"el", "en", "es"}:
        return preferred_norm
    return "en"


class AgroCopilot:
    def __init__(self) -> None:
        self.base_url = os.getenv("NAN_BASE_URL")
        self.api_key = os.getenv("NAN_API_KEY")
        self.model = os.getenv("NAN_MODEL", "qwen3.8-flash")
        self._client: Optional[AsyncOpenAI] = None

    @property
    def client(self) -> AsyncOpenAI:
        if self._client is None:
            if not self.base_url or not self.api_key:
                raise RuntimeError("NAN_BASE_URL and NAN_API_KEY must be set in .env")
            self._client = AsyncOpenAI(base_url=self.base_url, api_key=self.api_key)
        return self._client

    async def _execute_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        sources: list[dict[str, str]] = []
        try:
            if name == "get_crop_yield":
                result = await ds2_client.get_crop_yield(
                    field=arguments.get("field"),
                    start_year=int(arguments.get("start_year", 2020)),
                    end_year=int(arguments.get("end_year", 2025)),
                    page_size=int(arguments.get("page_size", 100)),
                )
                sources.append({"dataset": "yield", "endpoint": result.get("source_endpoint") or ""})
                compact = [
                    {
                        "field_uuid": r.get("field_uuid"),
                        "field_id": r.get("field_id"),
                        "year": r.get("year"),
                        "crop": r.get("crop"),
                        "yield_kg_per_stremma": r.get("yield_kg_per_stremma"),
                        "yield_tons_per_ha": agronomy.kg_per_stremma_to_tons_per_ha(
                            r.get("yield_kg_per_stremma")
                        ),
                        "yield_kg": r.get("yield_kg"),
                        "area_stremma": r.get("area_stremma"),
                    }
                    for r in result.get("items") or []
                ][:80]
                return {
                    "ok": result.get("ok"),
                    "error": result.get("error"),
                    "count": len(compact),
                    "records": compact,
                    "sources": sources,
                }

            if name == "get_irrigation_data":
                result = await ds2_client.get_irrigation_data(
                    field=arguments.get("field"),
                    start_year=int(arguments.get("start_year", 2020)),
                    end_year=int(arguments.get("end_year", 2025)),
                    page_size=int(arguments.get("page_size", 100)),
                )
                sources.append(
                    {"dataset": "irrigation", "endpoint": result.get("source_endpoint") or ""}
                )
                compact = []
                for r in (result.get("items") or [])[:60]:
                    compact.append(
                        {
                            "field_uuid": r.get("field_uuid"),
                            "field_id": r.get("field_id"),
                            "year": r.get("year"),
                            "crop": r.get("crop"),
                            "volume_m3": r.get("volume_m3"),
                            "area_stremma": r.get("area_stremma"),
                            "m3_per_stremma": (
                                round(r["volume_m3"] / r["area_stremma"], 2)
                                if r.get("volume_m3") and r.get("area_stremma")
                                else None
                            ),
                            "event_count": len(r.get("events") or []),
                            "sample_events": (r.get("events") or [])[:5],
                        }
                    )
                return {
                    "ok": result.get("ok"),
                    "error": result.get("error"),
                    "count": len(compact),
                    "records": compact,
                    "sources": sources,
                }

            if name == "get_sensor_readings":
                result = await ds2_client.get_sensor_readings(
                    field=arguments.get("field"),
                    prefecture=arguments.get("prefecture"),
                    from_time=arguments.get("from_time"),
                    to_time=arguments.get("to_time"),
                    measurement=arguments.get("measurement") or "WATERMARK",
                )
                sources.append(
                    {"dataset": "sensors", "endpoint": result.get("source_endpoint") or ""}
                )
                compact = [
                    {
                        "field_id": r.get("field_id"),
                        "timestamp": r.get("timestamp"),
                        "measurement": r.get("measurement"),
                        "value": r.get("value"),
                        "soil_moisture": r.get("soil_moisture"),
                        "soil_temp": r.get("soil_temp"),
                        "air_temp": r.get("air_temp"),
                        "rain_mm": r.get("rain_mm"),
                    }
                    for r in (result.get("items") or [])[:120]
                ]
                return {
                    "ok": result.get("ok"),
                    "error": result.get("error"),
                    "count": len(compact),
                    "records": compact,
                    "sources": sources,
                }

            if name == "calculate_field_efficiency":
                field = arguments.get("field")
                y = await ds2_client.get_crop_yield(
                    field=field,
                    start_year=int(arguments.get("start_year", 2020)),
                    end_year=int(arguments.get("end_year", 2025)),
                )
                i = await ds2_client.get_irrigation_data(
                    field=field,
                    start_year=int(arguments.get("start_year", 2020)),
                    end_year=int(arguments.get("end_year", 2025)),
                )
                sources.extend(
                    [
                        {"dataset": "yield", "endpoint": y.get("source_endpoint") or ""},
                        {"dataset": "irrigation", "endpoint": i.get("source_endpoint") or ""},
                    ]
                )
                table = agronomy.build_field_efficiency_table(y.get("items") or [], i.get("items") or [])
                sensors = {"items": []}
                if field:
                    sensors = await ds2_client.get_sensor_readings(field=field, measurement="WATERMARK")
                    rain = await ds2_client.get_sensor_readings(field=field, measurement="RAINMM")
                    combined = (sensors.get("items") or []) + (rain.get("items") or [])
                    sources.append(
                        {"dataset": "sensors", "endpoint": sensors.get("source_endpoint") or ""}
                    )
                else:
                    combined = []
                over = agronomy.detect_over_irrigation(i.get("items") or [], combined)
                return {
                    "ok": bool(y.get("ok") or i.get("ok")),
                    "efficiency": table[:80],
                    "over_irrigation": over,
                    "units": agronomy.explain_units(),
                    "sources": sources,
                }

            if name == "simulate_irrigation":
                field = arguments.get("field")
                year = arguments.get("year")
                irr = await ds2_client.get_irrigation_data(field=field)
                yld = await ds2_client.get_crop_yield(field=field)
                sources.extend(
                    [
                        {"dataset": "irrigation", "endpoint": irr.get("source_endpoint") or ""},
                        {"dataset": "yield", "endpoint": yld.get("source_endpoint") or ""},
                    ]
                )
                seasons = irr.get("items") or []
                yields = yld.get("items") or []
                if year is not None:
                    seasons = [s for s in seasons if s.get("year") == int(year)]
                    yields = [s for s in yields if s.get("year") == int(year)]
                water = sum(s.get("volume_m3") or 0 for s in seasons)
                yield_kg = sum(s.get("yield_kg") or 0 for s in yields) or None
                wue = None
                if yield_kg and water:
                    wue = yield_kg / water
                sim = agronomy.simulate_irrigation_reduction(
                    current_water_m3=water,
                    reduction_pct=float(arguments.get("reduction_pct", 20)),
                    water_cost_eur_per_m3=float(
                        arguments.get("water_cost_eur_per_m3", agronomy.DEFAULT_WATER_COST_EUR_PER_M3)
                    ),
                    current_wue_kg_per_m3=wue,
                    current_yield_kg=yield_kg,
                )
                return {"ok": True, "simulation": sim, "sources": sources}

            return {"ok": False, "error": f"Unknown tool: {name}"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("Tool %s failed", name)
            return {"ok": False, "error": str(exc), "sources": sources}

    async def chat(
        self,
        message: str,
        history: Optional[list[dict[str, str]]] = None,
        preferred_language: Optional[str] = None,
    ) -> dict[str, Any]:
        lang = detect_language(message, preferred=preferred_language)
        lang_hint = {
            "el": (
                "RESPONSE LANGUAGE = Greek (Ελληνικά). "
                "Write the entire answer in natural Greek for farmers. "
                "Keep field IDs, units (kg/stremma, m³, t/ha) and numbers as-is."
            ),
            "es": (
                "RESPONSE LANGUAGE = Spanish. "
                "Write the entire answer in Spanish. Keep field IDs and units as-is."
            ),
            "en": (
                "RESPONSE LANGUAGE = English. "
                "Write the entire answer in clear English for farmers/agronomists."
            ),
        }[lang]

        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": SYSTEM_PROMPT
                + "\n"
                + lang_hint
                + f"\nUI language preference: {preferred_language or 'auto'}.",
            },
        ]
        for turn in history or []:
            role = turn.get("role")
            content = turn.get("content")
            if role in {"user", "assistant"} and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": message})

        sources_acc: list[dict[str, str]] = []
        try:
            for _ in range(6):
                response = await self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    tools=TOOLS,
                    tool_choice="auto",
                    temperature=0.2,
                )
                choice = response.choices[0]
                msg = choice.message

                if msg.tool_calls:
                    messages.append(
                        {
                            "role": "assistant",
                            "content": msg.content or "",
                            "tool_calls": [
                                {
                                    "id": tc.id,
                                    "type": "function",
                                    "function": {
                                        "name": tc.function.name,
                                        "arguments": tc.function.arguments,
                                    },
                                }
                                for tc in msg.tool_calls
                            ],
                        }
                    )
                    for tc in msg.tool_calls:
                        try:
                            args = json.loads(tc.function.arguments or "{}")
                        except json.JSONDecodeError:
                            args = {}
                        tool_result = await self._execute_tool(tc.function.name, args)
                        for src in tool_result.get("sources") or []:
                            if src not in sources_acc:
                                sources_acc.append(src)
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": json.dumps(tool_result, ensure_ascii=False, default=str)[
                                    :12000
                                ],
                            }
                        )
                    continue

                answer = (msg.content or "").strip()
                return {
                    "ok": True,
                    "reply": answer,
                    "language": lang,
                    "sources": sources_acc,
                    "model": self.model,
                }

            limit_msg = {
                "el": "Έφτασα το όριο εργαλείων. Δοκιμάστε μια πιο συγκεκριμένη ερώτηση.",
                "es": "Se alcanzó el límite de herramientas. Pruebe una pregunta más concreta.",
                "en": "Tool loop limit reached. Please try a more specific question.",
            }[lang]
            return {
                "ok": False,
                "reply": limit_msg,
                "language": lang,
                "sources": sources_acc,
            }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Copilot chat failed")
            err_msg = {
                "el": f"Σφάλμα Copilot: {exc}",
                "es": f"Error del Copilot: {exc}",
                "en": f"Copilot error: {exc}",
            }[lang]
            return {
                "ok": False,
                "reply": err_msg,
                "language": lang,
                "sources": sources_acc,
                "error": str(exc),
            }


copilot = AgroCopilot()
