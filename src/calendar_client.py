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


def _get_credentials(token_env: str, token_filename: str):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow

    credentials_file = resolve_secret_path("GOOGLE_CREDENTIALS_FILE", "google_credentials.json")
    token_file = resolve_secret_path(token_env, token_filename)

    if not Path(credentials_file).exists():
        raise RuntimeError(
            f"Google credentials fájl nem található: {credentials_file}\n"
            "Mentsd ide: secrets/google_credentials.json"
        )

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

    creds = None
    if Path(token_file).exists():
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_file, SCOPES)
            creds = flow.run_local_server(port=8080, open_browser=True)

        Path(token_file).parent.mkdir(parents=True, exist_ok=True)
        with open(token_file, "w") as f:
            f.write(creds.to_json())
        log.info("Google token mentve: %s", token_file)

    return creds


def _calendar_targets(cfg: dict) -> list[tuple[str, str, str]]:
    """
    Visszaadja a (token_env, token_filename, calendar_id) hármasokat.
    Első személy mindig benne van. Második személy ha GOOGLE_TOKEN_FILE_2 be van állítva.
    """
    targets = [(
        "GOOGLE_TOKEN_FILE",
        "google_token.json",
        os.environ.get("GOOGLE_CALENDAR_ID",
                       cfg.get("calendar", {}).get("calendar_id", "primary")),
    )]
    token_2 = os.environ.get("GOOGLE_TOKEN_FILE_2", "").strip()
    if token_2:
        cal_2 = os.environ.get("GOOGLE_CALENDAR_ID_2", "primary")
        targets.append(("GOOGLE_TOKEN_FILE_2", "google_token_2.json", cal_2))
    return targets


def create_zh_event(cfg: dict, result: "ApplyResult") -> str:
    if not _is_enabled(cfg):
        return "disabled"

    from googleapiclient.discovery import build

    cal_cfg = cfg.get("calendar", {})
    default_duration = int(
        os.environ.get("ZH_DEFAULT_DURATION_MINUTES", cal_cfg.get("default_duration_minutes", 90))
    )
    # colorId: 1=lavender 2=sage 3=grape 4=flamingo 5=banana
    #          6=tangerine 7=peacock 8=blueberry 9=basil 10=tomato (piros)
    color_id = str(
        os.environ.get("ZH_CALENDAR_COLOR_ID", cal_cfg.get("color_id", ""))
    ).strip()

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

    description_lines = [
        f"Tárgy: {result.subject_name} ({result.subject_id})",
        f"ZH cím: {result.zh_title}",
        f"Nyelv: {result.assessment.required_lang if result.assessment else '?'}",
        f"Időpont: {dt_str}",
        "Forrás: CooSpace",
        "Felvétel módja: Automatikus (CooPilot)",
    ]
    if not room:
        description_lines.append("Helyszín: Ismeretlen (lásd CooSpace)")

    event_body = {
        "summary": event_title,
        "location": room,
        "description": "\n".join(description_lines),
        "start": {"dateTime": start_dt.isoformat(), "timeZone": "Europe/Budapest"},
        "end": {"dateTime": end_dt.isoformat(), "timeZone": "Europe/Budapest"},
        **({"colorId": color_id} if color_id else {}),
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "popup", "minutes": 1440},  # 1 nap
                {"method": "popup", "minutes": 120},   # 2 óra
                {"method": "popup", "minutes": 60},    # 1 óra
            ],
        },
    }

    targets = _calendar_targets(cfg)
    last_link = ""
    for token_env, token_filename, calendar_id in targets:
        try:
            creds = _get_credentials(token_env, token_filename)
            service = build("calendar", "v3", credentials=creds, cache_discovery=False)
            created = service.events().insert(
                calendarId=calendar_id, body=event_body
            ).execute()
            last_link = created.get("htmlLink", "")
            log.info("Naptár-esemény létrehozva: %s (%s)", event_title, calendar_id)
        except Exception as exc:
            log.error("Naptár-esemény hiba (%s / %s): %s", token_env, calendar_id, exc)
            raise

    return last_link


def run_one_time_oauth(cfg: dict, second: bool = False) -> None:
    if second:
        log.info("Google OAuth — második személy (token_2)...")
        _get_credentials("GOOGLE_TOKEN_FILE_2", "google_token_2.json")
        log.info("OAuth sikeres. Token elmentve (google_token_2.json).")
    else:
        log.info("Google OAuth egyszeri hitelesítés indítása...")
        _get_credentials("GOOGLE_TOKEN_FILE", "google_token.json")
        log.info("OAuth sikeres. Token elmentve.")
