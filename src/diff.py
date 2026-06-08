"""JSON állapot-diff: új ZH-kiírások detektálása."""

from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)


def load_state(path: str) -> dict[str, dict]:
    p = Path(path)
    if not p.exists():
        return {}
    with open(p, encoding="utf-8") as f:
        raw = json.load(f)
    # forward-compat: accept the richer {"zhs": [...]} format written by older versions
    if isinstance(raw, dict):
        raw = raw.get("zhs", [])
    return {e["id"]: e for e in raw if "id" in e}


def save_state(path: str, entries: list[dict]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)
    log.debug("Állapot mentve (%d bejegyzés): %s", len(entries), path)


def find_new_entries(current: list[dict], previous: dict[str, dict]) -> list[dict]:
    new_entries = []
    for entry in current:
        entry_id = entry.get("id")
        if not entry_id:
            continue
        if entry_id not in previous:
            log.info("ÚJ ZH-kiírás: %s (%s)", entry.get("title"), entry_id)
            new_entries.append(entry)
    return new_entries


def merge_state(previous: dict[str, dict], current: list[dict]) -> list[dict]:
    merged = {**previous}
    for entry in current:
        if entry.get("id"):
            merged[entry["id"]] = entry
    return list(merged.values())
