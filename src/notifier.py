"""SMTP email értesítések."""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .auto_apply import ApplyResult

log = logging.getLogger(__name__)


def _smtp_config(cfg: dict) -> tuple[str, int, bool, str, str]:
    smtp_cfg = cfg.get("smtp", {})
    host = os.environ.get("SMTP_HOST") or smtp_cfg.get("host", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT") or smtp_cfg.get("port", 587))
    use_tls = str(os.environ.get("SMTP_USE_TLS", smtp_cfg.get("use_tls", True))).lower() != "false"
    username = os.environ.get("SMTP_USERNAME", "")
    app_password = os.environ.get("SMTP_APP_PASSWORD", "")
    if not username or not app_password:
        raise RuntimeError("SMTP_USERNAME vagy SMTP_APP_PASSWORD hiányzik.")
    return host, port, use_tls, username, app_password


def _send(cfg: dict, subject: str, body_html: str, body_text: str) -> None:
    host, port, use_tls, username, app_password = _smtp_config(cfg)
    from_addr = os.environ.get("SMTP_FROM") or username
    from_name = os.environ.get("SMTP_FROM_NAME", "").strip()
    to_raw = os.environ.get("SMTP_TO") or from_addr
    to_addrs = [a.strip() for a in to_raw.split(",") if a.strip()]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = formataddr((from_name, from_addr)) if from_name else from_addr
    msg["To"] = ", ".join(to_addrs)
    msg.attach(MIMEText(body_text, "plain", "utf-8"))
    msg.attach(MIMEText(body_html, "html", "utf-8"))

    try:
        if use_tls and port == 465:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, context=context) as server:
                server.login(username, app_password)
                server.sendmail(from_addr, to_addrs, msg.as_string())
        else:
            with smtplib.SMTP(host, port) as server:
                server.ehlo()
                if use_tls:
                    server.starttls(context=ssl.create_default_context())
                    server.ehlo()
                server.login(username, app_password)
                server.sendmail(from_addr, to_addrs, msg.as_string())
        log.info("Email elküldve: %s → %s [%s]", from_addr, ", ".join(to_addrs), subject)
    except Exception as exc:
        log.error("Email küldés sikertelen: %s", exc)
        raise


def notify_new_zh(cfg: dict, zh_entry: dict) -> None:
    title = zh_entry.get("title", "?")
    subject_name = zh_entry.get("subject_name", "?")
    timeslots = zh_entry.get("timeslots", [])
    slots_rows = "".join(
        f"<tr><td>{s.get('datetime','?')}</td><td>{s.get('room','—')}</td>"
        f"<td>{s.get('raw_lang','—')}</td></tr>"
        for s in timeslots
    )
    slots_text = "\n".join(
        f"  - {s.get('datetime','?')} | {s.get('room','—')} | {s.get('raw_lang','—')}"
        for s in timeslots
    ) or "  Nincs idősáv"

    html = f"""<html><body>
<h2>Új ZH-kiírás: {subject_name}</h2>
<p><strong>Cím:</strong> {title}</p>
<table border="1" cellpadding="4" cellspacing="0">
  <tr><th>Időpont</th><th>Terem</th><th>Nyelv</th></tr>
  {slots_rows or "<tr><td colspan='3'>Nincs idősáv</td></tr>"}
</table>
<p><em>CooPilot</em></p>
</body></html>"""
    text = f"Új ZH-kiírás: {subject_name}\nCím: {title}\nIdősávok:\n{slots_text}\n"
    _send(cfg, f"[CooSpace ZH] Új kiírás: {subject_name} – {title}", html, text)


def notify_apply_result(cfg: dict, result: "ApplyResult") -> None:
    from .auto_apply import ApplyStatus
    status_label = {
        ApplyStatus.SUCCESS: "Sikeres felvétel",
        ApplyStatus.FAILED: "Sikertelen felvétel",
        ApplyStatus.MANUAL_NEEDED: "Kézi döntés szükséges",
        ApplyStatus.SKIPPED: "Kihagyva (auto_apply=false)",
    }.get(result.status, str(result.status))

    slot_info = ""
    slot_text = ""
    if result.selected_slot:
        s = result.selected_slot
        slot_info = (
            f"<p><strong>Ajánlott idősáv:</strong> {s.get('datetime','?')} | "
            f"Terem: {s.get('room','—')} | Nyelv: {s.get('raw_lang','—')}</p>"
        )
        slot_text = f"Ajánlott idősáv: {s.get('datetime','?')} | Terem: {s.get('room','—')}\n"

    calendar_label = {
        "created": "Naptár-esemény létrehozva",
        "failed": "Naptár-esemény NEM jött létre (a felvétel sikeres)",
        "disabled": "Naptár kikapcsolva",
    }.get(result.calendar_status, result.calendar_status)

    assessment_note = ""
    if result.assessment:
        assessment_note = f"<p><strong>Nyelv:</strong> {result.assessment.confidence_note}</p>"

    html = f"""<html><body>
<h2>{status_label}</h2>
<p><strong>Tárgy:</strong> {result.subject_name} ({result.subject_id})</p>
<p><strong>ZH:</strong> {result.zh_title}</p>
{slot_info}{assessment_note}
<p><strong>Ok:</strong> {result.reason}</p>
{'<p><strong>Hiba:</strong> <code>' + result.error + '</code></p>' if result.error else ''}
<p><strong>Naptár:</strong> {calendar_label}</p>
<p><em>CooPilot</em></p>
</body></html>"""
    text = (
        f"{status_label}\nTárgy: {result.subject_name}\nZH: {result.zh_title}\n"
        f"{slot_text}Ok: {result.reason}\nNaptár: {calendar_label}\n"
    )
    _send(cfg, f"[CooSpace ZH] {status_label}: {result.subject_name}", html, text)


def notify_mode_c_auth_needed(cfg: dict, auth_number: str | None = None) -> None:
    number_block = (
        f"<p>A megjelenő szám az Authenticatorban: <strong style='font-size:2em'>{auth_number}</strong></p>"
        if auth_number else
        "<p>Fogadd el a push értesítést a Microsoft Authenticator appban.</p>"
    )
    number_text = f"Nyomd meg ezt a számot az Authenticatorban: {auth_number}\n" if auth_number else ""
    html = f"""<html><body>
<h2>CooSpace — Authenticator jóváhagyás kell</h2>
{number_block}
<p><em>CooPilot</em></p>
</body></html>"""
    text = f"CooSpace re-auth: Authenticator jóváhagyás szükséges.\n{number_text}"
    _send(cfg, "[CooSpace ZH] Authenticator jóváhagyás szükséges", html, text)


def notify_session_expired(cfg: dict) -> None:
    mode_c = str(os.environ.get("REAUTH_MODE_C",
                                cfg.get("reauth", {}).get("mode_c_enabled", False))
                 ).lower() not in ("false", "0", "no", "")
    if mode_c:
        extra_html = "<p>C-módú re-auth automatikusan megkísérelhető — fogadd el az Authenticator push-t ha érkezik.</p>"
        extra_text = "C-módú re-auth automatikusan megkísérelhető — fogadd el az Authenticator push-t ha érkezik.\n"
    else:
        extra_html = "<p>Futtasd a belépési szkriptet: <code>python -m src.login</code></p>"
        extra_text = "Futtasd: python -m src.login\n"

    html = f"""<html><body>
<h2>CooSpace session lejárt</h2>
{extra_html}
<p><em>CooPilot</em></p>
</body></html>"""
    text = f"CooSpace session lejárt.\n{extra_text}"
    _send(cfg, "[CooSpace ZH] Session lejárt — kézi bejelentkezés kell", html, text)


def notify_reauth_success(cfg: dict) -> None:
    html = """<html><body>
<h2>CooSpace re-auth sikeres</h2>
<p>A C-módú automatikus újrabelépés sikerült. A polling folytatódik.</p>
<p><em>CooPilot</em></p>
</body></html>"""
    text = "CooSpace re-auth sikeres. A polling folytatódik.\n"
    _send(cfg, "[CooSpace ZH] Re-auth sikeres", html, text)


def notify_calendar_error(cfg: dict, result: "ApplyResult", error: str) -> None:
    html = f"""<html><body>
<h2>Naptár-esemény nem jött létre</h2>
<p>A ZH felvétele <strong>sikerült</strong>, de a naptárazás hibázott:</p>
<pre>{error}</pre>
<p>Tárgy: {result.subject_name} | ZH: {result.zh_title}</p>
<p><em>CooPilot</em></p>
</body></html>"""
    text = f"Naptár-hiba (ZH felvétel SIKERES).\nHiba: {error}\n"
    _send(cfg, f"[CooSpace ZH] Naptár-hiba: {result.subject_name}", html, text)
