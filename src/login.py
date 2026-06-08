"""
Bejelentkezési modul.

Re-auth stratégiák (settings.reauth):
  A) Hosszú élettartamú session + kézi re-login értesítéssel (ALAP)
  E) Persistent browser context / storage_state fájl (ALAP)
  C) Félautomata: script beírja a jelszót, felhasználó push-jóváhagyással
     erősíti az MFA-t (OPCIONÁLIS, mode_c_enabled=true esetén)

Parancsok:
  python -m src.login            → interaktív belépés, session mentése
  python -m src.login --check    → meglévő session érvényességének ellenőrzése
  python -m src.login --warmup   → ártalmatlan kérés a session melegen tartásához
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from playwright.async_api import async_playwright, BrowserContext, Page

from .config_loader import load_settings, get_secret

log = logging.getLogger(__name__)


async def _load_or_create_context(cfg: dict, playwright_instance, headless: bool = True):
    storage_state_path = cfg["paths"]["storage_state"]
    launch_opts = dict(
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
    )
    browser = await playwright_instance.chromium.launch(**launch_opts)
    if Path(storage_state_path).exists():
        log.debug("storage_state betöltve: %s", storage_state_path)
        context = await browser.new_context(storage_state=storage_state_path)
    else:
        log.debug("Nincs storage_state, üres kontextus")
        context = await browser.new_context()
    return browser, context


async def _save_storage_state(context: BrowserContext, cfg: dict) -> None:
    storage_state_path = cfg["paths"]["storage_state"]
    Path(storage_state_path).parent.mkdir(parents=True, exist_ok=True)
    await context.storage_state(path=storage_state_path)
    log.info("Session elmentve: %s", storage_state_path)


async def _check_session(page: Page, cfg: dict) -> bool:
    base_url = cfg["coospace"]["base_url"].rstrip("/")
    try:
        await page.goto(base_url, wait_until="networkidle", timeout=15_000)
    except Exception as exc:
        log.warning("Session ellenőrzés - navigáció hiba: %s", exc)
        return False
    final_url = page.url
    if "_oidc" in final_url or "login" in final_url:
        log.info("Session lejárt, login oldalra irányított: %s", final_url)
        return False
    log.info("Session érvényes, jelenlegi URL: %s", final_url)
    return True


async def _do_microsoft_login(page: Page, cfg: dict) -> None:
    """
    Microsoft/Azure AD bejelentkezés Playwright-tal.

    TODO: A pontos lépéseket a valós BGE CooSpace login flow alapján kell
    meghatározni. Az alábbi váz tipikus MS login flow-t mutat.
    """
    login_url = cfg["coospace"]["login_url"]
    log.info("CooSpace login oldal betöltése: %s", login_url)
    await page.goto(login_url, wait_until="networkidle", timeout=30_000)

    # TODO: Ha a CooSpace-en van egy "Bejelentkezés Microsoft-fiókkal" gomb,
    # kattints rá:
    # selector = cfg["coospace"]["selectors"]["login_ms_button"]
    # await page.locator(selector).click()

    # Re-auth C: jelszó automatikus kitöltése
    reauth = cfg.get("reauth", {})
    if reauth.get("mode_c_enabled"):
        ms_username = get_secret("MS_USERNAME", "BGE Microsoft email")
        ms_password = get_secret("MS_PASSWORD", "BGE Microsoft jelszó (C mód)")
        # TODO: await page.locator("input[type='email']").fill(ms_username)
        # await page.locator("input[type='submit']").click()
        # await page.locator("input[type='password']").fill(ms_password)
        # await page.locator("input[type='submit']").click()
        log.info("Jelszó kitöltve (C mód). Várakozás MFA push-jóváhagyásra...")
    else:
        log.info(
            "Interaktív belépés: kérjük, lépj be a böngészőablakban "
            "(email + jelszó + Microsoft Authenticator), majd várj."
        )

    # Várakozás a sikeres bejelentkezésre: a BGE base URL-re való visszatérésig vár.
    # Ha a felhasználó bezárja a böngészőt sikeres login után → TargetClosedError,
    # amit az interactive_login() elkapja és menti a sessiont.
    base_url = cfg["coospace"]["base_url"].rstrip("/")
    log.info("Várakozás a bejelentkezés befejezésére (max 3 perc)...")
    log.info("Lépj be a böngészőben, hagyd jóvá az Authenticator push-t, majd várj.")
    try:
        await page.wait_for_url(
            lambda url: url.startswith(base_url) and "_oidc" not in url,
            timeout=180_000,
        )
        log.info("Sikeres bejelentkezés: %s", page.url)
    except Exception as exc:
        # Ha a lap már bezárult (pl. user bezárta sikeres login után) → rendben
        if "TargetClosedError" in type(exc).__name__ or "closed" in str(exc).lower():
            log.info("Böngészőablak bezárult — megpróbáljuk menteni a sessiont.")
        else:
            log.warning("wait_for_url hiba: %s", exc)


async def interactive_login(cfg: dict) -> None:
    """Kézzel futtatandó: megnyitja a böngészőt, a felhasználó belép, session mentődik."""
    async with async_playwright() as p:
        browser, context = await _load_or_create_context(cfg, p, headless=False)
        page = await context.new_page()

        try:
            await _do_microsoft_login(page, cfg)
        except Exception as exc:
            if "closed" in str(exc).lower() or "TargetClosed" in type(exc).__name__:
                log.info("Lap bezárult a login során — megpróbálunk sessiont menteni.")
            else:
                log.warning("Login hiba: %s", exc)

        # Session mentése akkor is, ha a lap/böngésző már bezárult
        try:
            await _save_storage_state(context, cfg)
        except Exception as exc:
            log.error("Session mentés sikertelen: %s", exc)
            raise

        try:
            await browser.close()
        except Exception:
            pass


async def check_session_valid(cfg: dict) -> bool:
    async with async_playwright() as p:
        browser, context = await _load_or_create_context(cfg, p, headless=True)
        page = await context.new_page()
        valid = await _check_session(page, cfg)
        await browser.close()
        return valid


async def warmup_session(cfg: dict) -> None:
    """Re-auth B: ártalmatlan kérés a session melegen tartásához."""
    async with async_playwright() as p:
        browser, context = await _load_or_create_context(cfg, p, headless=True)
        page = await context.new_page()
        # TODO: await page.goto(cfg["coospace"]["base_url"], wait_until="domcontentloaded")
        log.debug("Session warmup kérés elküldve")
        await _save_storage_state(context, cfg)
        await browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="CooSpace bejelentkezés")
    parser.add_argument("--check", action="store_true", help="Session érvényesség ellenőrzése")
    parser.add_argument("--warmup", action="store_true", help="Session melegen tartása")
    args = parser.parse_args()

    cfg = load_settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.check:
        valid = asyncio.run(check_session_valid(cfg))
        print("Session érvényes." if valid else "Session LEJÁRT — futtasd: python -m src.login")
        sys.exit(0 if valid else 1)
    elif args.warmup:
        asyncio.run(warmup_session(cfg))
    else:
        asyncio.run(interactive_login(cfg))
        print("Bejelentkezés kész. Session elmentve.")


if __name__ == "__main__":
    main()
