"""
Config betöltés: settings.json + env vars + subjects.json.

Az env változók felülírják a settings.json értékeit. A titkok (jelszavak,
Google credentials) KIZÁRÓLAG env-ből/secret fájlból érkeznek.
"""

import json
import os
import re
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# Projekt gyökér (src/ szülője)
_PROJECT_ROOT = Path(__file__).parent.parent

# Lokális futáshoz: projekt melletti .env betöltése ha létezik.
# override=False: ne írja felül a már exportált env változókat.
load_dotenv(_PROJECT_ROOT / ".env", override=False)


def _resolve_env(value: Any) -> Any:
    """Rekurzívan feloldja a ${VAR:-default} minta referenciákat JSON értékekben."""
    if isinstance(value, str):
        pattern = re.compile(r"\$\{([^}:]+)(?::-([^}]*))?\}")

        def replace(m: re.Match) -> str:
            var, default = m.group(1), m.group(2) or ""
            return os.environ.get(var, default)

        resolved = pattern.sub(replace, value)
        if resolved.lower() == "true":
            return True
        if resolved.lower() == "false":
            return False
        try:
            return int(resolved)
        except ValueError:
            pass
        return resolved
    if isinstance(value, dict):
        return {k: _resolve_env(v) for k, v in value.items() if k != "_comment"}
    if isinstance(value, list):
        return [_resolve_env(v) for v in value]
    return value


def _resolve_path(env_key: str, docker_default: str, local_relative: str) -> str:
    """
    Útvonal feloldása: env → Docker-alapértelmezett → projekt-relatív fallback.
    Lokálisan futva a Docker-beli /config/ vagy /data/ útvonal nem létezik,
    ezért automatikusan a projekt könyvtárán belüli útvonalra esik vissza.
    """
    configured = os.environ.get(env_key, docker_default)
    if Path(configured).exists():
        return configured
    local_path = _PROJECT_ROOT / local_relative
    if local_path.exists():
        return str(local_path)
    # Visszaadjuk a konfigurált értéket — a hívó kapja a hibát
    return configured


def load_settings(path: str | None = None) -> dict:
    settings_path = path or _resolve_path(
        "SETTINGS_PATH", "/config/settings.json", "config/settings.json"
    )
    with open(settings_path, encoding="utf-8") as f:
        raw = json.load(f)
    cfg = _resolve_env(raw)

    # Lokálisan futva az adat-könyvtárat a projekt mellé tesszük
    if not Path("/data").exists():
        local_data = str(_PROJECT_ROOT / "data")
        os.makedirs(local_data, exist_ok=True)
        for key in ("storage_state", "storage_state_2", "state_json"):
            val = cfg.get("paths", {}).get(key, "")
            if val.startswith("/data/"):
                cfg["paths"][key] = local_data + val[len("/data"):]

    return cfg


def load_subjects(path: str | None = None) -> list[dict]:
    cfg = load_settings()
    raw_path = path or cfg["paths"]["subjects_config"]
    subjects_path = raw_path if Path(raw_path).exists() else str(
        _PROJECT_ROOT / "config" / Path(raw_path).name
    )
    with open(subjects_path, encoding="utf-8") as f:
        subjects = json.load(f)
    result = []
    for s in subjects:
        if "_comment" in s and len(s) == 1:
            continue
        missing = [f for f in ("id", "name", "language") if f not in s]
        if missing:
            raise ValueError(
                f"Tárgy-konfig hibás — hiányzó mezők {missing}: {s.get('name', s)}"
            )
        lang = s["language"].strip().lower()
        if lang not in ("hu", "en"):
            raise ValueError(
                f"Ismeretlen nyelv '{lang}' a '{s['name']}' tárgynál. "
                "Csak 'hu' vagy 'en' elfogadott."
            )
        result.append({**s, "language": lang})
    return result


def get_secret(env_key: str, description: str = "") -> str:
    """Titok beolvasása env-ből. Ha hiányzik, értelmes hibaüzenettel crashel."""
    value = os.environ.get(env_key, "").strip()
    if not value:
        label = description or env_key
        raise RuntimeError(
            f"Kötelező titok hiányzik: {env_key} ({label}). "
            "Állítsd be az env fájlban vagy a konténer secretjeiben."
        )
    return value


def resolve_secret_path(env_key: str, filename: str) -> str:
    """
    Secret fájl útvonalának feloldása.
    Docker: /secrets/<filename>  (ha a /secrets könyvtár létezik)
    Lokális: <projekt_gyökér>/secrets/<filename>
    """
    configured = os.environ.get(env_key, "").strip()

    # Ha env be van állítva és a fájl létezik → az igaz
    if configured and Path(configured).exists():
        return configured

    # Ha env be van állítva és nem Docker-only útvonal → azt fogja létrehozni
    if configured and not configured.startswith("/secrets/"):
        return configured

    # Lokális projekt secrets könyvtár (létezik a mappa → oda mentünk)
    local_path = _PROJECT_ROOT / "secrets" / filename
    if local_path.parent.exists():
        return str(local_path)

    # Docker: /secrets könyvtár létezik
    if Path("/secrets").exists():
        return f"/secrets/{filename}"

    # Fallback: projekt secrets mappa (létrehozzuk ha kell)
    local_path.parent.mkdir(parents=True, exist_ok=True)
    return str(local_path)
