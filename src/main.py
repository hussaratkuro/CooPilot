"""CooPilot — fő belépési pont: polling loop."""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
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
from .login import interactive_login, warmup_session, _check_session
from .notifier import (
    notify_apply_result,
    notify_calendar_error,
    notify_new_zh,
    notify_reauth_success,
    notify_session_expired,
)
from .scraper import ScraperError, SessionExpiredError, list_enrolled_courses, scrape_zh_listings

log = logging.getLogger(__name__)
WARMUP_EVERY_N_CYCLES = 12


async def _try_reauth(cfg: dict) -> bool:
    """C-módú re-auth kísérlet session lejárat esetén. True ha sikeres."""
    if not cfg.get("reauth", {}).get("mode_c_enabled"):
        return False
    log.info("Session lejárt — C-módú re-auth indul...")
    try:
        await interactive_login(cfg, user_idx=1)
        # Re-check
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True,
                args=["--disable-blink-features=AutomationControlled"])
            context = await browser.new_context(
                storage_state=cfg["paths"]["storage_state"])
            page = await context.new_page()
            ok = await _check_session(page, cfg)
            await browser.close()
        if ok:
            log.info("Re-auth sikeres.")
            try:
                notify_reauth_success(cfg)
            except Exception:
                pass
            return True
        log.warning("Re-auth után session még mindig lejárt.")
        return False
    except Exception as exc:
        log.error("C-módú re-auth hiba: %s", exc)
        return False


async def poll_once(cfg: dict, subjects: list[dict]) -> None:
    state_path = cfg["paths"]["state_json"]
    storage_state_path = cfg["paths"]["storage_state"]

    if not Path(storage_state_path).exists():
        log.error("Nincs storage_state (%s).", storage_state_path)
        reauthed = await _try_reauth(cfg)
        if not reauthed:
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
        browser_closed = False

        try:
            # Set subjects before session check so _check_session can do an API test
            cfg["_subjects"] = subjects

            check_page = await context.new_page()
            try:
                session_ok = await _check_session(check_page, cfg)
            finally:
                await check_page.close()

            if not session_ok:
                log.warning("Session lejárt")
                browser_closed = True
                await browser.close()
                reauthed = await _try_reauth(cfg)
                if not reauthed:
                    try:
                        notify_session_expired(cfg)
                    except Exception:
                        pass
                return

            try:
                current_entries = await scrape_zh_listings(context, cfg)
            except SessionExpiredError:
                browser_closed = True
                await browser.close()
                reauthed = await _try_reauth(cfg)
                if not reauthed:
                    try:
                        notify_session_expired(cfg)
                    except Exception:
                        pass
                return
            except ScraperError as exc:
                log.error("Scraper hiba: %s", exc)
                return

            previous_state = load_state(state_path)
            new_entries = find_new_entries(current_entries, previous_state)

            subjects_by_scene_id = {str(s.get("coospace_scene_id", "")): s for s in subjects}
            subjects_by_id = {s["id"]: s for s in subjects}

            for entry in new_entries:
                log.info("Új ZH: %s", entry.get("title"))

                try:
                    notify_new_zh(cfg, entry)
                except Exception as exc:
                    log.error("Értesítő email hiba: %s", exc)

                course_id = entry.get("subject_id", "")
                subject_cfg = (
                    subjects_by_scene_id.get(course_id)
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
                            result.calendar_url = create_zh_event(cfg, result)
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

                if result.status != ApplyStatus.SKIPPED:
                    try:
                        notify_apply_result(cfg, result)
                    except Exception as exc:
                        log.error("Eredmény email hiba: %s", exc)

            updated = merge_state(previous_state, current_entries)
            save_state(state_path, updated)

        finally:
            if not browser_closed:
                try:
                    await browser.close()
                except Exception:
                    pass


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


async def _run_list_courses(cfg: dict) -> None:
    storage_state_path = cfg["paths"]["storage_state"]
    if not Path(storage_state_path).exists():
        print("Nincs session fájl. Futtasd előbb: python -m src.login")
        sys.exit(1)

    cfg["_subjects"] = load_subjects()

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True, args=["--disable-blink-features=AutomationControlled"])
        context = await browser.new_context(storage_state=storage_state_path)
        try:
            courses = await list_enrolled_courses(context, cfg)
        finally:
            await browser.close()

    if not courses:
        print("Nem találtam bejelentkezett kurzusokat.")
        return

    print(f"\n{'─'*60}")
    print(f"  Talált kurzusok: {len(courses)}")
    print(f"{'─'*60}")
    for c in courses:
        status = "" if c["active"] else " [archív]"
        print(f"  scene_id: {c['scene_id']:>8}  │  {c['name']}{status}")
        print(f"           code: {c['code']:>12}  │  {c['term']}")
        print()

    print("subjects.json sablon (másold és töltsd ki):")
    print(f"{'─'*60}")
    template = [
        {
            "id": c["code"],
            "name": c["name"],
            "language": "hu",
            "coospace_scene_id": c["scene_id"],
            "auto_apply": True,
        }
        for c in courses if c["active"]
    ]
    print(json.dumps(template, ensure_ascii=False, indent=2))


class _DailyFileHandler(logging.Handler):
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
            log_file = log_dir / f"{today.day:02d}_coopilot.log"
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
    parser = argparse.ArgumentParser(description="CooPilot ZH-figyelő")
    parser.add_argument("--once", action="store_true", help="Egyszeri futás")
    parser.add_argument("--list-courses", action="store_true",
                        help="Beiratkozott CooSpace kurzusok listázása és subjects.json sablon")
    parser.add_argument("--google-auth", action="store_true", help="Google OAuth setup (1. felhasználó)")
    parser.add_argument("--google-auth-2", action="store_true", help="Google OAuth setup (2. felhasználó)")
    args = parser.parse_args()

    cfg = load_settings()

    log_base_str = os.environ.get("LOG_DIR", "")
    _candidate = (
        Path(log_base_str) if log_base_str
        else Path("/data/logs") if Path("/data").exists()
        else None
    )
    if _candidate and (os.access(_candidate, os.W_OK)
                       or os.access(_candidate.parent, os.W_OK)):
        log_base = _candidate
    else:
        log_base = Path(__file__).parent.parent / "logs"

    _setup_logging(log_base)

    if args.google_auth:
        run_one_time_oauth(cfg, second=False)
        sys.exit(0)

    if args.google_auth_2:
        run_one_time_oauth(cfg, second=True)
        sys.exit(0)

    if args.list_courses:
        asyncio.run(_run_list_courses(cfg))
        sys.exit(0)

    subjects = load_subjects()
    log.info("Indulás — log könyvtár: %s", log_base)

    if args.once:
        asyncio.run(poll_once(cfg, subjects))
    else:
        asyncio.run(run_loop(cfg, subjects))


if __name__ == "__main__":
    main()
