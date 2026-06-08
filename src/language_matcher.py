"""
Konzervatív nyelv-egyeztetés ZH idősávokhoz.

FAIL-SAFE: ha a nyelv nem állapítható meg magabiztosan → NEM jelentkezik,
csak emailt küld. Inkább kimarad egy auto-apply, mint rossz nyelvűre kerüljön.
"""

from __future__ import annotations

import datetime
import logging
import re
from dataclasses import dataclass
from enum import Enum

log = logging.getLogger(__name__)


class MatchResult(Enum):
    MATCH = "match"
    MISMATCH = "mismatch"
    UNCERTAIN = "uncertain"


@dataclass
class LanguageAssessment:
    result: MatchResult
    detected_lang: str | None
    required_lang: str
    raw_lang_text: str
    confidence_note: str


# TODO: A tényleges CooSpace-specifikus szövegeket a valós DOM alapján egészítsd ki.
_HU_SIGNALS: list[str] = [
    "magyar", "hu", "hun", "hun.", "m.", "magy", "hungarian", "mag",
]
_EN_SIGNALS: list[str] = [
    "english", "en", "eng", "eng.", "e.", "angl", "angol",
]


def detect_language_from_text(raw_text: str) -> tuple[str | None, str]:
    if not raw_text or not raw_text.strip():
        return None, "Üres language szöveg a DOM-ban"

    normalized = raw_text.strip().lower()
    tokens = set(re.findall(r"[a-záéíóöőúüűa-z]+", normalized))

    hu_hits = tokens & set(_HU_SIGNALS)
    en_hits = tokens & set(_EN_SIGNALS)

    if hu_hits and not en_hits:
        return "hu", f"Magyar jelzések: {hu_hits}"
    if en_hits and not hu_hits:
        return "en", f"Angol jelzések: {en_hits}"
    if hu_hits and en_hits:
        return None, f"Ellentmondó jelzések: hu={hu_hits}, en={en_hits}"

    if re.search(r"\b(HU|HUN)\b", raw_text):
        return "hu", "Nagybetűs HU/HUN alapján"
    if re.search(r"\b(EN|ENG)\b", raw_text):
        return "en", "Nagybetűs EN/ENG alapján"

    return None, f"Nem azonosítható: '{raw_text[:80]}'"


def assess_slot_language(
    required_lang: str,
    slot_raw_lang: str,
    subject_name: str = "",
    slot_datetime: str = "",
) -> LanguageAssessment:
    detected, note = detect_language_from_text(slot_raw_lang)

    if detected is None:
        log.warning(
            "UNCERTAIN nyelv: tárgy='%s', idősáv=%s, raw='%s'. Auto-apply kihagyva.",
            subject_name, slot_datetime, slot_raw_lang[:60],
        )
        return LanguageAssessment(
            result=MatchResult.UNCERTAIN,
            detected_lang=None,
            required_lang=required_lang,
            raw_lang_text=slot_raw_lang,
            confidence_note=f"Nem sikerült azonosítani. {note} (tárgy: '{subject_name}')",
        )

    if detected == required_lang:
        return LanguageAssessment(
            result=MatchResult.MATCH,
            detected_lang=detected,
            required_lang=required_lang,
            raw_lang_text=slot_raw_lang,
            confidence_note=f"Egyező: {note}",
        )

    return LanguageAssessment(
        result=MatchResult.MISMATCH,
        detected_lang=detected,
        required_lang=required_lang,
        raw_lang_text=slot_raw_lang,
        confidence_note=f"Nem egyező: elvárt='{required_lang}', talált='{detected}'. {note}",
    )


def is_late_afternoon(dt_str: str, late_start: int = 14, late_end: int = 20) -> bool:
    try:
        dt = datetime.datetime.fromisoformat(dt_str)
        return late_start <= dt.hour < late_end
    except (ValueError, TypeError):
        log.warning("Nem sikerült parse-olni az időpontot: '%s'", dt_str)
        return False


def select_best_slot(
    timeslots: list[dict],
    required_lang: str,
    subject_name: str,
    late_start: int = 14,
    late_end: int = 20,
) -> tuple[dict | None, LanguageAssessment | None, str]:
    if not timeslots:
        return None, None, "Nincs elérhető idősáv"

    late_slots = [
        s for s in timeslots
        if is_late_afternoon(s.get("datetime", ""), late_start, late_end)
    ]
    if not late_slots:
        return None, None, (
            f"Nincs késő délutáni ({late_start}:00–{late_end}:00) idősáv "
            f"a {len(timeslots)} elérhető közül."
        )

    for slot in late_slots:
        assessment = assess_slot_language(
            required_lang=required_lang,
            slot_raw_lang=slot.get("raw_lang", ""),
            subject_name=subject_name,
            slot_datetime=slot.get("datetime", ""),
        )
        if assessment.result == MatchResult.MATCH:
            return slot, assessment, "OK"
        if assessment.result == MatchResult.UNCERTAIN:
            return None, assessment, assessment.confidence_note

    langs_found = [
        detect_language_from_text(s.get("raw_lang", ""))[0] or "?"
        for s in late_slots
    ]
    return None, None, (
        f"Késő délutáni idősávok találhatók, de egyik sem '{required_lang}' nyelvű. "
        f"Talált nyelvek: {langs_found}"
    )
