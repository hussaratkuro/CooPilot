"""Google Calendar API integráció."""

from __future__ import annotations

import datetime
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .auto_apply import ApplyResult

from .config_loader import resolve_secret_path

log = logging.getLogger(__name__)
SCOPES = ["https://www.googleapis.com/auth/calendar.events"]


def _is_enabled(cfg: dict) -> bool:
    val = os.environ.get("CALENDAR_ENABLED", str(cfg.get("calendar", {}).get("enabled", True)))
    return str(val).lower() not in ("false", "0", "no")


def _get_credentials():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow

    credentials_file = resolve_secret_path("GOOGLE_CREDENTIALS_FILE", "google_credentials.json")
    token_file = resolve_secret_path("GOOGLE_TOKEN_FILE", "google_token.json")

    if not Path(credentials_file).exists():
        raise RuntimeError(
            f"Google credentials fájl nem található: {credentials_file}\n"
            "Mentsd ide: /home/hussar/dev/source/coospace/secrets/google_credentials.json"
        )

    # Service account ág
    try:
        import json as _json
        with open(credentials_file) as f:
            raw = _json.load(f)
        if raw.get("type") == "service_account":
            from google.oauth2 import service_account
            return service_account.Credentials.from_service_account_file(
                credentials_file, scopes=SCOPES
            )
    except Exception:
        pass

    # OAuth user credentials
    creds = None
    if Path(token_file).exists():
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_file, SCOPES)
            creds = flow.run_local_server(port=0)

        Path(token_file).parent.mkdir(parents=True, exist_ok=True)
        with open(token_file, "w") as f:
            f.write(creds.to_json())
        log.info("Google token mentve: %s", token_file)

    return creds


def create_zh_event(cfg: dict, result: "ApplyResult") -> str:
    if not _is_enabled(cfg):
        return "disabled"

    from googleapiclient.discovery import build

    cal_cfg = cfg.get("calendar", {})
    calendar_id = os.environ.get("GOOGLE_CALENDAR_ID", cal_cfg.get("calendar_id", "primary"))
    default_duration = int(
        os.environ.get("ZH_DEFAULT_DURATION_MINUTES", cal_cfg.get("default_duration_minutes", 90))
    )

    slot = result.selected_slot or {}
    dt_str = slot.get("datetime", "")
    room = slot.get("room") or ""

    try:
        start_dt = datetime.datetime.fromisoformat(dt_str)
    except (ValueError, TypeError):
        raise ValueError(f"Nem sikerült parse-olni az időpontot: '{dt_str}'")

    end_dt = start_dt + datetime.timedelta(minutes=default_duration)
    lang_suffix = f" ({result.assessment.required_lang.upper()})" if result.assessment else ""
    event_title = f"{result.subject_name} ZH{lang_suffix}"

    description = "\n".join([
        f"Tárgy: {result.subject_name} ({result.subject_id})",
        f"ZH cím: {result.zh_title}",
        f"Nyelv: {result.assessment.required_lang if result.assessment else '?'}",
        f"Időpont: {dt_str}",
        "Forrás: CooSpace",
        "Felvétel módja: Automatikus (CooSpace ZH-értesítő)",
        "" if room else "Helyszín: Ismeretlen (lásd CooSpace)",
    ])

    event_body = {
        "summary": event_title,
        "location": room,
        "description": description,
        "start": {"dateTime": start_dt.isoformat(), "timeZone": "Europe/Budapest"},
        "end": {"dateTime": end_dt.isoformat(), "timeZone": "Europe/Budapest"},
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "popup", "minutes": 60},
                {"method": "email", "minutes": 1440},
            ],
        },
    }

    creds = _get_credentials()
    service = build("calendar", "v3", credentials=creds, cache_discovery=False)
    created = service.events().insert(calendarId=calendar_id, body=event_body).execute()
    event_link = created.get("htmlLink", "")
    log.info("Naptár-esemény létrehozva: %s (%s)", event_title, event_link)
    return event_link


def run_one_time_oauth(cfg: dict) -> None:
    log.info("Google OAuth egyszeri hitelesítés indítása...")
    _get_credentials()
    log.info("OAuth sikeres. Token elmentve.")
