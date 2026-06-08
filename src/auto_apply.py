"""ZH automatikus felvétele CooSpace REST API-n keresztül."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum

from playwright.async_api import BrowserContext

from .language_matcher import LanguageAssessment, MatchResult, select_best_slot

log = logging.getLogger(__name__)

JOKER_PATTERN = "joker"


class ApplyStatus(Enum):
    SUCCESS = "success"
    FAILED = "failed"
    MANUAL_NEEDED = "manual_needed"
    SKIPPED = "skipped"


@dataclass
class ApplyResult:
    status: ApplyStatus
    subject_id: str
    subject_name: str
    zh_title: str
    selected_slot: dict | None = None
    assessment: LanguageAssessment | None = None
    reason: str = ""
    calendar_status: str = "disabled"
    calendar_url: str = ""
    error: str = ""


async def attempt_apply(
    context: BrowserContext,
    zh_entry: dict,
    subject_cfg: dict,
    cfg: dict,
) -> ApplyResult:
    subject_id = subject_cfg.get("id", "?")
    subject_name = subject_cfg.get("name", "?")
    zh_title = zh_entry.get("title", "?")

    if JOKER_PATTERN in zh_title.lower():
        return ApplyResult(
            status=ApplyStatus.SKIPPED,
            subject_id=subject_id,
            subject_name=subject_name,
            zh_title=zh_title,
            reason="Joker ZH — csak értesítés, automatikus felvétel kizárva",
        )

    if not subject_cfg.get("auto_apply", True):
        return ApplyResult(
            status=ApplyStatus.SKIPPED,
            subject_id=subject_id,
            subject_name=subject_name,
            zh_title=zh_title,
            reason="auto_apply=false a tárgykonfigban",
        )

    required_lang = subject_cfg["language"]
    late_cfg = cfg.get("late_afternoon", {})
    late_start = late_cfg.get("start_hour", 14)
    late_end = late_cfg.get("end_hour", 20)

    slot, assessment, reason = select_best_slot(
        timeslots=zh_entry.get("timeslots", []),
        required_lang=required_lang,
        subject_name=subject_name,
        late_start=late_start,
        late_end=late_end,
    )

    if assessment and assessment.result == MatchResult.UNCERTAIN:
        return ApplyResult(
            status=ApplyStatus.MANUAL_NEEDED,
            subject_id=subject_id,
            subject_name=subject_name,
            zh_title=zh_title,
            assessment=assessment,
            reason=f"Bizonytalan nyelv — kézi döntés kell. {reason}",
        )

    if slot is None:
        return ApplyResult(
            status=ApplyStatus.MANUAL_NEEDED,
            subject_id=subject_id,
            subject_name=subject_name,
            zh_title=zh_title,
            assessment=assessment,
            reason=reason,
        )

    page = await context.new_page()
    try:
        return await _do_apply(page, zh_entry, slot, assessment, subject_cfg, cfg)
    except Exception as exc:
        log.exception("Váratlan hiba az auto-apply során: %s", exc)
        return ApplyResult(
            status=ApplyStatus.FAILED,
            subject_id=subject_id,
            subject_name=subject_name,
            zh_title=zh_title,
            selected_slot=slot,
            assessment=assessment,
            reason="Váratlan hiba",
            error=str(exc),
        )
    finally:
        await page.close()


async def _do_apply(
    page,
    zh_entry: dict,
    slot: dict,
    assessment: LanguageAssessment,
    subject_cfg: dict,
    cfg: dict,
) -> ApplyResult:
    """
    POST /api/scenes/{sceneId}/container/{containerId}/apply
    Body: {"toolId": <toolId>}
    """
    subject_id = subject_cfg["id"]
    subject_name = subject_cfg["name"]
    zh_title = zh_entry.get("title", "?")
    base_url = cfg["coospace"]["base_url"].rstrip("/")

    scene_id = slot.get("scene_id") or zh_entry.get("scene_id")
    container_id = slot.get("container_id") or zh_entry.get("container_id")
    tool_id = slot.get("tool_id")

    if not all([scene_id, container_id, tool_id]):
        return ApplyResult(
            status=ApplyStatus.FAILED,
            subject_id=subject_id,
            subject_name=subject_name,
            zh_title=zh_title,
            selected_slot=slot,
            assessment=assessment,
            reason=f"Hiányzó API paraméter: scene={scene_id} container={container_id} tool={tool_id}",
        )

    scene_url = f"{base_url}/Scenes/{scene_id}"
    if f"/Scenes/{scene_id}" not in page.url:
        await page.goto(scene_url, wait_until="domcontentloaded", timeout=15_000)

    apply_url = f"{base_url}/api/scenes/{scene_id}/container/{container_id}/apply"

    result = await page.evaluate("""
        async ([url, toolId]) => {
            const r = await fetch(url, {
                method: 'POST',
                headers: {
                    'Accept': 'application/json',
                    'Content-Type': 'application/json',
                    'X-Requested-With': 'XMLHttpRequest'
                },
                credentials: 'include',
                body: JSON.stringify({toolId})
            });
            let body = '';
            try { body = await r.text(); } catch(e) {}
            return {status: r.status, body: body};
        }
    """, [apply_url, tool_id])

    status_code = result.get("status", 0)
    resp_body = result.get("body", "")

    log.debug("Apply POST %s → %d %s", apply_url, status_code, resp_body[:100])

    if status_code in (200, 201):
        log.info("ZH felvétel sikeres: %s / %s / tool=%s", subject_name, zh_title, tool_id)
        return ApplyResult(
            status=ApplyStatus.SUCCESS,
            subject_id=subject_id,
            subject_name=subject_name,
            zh_title=zh_title,
            selected_slot=slot,
            assessment=assessment,
            reason=f"API felvétel OK (HTTP {status_code})",
        )
    elif status_code == 401:
        raise Exception("Session lejárt az apply során (HTTP 401)")
    else:
        return ApplyResult(
            status=ApplyStatus.FAILED,
            subject_id=subject_id,
            subject_name=subject_name,
            zh_title=zh_title,
            selected_slot=slot,
            assessment=assessment,
            reason=f"API hiba HTTP {status_code}",
            error=resp_body[:200],
        )
