# SafeSewer backend (FastAPI)

The shared API for the SafeSewer website, the cleaner app and the DRP/SHI module.
It follows the data contract in the project folder (`contracts/data-contract-v0.1.md`, currently at v0.2).

**Status:** this is a demo prototype. All 4 demo manholes (MH-PN-003 -> 001 -> 002 -> 004) are **simulated** right now, and every simulated reading,
alert and report is flagged `simulated: true`. Nothing has been tested with real hardware yet.

## Login and roles
Every endpoint needs `Authorization: Bearer <token>`, except `/health`, the two login endpoints, `GET /config/limits`, and `POST /readings` (which uses `X-Device-Key`).
- **Website (admin / supervisor):** `POST /api/v1/auth/admin/login {username, password}` returns `{token, user:{id,name,username,role}}`. The first admin comes from `ADMIN_USERNAME` / `ADMIN_PASSWORD`. If no password is set, a random one is printed once in the server log.
- **Cleaner app (worker):** `POST /api/v1/auth/login {phone, pin}` returns `{token, worker}`. The demo worker is 9876543210 / 1234.
- A missing or bad token gets **401**, and a logged-in user without the right role gets **403**.
- **Workers can:** see every manhole's alert status (safety info, without SHI/DRP scores), see their own profile and tasks, accept or finish their own tasks, check in, press SOS, and acknowledge alerts only for manholes they have an open task at.
- **Everything else is admin/supervisor only:** creating tasks, simulator control, emergencies list and resolve, audit, exports, devices, analytics, SMS test and reading history.
- The audit log always records the logged-in user from the token, never a name sent in the request body.

## Hardware (2-node LoRa baseline, 16 Dec)
NODE_1 (SS-PN-001) sends over LoRa to NODE_2 (SS-PN-002). NODE_2 posts both readings over WiFi, either with `POST /readings/batch` or as two `POST /readings` calls.
On NODE_1's reading it uses its own `X-Device-Key` and adds `"relayed_by": "SS-PN-002"`. The first real (`simulated:false`) reading from a device stops the simulator for that manhole.
Change `DEVICE_KEYS` on Render before real nodes post. The defaults are in this public repo.

## Safety rules built into the code
- MQ-136, MQ-7 and MQ-4 values are raw ESP32 ADC counts (0 to 4095). They show trends, **not ppm**.
- Alarm limits are fixed numbers in `app/config.py`. They are never learned or changed automatically.
- The API never says that a manhole is safe. Every alert carries: "Do not enter. Follow your supervisor and use a certified gas detector."
- A check-in only records arrival. It is not permission to enter.

## Run locally
```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```
Open http://localhost:8000/docs for the interactive API page.

### Use Supabase (PostgreSQL)
1. Create a free project at supabase.com. Pick the Mumbai (ap-south-1) region and save the database password.
2. Click **Connect**, then copy the **Session pooler** connection string. It works on normal IPv4 WiFi.
3. In `.env`, set `DATABASE_URL=` to that string, put your password in it, and add `?sslmode=require` at the end.
4. Start the backend. On first start it creates the tables. The API is ready straight away, and 14 days of simulated history load in the background using fast COPY. Watch for the "Backfilled ..." log line.

Never commit `.env`. Each teammate keeps their own copy. That starting history takes about 40 MB, and each later day adds about 3 MB at 30-second readings, which is well under the free 500 MB.

To reset the demo data, run `drop schema public cascade; create schema public;` in Supabase's SQL editor, then restart.

## Simulated history and DRP/SHI
On an empty database, the backend fills in `SEED_HISTORY_DAYS` (default 14) days of **simulated** history, using the DRP/SHI team's generator.
This history skips the alert rules, so no old alerts appear. Startup takes about 5 seconds on SQLite.
The DRP/SHI module, vendored in `safesewer_analytics/` (owned by Rushikesh, do not edit here), runs every `SCORES_EVERY_S` seconds (default 60).
Its results are stored the same way as `POST /manholes/{id}/scores`.
If you change the database tables, delete `safesewer.db`. There are no migrations yet.

## Demo scenarios (simulator)
```bash
curl -X POST localhost:8000/api/v1/sim/scenario -H "content-type: application/json" \
     -d '{"scenario":"blockage","manhole_id":"MH-PN-002"}'
```
The scenarios are `normal`, `blockage`, `gas_rise` and `rain_surge`. For a short video, set `STAGNANT_WINDOW_MIN=2` in `.env` so that "not draining" alerts appear within minutes.

## Main endpoints (all under `/api/v1`)
| Area | Endpoints |
|---|---|
| Readings | `POST /readings`, `POST /readings/batch` (header `X-Device-Key`; NODE_2 relays NODE_1 with `relayed_by`) |
| Manholes | `GET /manholes`, `GET /manholes/{id}`, `GET /manholes/{id}/readings` (returns `{manhole_id, simulated, readings}`) |
| DRP/SHI | `GET /manholes/{id}/water-level` (14 days by default; null = failed reading), `POST`/`GET /manholes/{id}/scores` (stored and returned as-is) |
| Alerts | `GET /alerts?status=open`, `POST /alerts/{id}/ack` `{by}` |
| App | `POST /auth/login`, `GET /auth/me`, `GET /workers`, `GET /workers/{id}`, `POST /workers/{id}/push-token`, `GET /tasks?worker_id=`, `POST /tasks`, `POST /tasks/{id}/accept`, `POST /tasks/{id}/done`, `POST /checkins`, `POST /emergency`, `GET /emergencies`, `POST /emergencies/{id}/resolve` |
| Analysis | `GET /network/first-change`, `GET /methane/hotspots`, `GET /methane/events`, `GET /compare?manhole_id=&before=FROM/TO&after=FROM/TO`, `GET /suggestions` |
| Admin | `GET /devices`, `GET /audit`, `POST /audit`, `GET /config/limits`, `GET /deliveries`, `GET /export.csv`, `GET /report.pdf` |
| Demo | `POST /sim/scenario`, `GET /sim/status` |

## Alert rules (fixed)
| Type | Rule |
|---|---|
| gas_rise | Any MQ reading rises 300 ADC counts above that manhole's baseline (warning) or 700 (danger). Baseline = median of the first 10 warm readings. |
| water_rise | Water at 60% of the manhole depth (warning) or 80% (danger) |
| water_stagnant | Water at 40% depth or more, and it changed less than 2 cm over the stagnant window (30 min by default) |
| gas_and_stagnant | gas_rise and water_stagnant at the same time (danger) |
| device_offline | No reading for 25 min (nodes send every 10 min) |
| gas_sensor_saturated | Firmware health says an MQ sensor is stuck at its maximum: possible very high gas (danger, even when not warmed up) |
| low_battery | 2S pack below 6.8 V (info) |

## SMS (free: an Android phone as the SMS sender)
The team decided on 11 Dec to send SMS from the server, and to keep it free. The backend sends each SMS through the open-source **SMS Gateway for Android** app (sms-gate.app).
That app runs on a team phone and sends from the phone's own SIM, so the cost is whatever the SIM plan charges for SMS. Most Indian plans include free SMS each day.

1. On a spare Android phone with a SIM, install "SMS Gateway for Android" from sms-gate.app or the Play Store.
2. Turn on **Local Server**, tap Start, and note the phone's local IP, username and password.
3. Connect the phone and the laptop to the same WiFi or hotspot.
4. In `.env`, set:
   ```
   SMS_PROVIDER=android
   SMS_GATEWAY_URL=http://<phone-ip>:8080/message
   SMS_GATEWAY_USER=<username>
   SMS_GATEWAY_PASS=<password>
   SUPERVISOR_PHONE=+91XXXXXXXXXX
   ```
5. Restart, run `curl -X POST localhost:8000/api/v1/sms/test`, and check `GET /api/v1/deliveries`.

If the phone and the laptop can't share a network, use the app's **Cloud Server** mode instead. Set `SMS_GATEWAY_URL=https://api.sms-gate.app/3rdparty/v1/message` with the cloud credentials the app shows.
The paid alternative is `SMS_PROVIDER=fast2sms` with `FAST2SMS_API_KEY`. `SMS_PROVIDER=console` only logs messages and sends nothing.

Each SMS is sent in the background, so a slow SMS never delays sensor data. Each attempt is recorded as queued, then sent or failed.
Who gets an SMS: the supervisor for every warning or danger alert, and every worker as well for danger alerts. Alerts are de-duplicated, so a condition that stays on doesn't send repeated SMS.

## Tests
```bash
pytest -q
```
