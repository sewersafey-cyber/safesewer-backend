"""Settings and FIXED alarm limits.

Alarm limits are set by the team here and are never learned or changed by the
software. MQ values are raw ESP32 ADC counts (0-4095), not ppm. They show
trends only. A real deployment needs calibrated, certified gas detectors.
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./safesewer.db"
    device_keys: str = "SS-PN-001:dev-key-001,SS-PN-002:dev-key-002"
    sms_provider: str = "console"
    fast2sms_api_key: str = ""
    # Free option: "SMS Gateway for Android" app (sms-gate.app) on a phone with a SIM.
    # Local mode: http://<phone-ip>:8080/message  Cloud mode: https://api.sms-gate.app/3rdparty/v1/message
    sms_gateway_url: str = ""
    sms_gateway_user: str = ""
    sms_gateway_pass: str = ""
    supervisor_phone: str = "+910000000000"
    # Never really SMS these (seeded demo numbers that may belong to strangers). Digits, comma separated.
    sms_blocked_numbers: str = "919876543210,910000000000"
    # Real nodes send once every 10 min, so "offline" = no reading for 25 min (2.5 cycles)
    offline_after_s: int = 1500
    # One-time clean-up at start: delete old simulated data and the demo-only manholes MH-PN-003/004
    purge_simulated_on_start: bool = True
    # Signs login tokens. Set a long random value in .env; if empty, a new one is made at each start.
    app_secret: str = ""
    token_hours: int = 24 * 7
    # Website admin login. If ADMIN_PASSWORD is empty, a random one is made and printed in the log once.
    admin_username: str = "admin"
    admin_password: str = ""
    # Optional key for the external DRP/SHI runner (header X-Service-Key)
    service_key: str = ""
    # Demo can shorten this (e.g. 2) so "not draining" shows within minutes
    stagnant_window_min: float = 30
    # Run the DRP/SHI module inside the backend every N seconds (0 = off)
    scores_every_s: int = 300
    # Keep only this many score rows per manhole (score bodies are large)
    scores_keep: int = 50

    def device_key_map(self) -> dict[str, str]:
        out = {}
        for pair in self.device_keys.split(","):
            if ":" in pair:
                d, k = pair.split(":", 1)
                out[d.strip()] = k.strip()
        return out


settings = Settings()

# ---- Fixed demo alarm limits (raw ADC rise above that sensor's baseline) ----
# Baseline = median of the first warm readings for that manhole.
GAS_RISE_LIMITS = {
    #        warning, danger   (ADC counts above baseline)
    "mq136": (300, 700),   # H2S-sensitive
    "mq7": (300, 700),     # CO-sensitive
    "mq4": (300, 700),     # methane-sensitive
}
# Water level as a fraction of manhole depth
WATER_LIMITS = (0.60, 0.80)          # warning, danger
STAGNANT_MIN_LEVEL_FRAC = 0.40       # only "stagnant" if water is at least this high
STAGNANT_MAX_CHANGE_CM = 2.0         # level changed less than this = not draining
LOW_BATTERY_V = 6.8   # 2S 18650 pack (7.4 V nominal, 8.4 V full): about 3.4 V per cell
METHANE_EVENT_RISE = GAS_RISE_LIMITS["mq4"][0]
BASELINE_READINGS = 10

SAFETY_FOOTER = ("Do not enter. Follow your supervisor and use a certified gas detector.")
