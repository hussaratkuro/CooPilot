"""Fő belépési pont: polling loop."""

from __future__ import annotations

import argparse
import asyncio
import datetime
import logging
import logging.handlers
import os
import sys
from pathlib import Path

from playwright.async_api import async_playwright

from .auto_apply import ApplyStatus, attempt_apply
from .calendar_client import create_zh_event, run_one_time_oauth
from .config_loader import load_settings, load_subjects
from .diff import find_new_entries, load_state, merge_state, save_state
from .login import check_session_valid, warmup_session
from .notifier import (
    notify_apply_result,
    notify_calendar_error,
    notify_new_zh,
    notify_session_expired,
)
from .scraper import ScraperError, SessionExpiredError, scrape_zh_listings

log = logging.getLogger(__name__)
WARMUP_EVERY_N_CYCLES = 12


async def poll_once(cfg: dict, subjects: list[dict]) -> None:
    state_path = cfg["paths"]["state_json"]
    storage_state_path = cfg["paths"]["storage_state"]

    if not Path(storage_state_path).exists():
        log.error("Nincs storage_state (%s). Futtasd: python -m src.login", storage_state_path)
        try:
            notify_session_expired(cfg)
        except Exception:
            pass
        return

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(storage_state=storage_state_path)

        try:
            session_ok = await check_session_valid(cfg)
            if not session_ok:
                log.warning("Session lejárt")
                notify_session_expired(cfg)
                return

            try:
                cfg["_subjects"] = subjects
                current_entries = await scrape_zh_listings(context, cfg)
            except SessionExpiredError:
                notify_session_expired(cfg)
                return
            except ScraperError as exc:
                log.error("Scraper hiba: %s", exc)
                return

            previous_state = load_state(state_path)
            new_entries = find_new_entries(current_entries, previous_state)

            subjects_by_course_id = {s.get("coospace_course_id", ""): s for s in subjects}
            subjects_by_id = {s["id"]: s for s in subjects}

            for entry in new_entries:
                log.info("Új ZH: %s", entry.get("title"))

                try:
                    notify_new_zh(cfg, entry)
                except Exception as exc:
                    log.error("Értesítő email hiba: %s", exc)

                course_id = entry.get("subject_id", "")
                subject_cfg = (
                    subjects_by_course_id.get(course_id)
                    or subjects_by_id.get(course_id)
                )
                if not subject_cfg:
                    log.warning("Nem találom a tárgy-konfigot (subject_id=%s)", course_id)
                    continue

                result = await attempt_apply(
                    context=context,
                    zh_entry=entry,
                    subject_cfg=subject_cfg,
                    cfg=cfg,
                )

                if result.status == ApplyStatus.SUCCESS:
                    calendar_enabled = str(
                        os.environ.get("CALENDAR_ENABLED",
                                       cfg.get("calendar", {}).get("enabled", True))
                    ).lower() not in ("false", "0", "no")

                    if calendar_enabled:
                        try:
                            create_zh_event(cfg, result)
                            result.calendar_status = "created"
                        except Exception as cal_exc:
                            log.error("Naptár-hiba: %s", cal_exc)
                            result.calendar_status = "failed"
                            try:
                                notify_calendar_error(cfg, result, str(cal_exc))
                            except Exception:
                                pass
                    else:
                        result.calendar_status = "disabled"

                try:
                    notify_apply_result(cfg, result)
                except Exception as exc:
                    log.error("Eredmény email hiba: %s", exc)

            updated = merge_state(previous_state, current_entries)
            save_state(state_path, updated)

        finally:
            await browser.close()


async def run_loop(cfg: dict, subjects: list[dict]) -> None:
    interval = int(os.environ.get("POLL_INTERVAL_SECONDS", cfg["polling"]["interval_seconds"]))
    log.info("Polling indul, intervallum: %d mp", interval)
    cycle = 0

    while True:
        t0 = asyncio.get_event_loop().time()
        try:
            log.info("--- Polling ciklus #%d ---", cycle)
            await poll_once(cfg, subjects)
        except KeyboardInterrupt:
            log.info("Leállítva")
            break
        except Exception as exc:
            log.exception("Váratlan hiba: %s", exc)

        reauth = cfg.get("reauth", {})
        if reauth.get("mode_a_enabled") and cycle % WARMUP_EVERY_N_CYCLES == 0 and cycle > 0:
            try:
                await warmup_session(cfg)
            except Exception as exc:
                log.warning("Warmup hiba: %s", exc)

        cycle += 1
        elapsed = asyncio.get_event_loop().time() - t0
        sleep_for = max(0, interval - elapsed)
        log.debug("Következő pollolás %.0f mp múlva", sleep_for)
        await asyncio.sleep(sleep_for)


class _DailyFileHandler(logging.Handler):
    """Napi rotáló fájl-handler: logs/YYYY/mm/dd_coospace.log"""

    def __init__(self, base_dir: Path):
        super().__init__()
        self._base = base_dir
        self._current_date: datetime.date | None = None
        self._fh: logging.FileHandler | None = None

    def _ensure_handler(self) -> logging.FileHandler:
        today = datetime.date.today()
        if today != self._current_date:
            if self._fh:
                self._fh.close()
            log_dir = self._base / str(today.year) / f"{today.month:02d}"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = log_dir / f"{today.day:02d}_coospace.log"
            self._fh = logging.FileHandler(log_file, encoding="utf-8")
            self._fh.setFormatter(self.formatter)
            self._current_date = today
        return self._fh

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._ensure_handler().emit(record)
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        if self._fh:
            self._fh.close()
        super().close()


def _setup_logging(log_base: Path) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-8s %(name)s  %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)

    file_handler = _DailyFileHandler(log_base)
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="CooSpace ZH-értesítő")
    parser.add_argument("--once", action="store_true", help="Egyszeri futás")
    parser.add_argument("--google-auth", action="store_true", help="Google OAuth setup")
    args = parser.parse_args()

    cfg = load_settings()

    log_base_str = os.environ.get("LOG_DIR", "")
    if log_base_str:
        log_base = Path(log_base_str)
    elif Path("/data").exists():
        log_base = Path("/data/logs")
    else:
        log_base = Path(__file__).parent.parent / "logs"

    _setup_logging(log_base)

    if args.google_auth:
        run_one_time_oauth(cfg)
        sys.exit(0)

    subjects = load_subjects()
    log.info("Indulás — log könyvtár: %s", log_base)

    if args.once:
        asyncio.run(poll_once(cfg, subjects))
    else:
        asyncio.run(run_loop(cfg, subjects))


if __name__ == "__main__":
    main()
