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
import os
import sys
from pathlib import Path

from playwright.async_api import async_playwright, BrowserContext, Page

from .config_loader import load_settings, get_secret
from .notifier import notify_mode_c_auth_needed

log = logging.getLogger(__name__)


def _get_storage_state_path(cfg: dict, user_idx: int = 1) -> str:
    if user_idx == 1:
        return cfg["paths"]["storage_state"]
    cfg_key = f"storage_state_{user_idx}"
    if cfg_key in cfg.get("paths", {}):
        return cfg["paths"][cfg_key]
    # Fallback: derive from user 1 path (e.g. storage_state.json → storage_state_2.json)
    base = Path(cfg["paths"]["storage_state"])
    return str(base.parent / f"{base.stem}_{user_idx}{base.suffix}")


async def _load_or_create_context(cfg: dict, playwright_instance, headless: bool = True, user_idx: int = 1):
    storage_state_path = _get_storage_state_path(cfg, user_idx)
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


async def _save_storage_state(context: BrowserContext, cfg: dict, user_idx: int = 1) -> None:
    storage_state_path = _get_storage_state_path(cfg, user_idx)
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

    # Page navigation passes with MS SSO cookies even without a CooSpace API session.
    # Verify that the API is actually accessible with a quick authenticated API call.
    subjects = cfg.get("_subjects", [])
    scene_id = next(
        (str(s.get("coospace_scene_id") or s.get("id", ""))
         for s in subjects
         if s.get("coospace_scene_id") or s.get("id")),
        None,
    )
    if scene_id:
        try:
            api_status = await page.evaluate("""
                async (url) => {
                    try {
                        const r = await fetch(url, {
                            method: 'GET',
                            headers: {'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest'},
                            credentials: 'include'
                        });
                        return r.status;
                    } catch(e) { return -1; }
                }
            """, f"{base_url}/api/scenes/{scene_id}")
            if api_status in (401, 403):
                log.info("Session lejárt: API %d (navigáció OK, de API nem autentikált)", api_status)
                return False
            log.debug("API session check: %d", api_status)
        except Exception as exc:
            log.warning("API session check hiba (nem blokkoló): %s", exc)

    log.info("Session érvényes, jelenlegi URL: %s", final_url)
    return True


async def _do_microsoft_login(page: Page, cfg: dict, user_idx: int = 1) -> None:
    """
    Microsoft/Azure AD bejelentkezés Playwright-tal.

    Mode C: headless, jelszó automatikus kitöltése + várakozás Authenticator push-ra.
    Mode A/E: headed böngésző, felhasználó kézzel lép be.
    """
    login_url = cfg["coospace"]["login_url"]
    base_url = cfg["coospace"]["base_url"].rstrip("/")
    reauth = cfg.get("reauth", {})

    log.info("CooSpace login oldal betöltése (user %d)...", user_idx)
    await page.goto(login_url, wait_until="networkidle", timeout=30_000)

    if reauth.get("mode_c_enabled"):
        await _mode_c_fill_credentials(page, cfg, user_idx)
    else:
        log.info("Interaktív belépés — lépj be a böngészőben, majd hagyd jóvá az Authenticator push-t.")

    log.info("Várakozás a bejelentkezés befejezésére (max 3 perc)...")
    # Poll loop: vár a CooSpace URL-re, közben kattint a "Bejelentkezve maradok?" gombra ha megjelenik.
    # Ez azért kell, mert a gomb az MFA jóváhagyás UTÁN jelenik meg, és megakasztja a redirect-et.
    deadline = asyncio.get_event_loop().time() + 180
    logged_in = False
    while asyncio.get_event_loop().time() < deadline:
        try:
            current_url = page.url
        except Exception:
            break
        if current_url.startswith(base_url) and "_oidc" not in current_url:
            log.info("Sikeres bejelentkezés: %s", current_url)
            logged_in = True
            break
        # "Bejelentkezve maradok?" → Igen
        try:
            stay_btn = page.locator("#idSIButton9").first
            if await stay_btn.is_visible(timeout=500):
                await stay_btn.click()
                log.info("Mode C: 'Bejelentkezve maradok' → Igen")
        except Exception:
            pass
        await asyncio.sleep(1)
    if not logged_in:
        log.warning("3 perces várakozás lejárt, jelenlegi URL: %s", page.url)


async def _mode_c_fill_credentials(page: "Page", cfg: dict, user_idx: int = 1) -> None:
    """
    Mode C: kitölti az MS email + jelszó mezőket, majd vár az Authenticator push-ra.
    A felhasználónak csak telefonon kell jóváhagyni — display nem szükséges.

    MS bejelentkezési flow:
      1. Email → Submit
      2. Jelszó → Enter
      3. MFA kihívás: number-matching (#idRichContext_DisplaySign) VAGY sima push
      4. (felhasználó jóváhagyja telefonon)
      5. "Bejelentkezve maradok?" → Igen  (az MFA után jelenik meg)
    """
    suffix = f"_{user_idx}" if user_idx > 1 else ""
    ms_username = get_secret(f"MS_USERNAME{suffix}", f"Microsoft email (C mód, {user_idx}. felhasználó)")
    ms_password = get_secret(f"MS_PASSWORD{suffix}", f"Microsoft jelszó (C mód, {user_idx}. felhasználó)")

    # 1. Email mező kitöltése
    log.info("Mode C: email kitöltése...")
    email_input = page.locator("input[type='email'], input[name='loginfmt']").first
    await email_input.wait_for(state="visible", timeout=15_000)
    await email_input.fill(ms_username)

    # 2. Ha a jelszó mező már látható (pl. BGE: email+jelszó egy oldalon), töltjük ki most.
    #    Ha nincs (standard MS: külön oldal), előbb submit, majd várunk rá.
    pwd_input = page.locator("input[type='password'], input[name='passwd']").first
    pwd_immediately_visible = await pwd_input.is_visible()

    if not pwd_immediately_visible:
        # Standard MS flow: email submit → jelszó oldal betölt
        log.info("Mode C: email submit (jelszó külön oldalon)...")
        await page.locator("input[type='submit'], button[type='submit']").first.click()
        log.info("Mode C: jelszó kitöltése (új oldal)...")
        await pwd_input.wait_for(state="visible", timeout=15_000)
    else:
        log.info("Mode C: email+jelszó egy oldalon (BGE custom login)...")

    await pwd_input.fill(ms_password)
    log.info("Mode C: jelszó kitöltve, form küldése...")
    # Submit: Enter billentyű megbízhatóbb az oldalváltásnál
    await pwd_input.press("Enter")

    # 3. Auth szám detektálása (MFA kihívás — a jelszó elfogadása után jelenik meg)
    log.info("Mode C: jelszó elküldve — auth szám detektálása (max 25s)...")
    auth_number: str | None = None

    # Több selector: Microsoft különböző verziókban különböző id/class-t használ
    _NUMBER_SELECTORS = [
        "#idRichContext_DisplaySign",          # klasszikus number-matching
        ".displaySign",                         # alternatív osztálynév
        "[data-bind*='displaySign']",           # data-bind alapú
        "#idDiv_SAOTCAS_TD_OTC_DisplaySign",    # régebbi MS MFA lap
        "div.numberDisplayContainer span",      # új MS design
    ]
    _deadline = asyncio.get_event_loop().time() + 25
    while asyncio.get_event_loop().time() < _deadline and auth_number is None:
        for sel in _NUMBER_SELECTORS:
            try:
                el = page.locator(sel).first
                if await el.is_visible(timeout=300):
                    text = (await el.inner_text()).strip()
                    if text and text.isdigit():
                        auth_number = text
                        log.info("Mode C: Authenticator szám: %s (selector: %s)", auth_number, sel)
                        break
            except Exception:
                pass
        if auth_number is None:
            await asyncio.sleep(1)

    if auth_number is None:
        # Képernyőképet ment a /data könyvtárba debuggoláshoz
        try:
            screenshot_path = "/data/mfa_debug.png" if Path("/data").exists() else "data/mfa_debug.png"
            await page.screenshot(path=screenshot_path)
            log.warning("Mode C: auth szám nem található — screenshot: %s (jelenlegi URL: %s)",
                        screenshot_path, page.url)
        except Exception as sc_exc:
            log.warning("Mode C: auth szám nem található, screenshot sem sikerült: %s", sc_exc)
        log.info("Mode C: push-only MFA (szám nélkül) — emailben csak jóváhagyás kérés megy ki")

    # 4. Email küldése a számmal (ha van) — értesíti a felhasználót, hogy jóváhagyja a push-t
    try:
        notify_mode_c_auth_needed(cfg, auth_number)
    except Exception as exc:
        log.warning("Mode C értesítő email nem ment el: %s", exc)


async def interactive_login(cfg: dict, user_idx: int = 1) -> None:
    """
    Bejelentkezés és session mentés.
    Mode C (mode_c_enabled=true): headless, jelszó automatikus, csak Authenticator push kell.
    Mode A/E: headed böngésző, kézi belépés.
    """
    mode_c = cfg.get("reauth", {}).get("mode_c_enabled", False)
    headless = mode_c  # Mode C: nincs szükség displayre
    async with async_playwright() as p:
        browser, context = await _load_or_create_context(cfg, p, headless=headless, user_idx=user_idx)
        page = await context.new_page()

        try:
            await _do_microsoft_login(page, cfg, user_idx=user_idx)
        except Exception as exc:
            if "closed" in str(exc).lower() or "TargetClosed" in type(exc).__name__:
                log.info("Lap bezárult a login során — megpróbálunk sessiont menteni.")
            else:
                log.warning("Login hiba: %s", exc)

        # Session mentése akkor is, ha a lap/böngésző már bezárult
        try:
            await _save_storage_state(context, cfg, user_idx=user_idx)
        except Exception as exc:
            log.error("Session mentés sikertelen: %s", exc)
            raise

        try:
            await browser.close()
        except Exception:
            pass


async def check_session_valid(cfg: dict, user_idx: int = 1) -> bool:
    async with async_playwright() as p:
        browser, context = await _load_or_create_context(cfg, p, headless=True, user_idx=user_idx)
        page = await context.new_page()
        valid = await _check_session(page, cfg)
        await browser.close()
        return valid


async def warmup_session(cfg: dict, user_idx: int = 1) -> None:
    """Re-auth B: ártalmatlan kérés a session melegen tartásához."""
    async with async_playwright() as p:
        browser, context = await _load_or_create_context(cfg, p, headless=True, user_idx=user_idx)
        page = await context.new_page()
        # TODO: await page.goto(cfg["coospace"]["base_url"], wait_until="domcontentloaded")
        log.debug("Session warmup kérés elküldve")
        await _save_storage_state(context, cfg, user_idx=user_idx)
        await browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="CooSpace bejelentkezés")
    parser.add_argument("--check", action="store_true", help="Session érvényesség ellenőrzése")
    parser.add_argument("--warmup", action="store_true", help="Session melegen tartása")
    parser.add_argument("--user", type=int, choices=[1, 2], default=1,
                        help="Melyik felhasználó beléptetése (1 vagy 2, alap: 1)")
    args = parser.parse_args()

    cfg = load_settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.check:
        valid = asyncio.run(check_session_valid(cfg, user_idx=args.user))
        print("Session érvényes." if valid else f"Session LEJÁRT — futtasd: python -m src.login --user {args.user}")
        sys.exit(0 if valid else 1)
    elif args.warmup:
        asyncio.run(warmup_session(cfg, user_idx=args.user))
    else:
        asyncio.run(interactive_login(cfg, user_idx=args.user))
        print(f"Bejelentkezés kész ({args.user}. felhasználó). Session elmentve.")


if __name__ == "__main__":
    main()
