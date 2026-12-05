# Environment settings audit (ticket #145)

Every place non-test code reads the container environment, found by searching `os.environ` and `getenv` in all `.py` files, then checking `Dockerfile`, `docker-compose.yml`, `unraid-template.xml` and `README.md` for documented variables. The Admin prefers settings in the panel (and the bot's /admin where it fits) over Docker settings.

## Environment-only settings

| Variable | What it does | Default | Verdict | Reason |
|---|---|---|---|---|
| `TRUSTED_PROXIES` | Comma-separated IPs/CIDRs of reverse proxies whose `X-Forwarded-For` / `X-Forwarded-Proto` headers are believed. Read at `bot/app.py:582` and `bot/app.py:1338`, parsed at `auth_util.py:294`, used for the Secure cookie flag and the client IP (`auth_util.py:316`, `webui.py:4467`). | empty, so the headers are ignored | move to panel | A bad or empty list never makes the panel unreachable by itself: the headers are just ignored, so the Secure flag stays off and the client IP is the socket peer (`auth_util.py:294-306, 336, 400-404`). Behind a proxy that makes every client share one login-throttle address, so a new browser without the known-device cookie can be locked out by anyone's failed logins (`webui.py:2462-2467`, `README.md:269-277`); that is already true of today's empty default, and once the setting is in the panel a signed-in Admin can fix it there. It is currently the one env value an Admin has to set in Docker after install. Draft ticket 1. |
| `WEBHOOK_PORT` | Port the one HTTP server listens on, `bot/app.py:1380`. | `8765` | stays in env | Needed before the panel exists; a wrong value in the panel could make the panel unreachable. The container port mapping sets the outside port anyway. |
| `WEBHOOK_BIND` | Address the HTTP server binds to, `bot/app.py:1381`. | `0.0.0.0` | stays in env | Needed before the panel exists; a bad value (for example loopback only) would lock the Admin out of the panel. |
| `DATA_DIR` | Folder holding `settings.json`, the session secret and the key, `bot/app.py:1377`. | `/data` | stays in env | The panel's settings live inside it, so it must be known first. |
| `STORE_PATH` | Path of the user mappings database, `bot/app.py:1378`. | `<DATA_DIR>/mappings.sqlite` | stays in env | Opened before the panel starts (`bot/app.py:1388`); a path change would hide all Links. |
| `PLEX_CLIENT_ID_PATH` | File holding the Plex client id, `bot/app.py:1390`. Not mentioned in the README. | `<DATA_DIR>/client_id` | stays in env | A file location read at startup, before the panel exists; no reason an Admin would change it. |
| `ENCRYPTION_KEY_PATH` | File the Plex-token key is loaded from or created in, `bot/app.py:1293`. Not mentioned in the README. | `<DATA_DIR>/encryption.key` | stays in env | A file location read before the panel exists; a wrong path would make a new key and break every Link. |
| `USHER_ENCRYPTION_KEY` (also the pre-rename name, `store.py:129-130`) | Fernet key that encrypts stored Plex tokens; overrides the key file, `store.py:129-135`. | unset, key file used | stays in env | A secret kept apart from the data on purpose: storing it in `settings.json` or the panel would sit it next to the data it protects (ADR 0004 covers backups carrying the key). A wrong value breaks every Link and exits at start (`store.py:139-143`). |
| `TZ` | The container's own time zone, used when the Admin has not chosen a zone, `local_time.py:47`. | unset, system local time | stays in env | The panel already has its own zone choice on the Messages to Users page (`webui.py:1568-1577`); `TZ` is only the OS-level fallback and also affects log timestamps, which the panel cannot reach. |

## Already in the panel (env value is only a first-run default)

`settings.py:3-5` and `settings.py:369-396` seed these from the environment when `settings.json` is missing or unreadable, and `bot/app.py:1273-1286` fills a blank bot token or Admin id at start. After first run the panel's value wins (ADR 0005). They are not env-only, so they need no ticket.

| Variable | Panel home / note |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Telegram page (`/admin/telegram`, `webui.py:4479`) |
| `ADMIN_TELEGRAM_ID` | Telegram page |
| `SEERR_URL`, `SEERR_API_KEY`, `SEERR_PUBLIC_URL` | Seerr page (`webui.py:4483`) |
| `USHER_PUBLIC_URL` (also the pre-rename name) | panel settings, seeded at `settings.py:386-387` |
| `RADARR_URL`, `RADARR_API_KEY` | Radarr page (`webui.py:4484`) |
| `SONARR_URL`, `SONARR_API_KEY` | Sonarr page (`webui.py:4485`) |
| `ALLOWED_AUTOFIX_TELEGRAM_IDS` | Auto-fix page (`webui.py:4489`) |
| `USHER_WEBHOOK_SECRET` (also the pre-rename name) | Seerr page; auto-generated if blank (`settings.py:354-365`) |

## Counts

Distinct variables read: 21 (9 environment-only, 12 already first-run defaults), not counting the pre-rename aliases. Verdicts for the 9: 1 move to panel, 8 stay in env. The Unraid template declares only two variables, `USHER_ENCRYPTION_KEY` and `TRUSTED_PROXIES` (`unraid-template.xml:66,68`); both are read.

Follow-up ticket for the one mover: `TRUSTED_PROXIES`, drafted separately.
