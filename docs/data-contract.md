# SafeSewer data contract v0.3 (DRAFT, not agreed yet)

Live code: https://github.com/sewersafey-cyber/safesewer-backend (interactive docs at `/docs` when running).

v0.3 (11 Dec):
- 4 demo manholes: MH-PN-003 -> 001 -> 002 -> 004, all simulated.
- `GET /manholes` items now carry `area`, `upstream[]`, `downstream[]`, `status` (no_alert/warning/danger/offline), `last_seen`, `shi_score`, `drp_score` and the full `scores`.
- `GET /manholes/{id}/readings` returns `{manhole_id, simulated, readings:[...]}`.
- Alerts also have `sensor` and `condition_cleared_at`. `GET /alerts` accepts `manhole_id=`.
- `GET /compare?manhole_id=&before=FROM/TO&after=FROM/TO` returns water avg/peak, minutes above warning, recovery events/avg/not achieved, and MQ averages.
- `GET /network/first-change` returns `{event_window, first, order:[{manhole_id, first_change_at, metric, delta, unit}], links:[{from,to}], note}`.
- New: `GET /workers`, `POST /emergencies/{id}/resolve`, `GET /tasks?manhole_id=`, `POST /audit {action,target,detail}`, `GET /config/limits`.
- 14 days of simulated history are seeded on startup, and DRP/SHI runs inside the backend every 300 s.
- HARDWARE BASELINE (v0.5, 16 Dec): 2 nodes, no separate gateway. NODE_1 = SS-PN-001 at MH-PN-001 (LoRa 433 MHz, TX only, deep sleep). NODE_2 = SS-PN-002 at MH-PN-002 (receives LoRa, uploads both nodes over WiFi HTTPS). Readings arrive every 10 min, after the sensor rail has been on for about 50 s.
  - NODE_2 uploads NODE_1's packet with **its own key** and adds `"relayed_by": "SS-PN-002"`, plus optional `lora_rssi_dbm` and `lora_snr_db`. Without relayed_by, a key only works for its own device.
  - `POST /readings/batch {"readings":[...up to 20]}` sends both nodes in one HTTPS call. The reply is `{ok, results:[{device_id, seq, ok, duplicate, alerts} or {ok:false, error}]}`, and one bad item doesn't block the others.
  - `battery_v` = 2S pack voltage (6.0 to 8.4 V). Low battery is below 6.8 V. Offline means no reading for 25 min. The not-draining window is 30 min.
  - `seq` must survive deep sleep (keep it in RTC memory or NVS). The backend ignores a repeated seq and counts gaps as missed readings.
  - `ts`: use GPS time if there's a fix, otherwise leave it out and the server uses arrival time. NODE_1's clock may drift.
  - The first `simulated:false` reading from a device switches the simulator off for that manhole.
- REAL DATA ONLY (v0.7, 19 Dec): only MH-PN-001 (NODE_1, SS-PN-001) and MH-PN-002 (NODE_2, SS-PN-002, gateway) exist. The simulator and generated history are removed, and `POST /sim/scenario` is gone. `GET /sim/status` always returns `enabled:false`. Manhole `lat`/`lon` may be **null** and are set from the node's latest GPS fix. `PATCH /manholes/{id}` (staff) sets name, area, depth_cm, lat, lon and downstream_id. Old simulated rows are deleted on start. The current firmware link is ESP-NOW. NODE_2 posts NODE_1's packet to `POST /readings` with relayed_by and puts the ESP-NOW RSSI in `lora_rssi_dbm`.
- HEALTH (v0.6, 18 Dec): every reading may carry `"health": {"mq136","mq7","mq4": ok|warming|fail|saturated, "ultrasonic","aht20": ok|fail, "gps": ok|no_fix|fail, "gps_sats": int, "lora": ok|fail, "boot_count": int}`. The backend stores it per reading and as the latest per device: `GET /devices` gives `health` and `health_at`, `GET /manholes` gives `device_health`, and readings give `health`. Unknown values are stored, never rejected. Any MQ reported `saturated` raises a **danger** alert `gas_sensor_saturated` (message_key `alert.gas_sensor_saturated.danger`), even when gas_warm is false. No reading for 25 min = the existing offline status.
- SECURITY CHECK (v0.11, 21 Dec): `GET /config/security` (staff) -> {device_keys_default, sms_provider, sms_ready, supervisor_phone_set, app_secret_set, admin_password_set}, never values; also logged as warnings at startup. /sms/status adds supervisor_phone_set. /auth/admin/login returns 429 after 10 wrong tries per username or per IP in 15 min. Supervisor SMS always go to SUPERVISOR_PHONE plus the worker's own supervisor_phone only if it is a real number; worker objects show the effective supervisor_phone.
- SIGN-UP, BLOCKING, DATABASE PAGE (v0.10, 21 Dec): `POST /auth/signup {name, phone (10 digits), pin 4-6 digits, lang mr|hi|en, supervisor_phone?}` (no token) -> same as /auth/login `{token, worker}`; 409 phone already registered; 429 after 5 sign-ups per IP per hour; SMS to SUPERVISOR_PHONE "SAFESEWER: NEW CLEANER SIGNED UP - NAME (W-00x, phone). BLOCK IN DASHBOARD IF UNKNOWN."; audit `worker_signup`. Worker objects add `active`, `source` (admin|self_signup), `created_at`. `PATCH /workers/{id} {active:false}` blocks: login and existing tokens get 403. /auth/login returns 429 after 10 wrong PINs per phone in 15 min. `GET /db/recent?table=site_visits|visit_locations|emergencies|sms_deliveries|workers|alerts|audit|sensor_readings&limit=50` (staff, max 200) -> {table, columns, rows} newest first, stored columns as-is (ISO times); workers never include pin_hash/push_token; sms_deliveries mask phone digits in `to` and `body`.
- LOCATION, SMS STATUS, WORKER ADMIN (v0.9, 21 Dec): `POST /site-visits/{visit_id}/location {lat, lon, accuracy_m?, ts?, source: gps|network|last_known}` (worker, own open visit; 409 if closed; at most 1 point per 15 s, extras return 200 with stored:false). Trail in table `visit_locations`; site_visits keeps last_lat, last_lon, last_accuracy_m, last_location_at, and visit objects add those plus `distance_m` from the manhole (null if either has no location). `GET /site-visits/{id}/locations` (staff) -> [{ts, lat, lon, accuracy_m, source}]. `GET /sms/status` (staff) -> {provider, ready, gateway_url_set, user_set, pass_set, fast2sms_key_set, last_delivery:{status, at, error}|null}, never the secrets. `POST /workers {id? (W-001 style, auto if missing), name, phone, pin (4-6 digits), lang mr|hi|en, supervisor_phone?}`, `PATCH /workers/{id}` (any of those, pin optional, stored hashed), `POST /workers/{id}/test-sms` -> {id, to, status, body}. Phone numbers are unique across workers (409). SMS to numbers in SMS_BLOCKED_NUMBERS (default the seeded 9876543210 and 0000000000) is never sent: status `blocked_demo_number`.
- SITE VISITS (v0.8, 21 Dec): new table `site_visits` (id, worker_id, manhole_id, task_id, checkin_at, checkin_lat/lon, expected_out_at, checkout_at, status on_site|out|overdue, source qr|manual, created_offline). `POST /checkins {manhole_id, task_id?, ts?, lat?, lon?, expected_out_at? (default +45 min, clamped 5 min-8 h), source?, created_offline?}` (worker id from token; staff may pass worker_id) opens a visit, or returns the open one if the same manhole is scanned again; checking in elsewhere closes the old visit. Response: `{ok, visit_id, worker_id, worker_name, worker_phone, manhole_id, task_id, checkin_at, checkin_lat, checkin_lon, expected_out_at, checkout_at, status, minutes_on_site, source, created_offline, manhole:{name,status,lat,lon,open_alerts,latest}, open_alerts:[...], note, safety}`. `POST /checkins/{visit_id}/checkout {ts?}`. `GET /site-visits/mine` (worker) -> `{visit or null, open_alerts}`. `GET /site-visits?status=on_site|overdue|out|open|all&since=&manhole_id=&limit=` (staff) -> list of visit objects. Every 30 s: on_site past expected_out_at -> status overdue, danger alert `worker_overdue` (message_key alert.worker_overdue.danger, closed on checkout, only staff can ack) and SMS to supervisor. Warning/danger alert at a manhole with an open visit -> short SMS to that cleaner ("⚠ SAFESEWER DANGER - MH-PN-001: GAS HIGH. IF INSIDE, COME OUT NOW. DO NOT GO DOWN. CALL SUPERVISOR."; sensor offline: "... SENSOR NOT REPORTING. IF INSIDE, COME OUT. CALL SUPERVISOR."); when all warning/danger alerts there close -> "SAFESEWER - MH-PN-001: READINGS BACK TO NORMAL. ASK YOUR SUPERVISOR BEFORE GOING DOWN." `POST /emergency {manhole_id?, ts?, lat?, lon?}`: missing manhole/location filled from the open visit (then manhole GPS); response adds manhole_id, lat, lon. `GET /emergencies` items add worker_name, worker_phone. The old worker_checkins table is no longer written.
- AUTH (v0.4, 12 Dec): every endpoint needs `Authorization: Bearer <token>`, except /health, the logins, GET /config/limits, and POST /readings (X-Device-Key). No/bad token = 401, wrong role = 403. Admin login: `POST /auth/admin/login {username, password}` returns `{token, user:{id,name,username,role:"admin"|"supervisor"}}`. GET /auth/me returns the worker object for a worker token, or `{user}` for a staff token. Workers: all manhole statuses (no scores), their own profile and tasks, accept/done their own tasks, checkins, emergency, and ack only for manholes where they have an open task. Everything else is staff only. Audit actor = the token user.
- Worker login: `POST /auth/login {phone, pin}` returns `{token, worker:{id,name,phone,lang,supervisor_phone}}`, or 401 if wrong. `GET /auth/me` with `Authorization: Bearer <token>`. PINs are stored hashed (PBKDF2). Demo: W-001, 9876543210 / 1234. For the demo, the other endpoints do not require the token yet.

v0.2: added workers, tasks, QR check-in, emergency and push (for the cleaner app).

Shared by: website (Nandkishor), cleaner app (Ayush), DRP/SHI (Rushikesh), shared backend (owner not confirmed).
Hardware is paused: both nodes are fed by a backend simulator for now, flagged `simulated: true`. Real ESP32s use the same payload later.
Status: draft for the team to review. Nothing here is built or tested yet.

## 1. IDs

| Thing | Format | Demo values |
|---|---|---|
| Device (the box) | `SS-PN-###` | `SS-PN-001`, `SS-PN-002` (both simulated for now) |
| Manhole (the place) | `MH-PN-###` | `MH-PN-001` (upstream), `MH-PN-002` (downstream) |

A device is installed at one manhole. If a box is moved, only the mapping changes, so history stays with the manhole.

## 2. Reading payload (simulator or ESP32 -> backend, every 30 s)

`POST /api/v1/readings`  header `X-Device-Key: <per-device secret>`

```json
{
  "device_id": "SS-PN-001",
  "seq": 1842,
  "ts": "2026-12-11T10:53:00Z",
  "simulated": false,
  "fw": "0.3.0",
  "gas_raw": { "mq136": 812, "mq7": 455, "mq4": 1290 },
  "gas_warm": true,
  "water_distance_cm": 63.4,
  "temp_c": 27.8,
  "rh_pct": 81.2,
  "gps": { "lat": 18.5308, "lon": 73.8474, "fix": true },
  "battery_v": 3.92,
  "rssi_dbm": -67,
  "uptime_s": 5321
}
```

Rules:
- `gas_raw` = raw ESP32 ADC counts (0 to 4095). Never ppm. Labels on screens say "gas trend", not "concentration".
- `gas_warm` = false during MQ warm-up. Backend stores those readings but does not alert on them.
- `water_distance_cm` = sensor to water surface. Backend converts to water level using the manhole depth. Small distance = high water.
- `seq` counts up on each send. Backend uses it to drop duplicates and spot missed readings.
- `ts` may be missing if no GPS/NTP time. Backend then uses arrival time and marks it.
- `simulated: true` for any fake node. Dashboard and app must show a "SIMULATED" tag.
- Any field the sensor failed to read is sent as `null`, never 0.

Backend reply: `{ "ok": true, "alerts": [ ...any new alerts for this manhole... ] }` so the box can beep locally.

## 3. Alert object (backend -> dashboard, app, SMS)

```json
{
  "id": "AL-000123",
  "manhole_id": "MH-PN-002",
  "type": "gas_rise | water_rise | water_stagnant | gas_and_stagnant | device_offline | low_battery",
  "level": "info | warning | danger",
  "message_key": "alert.gas_rise.danger",
  "created_at": "2026-12-11T10:54:10Z",
  "status": "open | acknowledged | closed",
  "acknowledged_by": null
}
```

- `message_key` is always `alert.<type>.<level>`. It lets the app show the text and voice in English, Hindi or Marathi.
- Every alert message ends with "Do not enter. Follow your supervisor and use a certified gas detector." The system never says a manhole is safe.
- Alert limits are fixed numbers set by the team in a config file. They are never learned or changed automatically.

## 4. API endpoints (all under `/api/v1`)

| Method | Path | Used by | What it does |
|---|---|---|---|
| POST | `/readings` | simulator, later firmware | Send one reading |
| POST | `/sim/scenario` | team (demo) | Start a simulator scenario: normal, blockage, gas rise, rain surge |
| GET | `/manholes` | dashboard, app | List manholes with latest reading, status, SHI |
| GET | `/manholes/{id}` | dashboard, app | One manhole profile |
| GET | `/manholes/{id}/readings?from=&to=` | dashboard | History for charts |
| GET | `/manholes/{id}/water-level?from=&to=` | DRP/SHI module | Water level series (cm) for DRP calculation |
| POST | `/manholes/{id}/scores` | DRP/SHI module | Store latest DRP result and SHI score |
| GET | `/manholes/{id}/scores` | dashboard, app | Latest DRP and SHI |
| GET | `/alerts?status=open` | dashboard, app | Current alerts |
| POST | `/alerts/{id}/ack` | dashboard, app | Body `{by: worker_id or user_id}`. Acknowledge an alert (logged) |
| GET | `/network/first-change` | dashboard | Which manhole changed first in a recent event |
| GET | `/methane/hotspots` | dashboard | Ranking by MQ-4 trend (indicative only) |
| GET | `/methane/events` | dashboard | Methane event log |
| GET | `/compare?manhole_id=&before=&after=` | dashboard | Before/after comparison around a cleaning |
| GET | `/workers/{id}` | app | `{id, name, phone, lang: "en/hi/mr", supervisor_phone}` |
| POST | `/workers/{id}/push-token` | app | `{push_token, provider: "fcm"}` (optional for demo). Backend pushes warning/danger alerts for the worker's assigned manholes via FCM; demo app mainly polls every 5 s with local notifications; SMS as fallback |
| GET | `/tasks?worker_id=` | app, dashboard | `[{id: "TK-0001", manhole_id, type: cleaning/device_maintenance/inspection, title_key, status: assigned/accepted/checked_in/done, due_at, assigned_by, note}]` |
| POST | `/tasks` | dashboard | Supervisor creates and assigns a task |
| POST | `/tasks/{id}/accept`, `/tasks/{id}/done` | app | Change task status (logged) |
| POST | `/checkins` | app | `{worker_id, manhole_id, task_id or null, ts, lat, lon}`. QR on each manhole holds `SAFESEWER:MH-PN-001`. Records arrival only, never means entry is allowed |
| POST | `/emergency` | app | `{worker_id, manhole_id or null, ts, lat, lon}`; backend SMSes supervisor and shows it on dashboard. App also offers direct call/SMS as offline fallback |
| GET | `/devices` | dashboard | Battery, signal, last seen, sensor health |
| GET | `/audit` | dashboard | Audit trail |
| GET | `/export.csv`, `/report.pdf` | dashboard | Export |
| GET | `/suggestions?manhole_id=` | dashboard | Rule-based maintenance suggestions |

Live updates: dashboard and app poll every 5 s for the demo (simple and reliable). Websocket is optional later.

## 5. Open questions
1. SMS: GSM module on a box, or an SMS service from the server (e.g. Fast2SMS/MSG91/Twilio)?
2. Reuse the earlier FastAPI + Supabase code? If yes, please share it.
3. Manhole depth (simulator assumes 150 cm until told) for MH-PN-001/002 (needed to turn distance into water level).
