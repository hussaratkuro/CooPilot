"""
CooSpace ZH-kiírások lekérése REST API-n keresztül.

Végpontok:
  GET /api/scenes/{sceneId}
    → result.toolContainers[].canApply == true  →  ZH-jelentkezési container
  GET /api/scenes/{sceneId}/container/{containerId}/availabletools
    → result.tools[].disabled == false           →  nyitott időpont
"""

from __future__ import annotations

import logging
from datetime import timezone

from playwright.async_api import BrowserContext

log = logging.getLogger(__name__)

BASE_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "X-Requested-With": "XMLHttpRequest",
}


class ScraperError(Exception):
    pass


class SessionExpiredError(ScraperError):
    pass


async def list_enrolled_courses(context: BrowserContext, cfg: dict) -> list[dict]:
    """
    Visszaadja a bejelentkezett user összes beiratkozott CooSpace kurzusát.
    Navigál a főoldalra, kinyeri az összes /Scenes/{id} linket,
    majd minden scene-hez lekéri a nevét és kódját az API-n keresztül.

    Visszatér: [{"scene_id": "123", "name": "...", "code": "...", "role": "..."}]
    """
    base_url = cfg["coospace"]["base_url"].rstrip("/")
    page = await context.new_page()
    try:
        await page.goto(f"{base_url}/Home", wait_until="networkidle", timeout=20_000)

        # SPA-k JavaScript után töltik be a kurzuskártyákat — várunk amíg megjelennek,
        # vagy legfeljebb 10 másodpercig próbálkozunk újra.
        import asyncio as _asyncio
        hrefs = []
        for _ in range(10):
            hrefs = await page.evaluate("""
                () => [...document.querySelectorAll('a[href]')]
                    .map(a => a.getAttribute('href'))
                    .filter(h => h && /\\/Scenes\\/\\d+/.test(h))
            """)
            if hrefs:
                break
            await _asyncio.sleep(1)

        # Ha nem találtunk /Scenes/ linkeket, próbáljuk az API-t közvetlenül
        # a már ismert scene_id-kkel (subjects.json-ból)
        if not hrefs:
            log.warning("Nem találtam /Scenes/ linkeket a /Home oldalon — API-val próbálom")
            subjects = cfg.get("_subjects", [])
            scene_ids = [
                str(s.get("coospace_scene_id") or s.get("id", ""))
                for s in subjects
                if s.get("coospace_scene_id") or s.get("id")
            ]
        else:
            scene_ids = list(dict.fromkeys(
                h.split("/Scenes/")[1].split("/")[0].split("?")[0]
                for h in hrefs if "/Scenes/" in h
            ))

        courses = []
        for scene_id in scene_ids:
            try:
                data = await _api_get(page, f"{base_url}/api/scenes/{scene_id}")
                scene = data.get("result", {}).get("scene", {})
                if not scene:
                    continue
                full_code = scene.get("code", "")
                short_code = full_code.split("-")[0] if full_code else scene_id
                courses.append({
                    "scene_id": scene_id,
                    "name": scene.get("title", f"Scene {scene_id}"),
                    "code": short_code,
                    "full_code": full_code,
                    "role": scene.get("roleTitle", ""),
                    "term": scene.get("termTitle", ""),
                    "active": scene.get("active", True),
                })
            except Exception as exc:
                log.warning("Scene %s info hiba: %s", scene_id, exc)

        return sorted(courses, key=lambda c: c["name"])
    finally:
        await page.close()


async def scrape_zh_listings(context: BrowserContext, cfg: dict) -> list[dict]:
    """
    Visszaadja az összes jelenleg nyitott ZH-jelentkezési lehetőséget.

    Minden ZHEntry:
      {
        "id":           "<sceneId>_<containerId>_<toolId>",
        "subject_id":   str,   # coospace_scene_id
        "subject_name": str,
        "title":        str,   # container title + " / " + tool title
        "raw_language": str,   # tool.title-ből kinyert
        "timeslots": [
          {
            "slot_id":  str,
            "datetime": str,   # ISO 8601 (UTC→local)
            "end_time": None,
            "room":     str | None,
            "raw_lang": str,
            "tool_id":  int,
            "container_id": int,
            "scene_id": int,
          }
        ],
        "apply_url": None,  # API-alapú, nem URL
        "container_id": int,
        "scene_id": int,
      }
    """
    base_url = cfg["coospace"]["base_url"].rstrip("/")
    cookies = await context.cookies()
    cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies
                              if c.get("domain", "").lstrip(".") in base_url)

    subjects = _get_subjects_from_cfg(cfg)
    results = []

    page = await context.new_page()
    try:
        for subj in subjects:
            scene_id = subj.get("coospace_scene_id") or subj.get("id")
            if not scene_id:
                log.warning("Nincs coospace_scene_id: %s", subj.get("name"))
                continue
            try:
                entries = await _scrape_scene(page, base_url, str(scene_id), subj, cookie_header)
                results.extend(entries)
            except SessionExpiredError:
                raise
            except Exception as exc:
                log.error("Scene %s scrape hiba: %s", scene_id, exc)
    finally:
        await page.close()

    log.info("Összesen %d nyitott ZH-lehetőség", len(results))
    return results


def _get_subjects_from_cfg(cfg: dict) -> list[dict]:
    """subjects.json adatait a cfg-ből veszi (main.py tölti be és adja át)."""
    return cfg.get("_subjects", [])


async def _api_get(page, url: str) -> dict:
    result = await page.evaluate("""
        async (url) => {
            const r = await fetch(url, {
                method: 'GET',
                headers: {
                    'Accept': 'application/json',
                    'X-Requested-With': 'XMLHttpRequest'
                },
                credentials: 'include'
            });
            if (r.status === 401 || r.status === 403) return {_session_expired: true};
            if (!r.ok) return {_error: r.status};
            return await r.json();
        }
    """, url)
    if result.get("_session_expired"):
        raise SessionExpiredError("Session lejárt (401/403)")
    if result.get("_error"):
        raise ScraperError(f"API hiba {result['_error']}: {url}")
    return result


async def _scrape_scene(page, base_url: str, scene_id: str, subj: dict, _cookie_header: str) -> list[dict]:
    scene_url = f"{base_url}/api/scenes/{scene_id}"

    # Navigálj a scene oldalra, hogy az auth cookie aktív legyen
    current = page.url
    if f"/Scenes/{scene_id}" not in current:
        await page.goto(f"{base_url}/Scenes/{scene_id}", wait_until="domcontentloaded", timeout=15_000)

    scene_data = await _api_get(page, scene_url)
    containers = scene_data.get("result", {}).get("toolContainers", [])

    apply_containers = [c for c in containers if c.get("canApply")]
    if not apply_containers:
        log.debug("Scene %s: nincs canApply container", scene_id)
        return []

    entries = []
    for container in apply_containers:
        cid = container["id"]
        c_title = container.get("title", "?")
        tools_url = f"{base_url}/api/scenes/{scene_id}/container/{cid}/availabletools"
        try:
            tools_data = await _api_get(page, tools_url)
        except ScraperError as exc:
            log.warning("availabletools hiba (scene=%s, container=%s): %s", scene_id, cid, exc)
            continue

        tools = tools_data.get("result", {}).get("tools", [])
        open_tools = [t for t in tools if not t.get("disabled", True)]

        if not open_tools:
            log.debug("Scene %s container %s: nincs nyitott slot", scene_id, cid)
            continue

        timeslots = []
        for tool in open_tools:
            tid = tool["id"]
            t_title = tool.get("title", "?")
            start_iso = _to_local_iso(tool.get("startDate", ""))
            deadline_iso = _to_local_iso(tool.get("deadline", ""))
            room = tool.get("location") or None
            timeslots.append({
                "slot_id": str(tid),
                "datetime": start_iso,
                "end_time": None,
                "room": room,
                "raw_lang": _guess_lang(t_title),
                "tool_id": tid,
                "container_id": cid,
                "scene_id": int(scene_id),
                "filler_count": tool.get("fillerCount", 0),
                "max_fillers": tool.get("maxNumberOfFillers", 0),
                "deadline": deadline_iso,
            })
            log.info("Nyitott ZH slot: scene=%s container=%s tool=%s %s %s",
                     scene_id, cid, tid, t_title, start_iso)

        entries.append({
            "id": f"{scene_id}_{cid}",
            "subject_id": str(scene_id),
            "subject_name": subj.get("name", f"Scene {scene_id}"),
            "title": c_title,
            "raw_language": _guess_lang(c_title),
            "timeslots": timeslots,
            "apply_url": None,
            "container_id": cid,
            "scene_id": int(scene_id),
        })

    return entries


def _to_local_iso(utc_str: str) -> str:
    """UTC ISO string → Budapest local ISO (UTC+1/+2)."""
    if not utc_str:
        return ""
    try:
        from datetime import datetime
        import zoneinfo
        dt = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
        local = dt.astimezone(zoneinfo.ZoneInfo("Europe/Budapest"))
        return local.isoformat(timespec="seconds")
    except Exception:
        return utc_str


def _guess_lang(title: str) -> str:
    """Nyers nyelvtipp a cím szövegéből."""
    t = title.lower()
    if any(k in t for k in [" en", "english", "midterm", " a ", " b ", " c ", " d ", " e "]):
        return "en_hint"
    if any(k in t for k in [" hu", "hungarian", "zárthelyi", "zh"]):
        return "hu_hint"
    return ""
