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
- **Google Calendar eseményt** hoz létre sikeres felvétel után
- **Logol** napi bontásban: `logs/YYYY/mm/dd_coospace.log`

## Technológiák

| Réteg | Eszköz |
|---|---|
| BGE login | Playwright (Chromium) + Microsoft OAuth |
| Session kezelés | `storage_state.json` (cookie perzisztencia) |
| ZH-figyelés | BGE CooSpace REST API (`/api/scenes/...`) |
| Email | SMTP STARTTLS (Gmail app-jelszóval) |
| Naptár | Google Calendar API (OAuth2 refresh token) |
| Futtatás | Python asyncio polling loop |
| Infrastruktúra | Docker + docker-compose |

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
├── secrets/                # gitignorált (google_credentials.json, token)
├── data/                   # gitignorált (storage_state.json, state.json)
└── logs/                   # gitignorált (napi log fájlok)
```

## Gyors áttekintés

A rendszer indításához szükséges:

1. **BGE login** — egyszeri interaktív bejelentkezés, session hónapokig él
2. **SMTP konfig** — Gmail app-jelszó a `.env`-ben
3. **Google Calendar** — OAuth token egyszeri generálás (opcionális)
4. **Tárgylista** — `config/subjects.json` kitöltése scene ID-kkal

Részletes lépések: `RUNBOOK.md` (privát, nincs a repóban).

## Konfiguráció

Minden érzékeny adat `.env` fájlban — soha nem kerül verziókezelőbe.  
Minta: `.env.example`

A figyelt kurzusok: `config/subjects.json`  
A CooSpace scene ID az URL-ből olvasható le: `https://cs5.uni-bge.hu/Scenes/{ID}`

## Megjegyzések

- Az auto-apply **konzervatív**: bizonytalan nyelv esetén csak emailt küld
- A session lejáratakor email értesítés jön, re-auth kézi (`python -m src.login`)
- Az auto-apply POST hívás az első nyitott slot megjelenésekor verifikálható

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
  and time preference (configurable late-afternoon window)
- **Creates a Google Calendar event** on successful registration
- **Writes daily logs** to `logs/YYYY/mm/dd_coospace.log`

#### How it works

BGE CooSpace exposes a REST API (`/api/scenes/{id}`) that returns each
course's content tree. Containers with `canApply: true` are exam registration
points; a follow-up call to `/api/scenes/{id}/container/{cid}/availabletools`
returns the individual time slots with their open/closed state.
CooPilot polls these endpoints, diffs against the last known state, and acts
on anything new.

No DOM scraping — pure API, no fragile CSS selectors.

#### Stack

| Layer | Tool |
|---|---|
| BGE login | Playwright (Chromium) + Microsoft Azure AD OAuth |
| Session persistence | `storage_state.json` (cookie storage) |
| Exam slot monitoring | BGE CooSpace REST API |
| Email | SMTP STARTTLS (Gmail app password) |
| Calendar | Google Calendar API (OAuth2 offline refresh token) |
| Runtime | Python `asyncio` polling loop |
| Infrastructure | Docker + docker-compose |

#### Configuration

All secrets live in a `.env` file that is never committed.  
See `.env.example` for the full list of required variables.

Watched courses are listed in `config/subjects.json` — each entry needs the
CooSpace scene ID from the URL: `https://cs5.uni-bge.hu/Scenes/{ID}`

#### Notes

- Auto-apply is **conservative**: if language matching is uncertain the system
  only sends an email and waits for manual action
- When the session expires an email notification is sent; re-auth is done by
  running `python -m src.login` once (headed Chromium + Microsoft Authenticator)
- Tested on BGE (Budapest Business University) CooSpace; should work with any
  Hungarian university on the same platform — set `COOSPACE_BASE_URL` to your
  institution's CooSpace URL
