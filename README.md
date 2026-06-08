# CooPilot — CooSpace ZH-értesítő és auto-apply

Automatikusan figyeli a CooSpace rendszerben megjelenő ZH-kiírásokat,
email-értesítőt küld, és opcionálisan automatikusan felveszi a megfelelő
időpontot — késő délutáni preferenciával, nyelv-egyeztetéssel.

BGE CooSpace-en tesztelve (`cs5.uni-bge.hu`), de elvileg minden olyan magyar
egyetemmel kompatibilis, amelyik a CooSpace platformot használja.

> **English summary below** — [jump to English section](#english)

---

## Mit csinál?

- **Figyeli** a beállított CooSpace kurzusokat 5 percenként
- **Email értesítést** küld, ha új ZH-jelentkezési lehetőség jelenik meg
- **Automatikusan felveszi** a ZH-t, ha az időpont és a nyelv megfelel a konfignak
- **Google Calendar eseményt** hoz létre sikeres felvétel után (opcionális, személyenként)
- **Logol** napi bontásban: `logs/YYYY/mm/dd_coospace.log`

## Technológiák

| Réteg | Eszköz |
|---|---|
| BGE login | Playwright (Chromium) + Microsoft Azure AD OAuth |
| Session kezelés | `storage_state.json` (cookie perzisztencia) |
| ZH-figyelés | BGE CooSpace REST API (`/api/scenes/...`) |
| Email | SMTP STARTTLS (Gmail app-jelszóval) |
| Naptár | Google Calendar API (OAuth2 refresh token) |
| Futtatás | Python asyncio + Docker + cron |

## Projekt struktúra

```
coospace/
├── src/
│   ├── main.py             # belépési pont, polling loop, napi logolás
│   ├── scraper.py          # CooSpace REST API → nyitott ZH-slot-ok
│   ├── auto_apply.py       # automatikus ZH-felvétel POST API-val
│   ├── login.py            # BGE Microsoft bejelentkezés, session check
│   ├── notifier.py         # SMTP email értesítők
│   ├── calendar_client.py  # Google Calendar API
│   ├── diff.py             # állapotkövetés (új vs. ismert kiírások)
│   ├── language_matcher.py # hu/en nyelv-egyeztetés, slot-kiválasztás
│   └── config_loader.py    # settings.json + env + secrets kezelés
├── config/
│   ├── settings.json       # URL-ek, polling, preferenciák
│   └── subjects.example.json
├── secrets/                # gitignorált (google_credentials.json, token-ek)
├── data/                   # gitignorált (storage_state*.json, state.json)
└── logs/                   # gitignorált (napi log fájlok)
```

## Bejelentkezés (session setup)

### Kézi belépés (alap)

```bash
python -m src.login          # 1. felhasználó
python -m src.login --user 2 # 2. felhasználó
```

Megnyílik egy Chromium ablak → BGE Microsoft email + jelszó + Authenticator push.

### C mód — félautomata headless re-auth

Ha `REAUTH_MODE_C=true` van a `.env`-ben:

```bash
# .env:
# REAUTH_MODE_C=true
# MS_USERNAME=neptunkod@uni-bge.hu   → 1. felhasználó
# MS_PASSWORD=...
# MS_USERNAME_2=neptunkod2@uni-bge.hu → 2. felhasználó
# MS_PASSWORD_2=...

python -m src.login          # headless, csak telefon Authenticator push kell
python -m src.login --user 2
```

A script kitölti az email + jelszó mezőket, emailben elküldi az MFA kódot,
és vár a telefon jóváhagyásra (max 3 perc). Szerveren is fut, display nem kell.

### Session ellenőrzés és frissítés

```bash
python -m src.login --check          # 1. felhasználó session ellenőrzés
python -m src.login --check --user 2 # 2. felhasználó

# Docker: session frissítés után be kell másolni
python -m src.login --user 1
docker cp data/storage_state.json coospace-monitor:/data/storage_state.json

python -m src.login --user 2
docker cp data/storage_state_2.json coospace-monitor:/data/storage_state_2.json
```

## Konfiguráció

Minden érzékeny adat `.env` fájlban — soha nem kerül verziókezelőbe.
Minta: `.env.example`

A figyelt kurzusok: `config/subjects.json`
A CooSpace scene ID az URL-ből: `https://cs5.uni-bge.hu/Scenes/{ID}`

## Megjegyzések

- Az auto-apply **konzervatív**: bizonytalan nyelv esetén csak emailt küld
- Session lejártakor email értesítés jön; re-auth: `python -m src.login [--user 2]`
- Docker indítás után a session fájlokat `docker cp`-vel kell a volume-ba másolni

---

## English

<a name="english"></a>

### CooPilot — CooSpace Exam Slot Monitor & Auto-Registrar

CooPilot watches your CooSpace courses for new exam (ZH) registration
slots, sends you an email the moment one opens up, and can automatically
register you for the best available slot — preferring late-afternoon times
and matching the language of your course section.

Tested on BGE CooSpace (`cs5.uni-bge.hu`). Should be compatible with any
Hungarian university running the same CooSpace platform — just point
`COOSPACE_BASE_URL` at your institution's instance.

#### What it does

- **Polls** your configured BGE CooSpace scenes every 5 minutes via the REST API
- **Sends an email** as soon as a new open registration slot appears
- **Auto-registers** you for the slot that best matches your language preference
  and late-afternoon time window (configurable)
- **Creates a Google Calendar event** on successful registration (per-user, optional)
- **Writes daily logs** to `logs/YYYY/mm/dd_coospace.log`

#### How it works

BGE CooSpace exposes a REST API (`/api/scenes/{id}`) that returns each
course's content tree. Containers with `canApply: true` are exam registration
points; a follow-up call to `/api/scenes/{id}/container/{cid}/availabletools`
returns the individual time slots with their open/closed state.
CooPilot polls these endpoints, diffs against the last known state, and acts
on anything new.

No DOM scraping — pure API, no fragile CSS selectors.

#### Authentication — Mode C (semi-automatic re-auth)

With `REAUTH_MODE_C=true`, the script fills in the Microsoft email and password
automatically (headlessly, no display needed). It then emails you the
Authenticator number and waits up to 3 minutes for you to approve the
push notification on your phone. Supports two independent users
(`MS_USERNAME` / `MS_USERNAME_2`), each with their own session file.

#### Stack

| Layer | Tool |
|---|---|
| BGE login | Playwright (Chromium) + Microsoft Azure AD OAuth |
| Session persistence | `storage_state.json` (cookie storage, per-user) |
| Exam slot monitoring | BGE CooSpace REST API |
| Email | SMTP STARTTLS (Gmail app password) |
| Calendar | Google Calendar API (OAuth2 offline refresh token, per-user) |
| Runtime | Python `asyncio` + Docker + cron |

#### Configuration

All secrets live in a `.env` file that is never committed.
See `.env.example` for the full list of required variables.

Watched courses are listed in `config/subjects.json` — each entry needs the
CooSpace scene ID from the URL: `https://cs5.uni-bge.hu/Scenes/{ID}`

#### Notes

- Auto-apply is **conservative**: if language matching is uncertain the system
  only sends an email and waits for manual action
- When the session expires an email notification is sent; re-auth runs
  `python -m src.login [--user 2]` (headed or headless C mode)
- After Docker restart, copy updated session files with `docker cp`
- Tested on BGE (Budapest Business University); should work with any
  Hungarian university on the same CooSpace platform
