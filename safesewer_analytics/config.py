"""All DRP / SHI settings in one place.

These are starting values chosen for the demo, NOT values validated on real
sewers. Change them here only, and write down why in the README when you do.
Nothing in this module is a worker-safety limit: gas alarms live in the
backend alert rules, which are fixed by the team and never learned.
"""

METHOD_VERSION = "drp-shi-0.1"

# ---------------- Manholes ----------------
# depth_cm  = sensor/reference height to the manhole bottom (water level 0)
# overflow_cm = water level (from the bottom) at which we treat it as overflow.
# The backend contract assumes 150 cm depth until the team measures it.
MANHOLES = {
    "MH-PN-001": {"depth_cm": 150.0, "overflow_cm": 130.0, "role": "upstream"},
    "MH-PN-002": {"depth_cm": 150.0, "overflow_cm": 130.0, "role": "downstream"},
}
DEFAULT_MANHOLE = {"depth_cm": 150.0, "overflow_cm": 130.0, "role": "unknown"}

# ---------------- Normal level (baseline) ----------------
BASELINE_PERCENTILE = 40      # robust "normal" level: 40th percentile of profile window
PROFILE_DAYS = 14             # history used to learn a manhole's normal behaviour
RECENT_BASELINE_HOURS = 24    # used to spot the normal level creeping up (blockage sign)

# ---------------- Event detection (DRP) ----------------
EVENT_RISE_CM = 15.0          # level must rise this far above normal to count as an event
RECOVERY_TOLERANCE_CM = 5.0   # "recovered" = back within normal + 5 cm (from the PDF example)
RECOVERY_PERSIST_MIN = 10     # must stay in that band this long, so one dip doesn't count
MIN_EVENT_GAP_MIN = 30        # merge peaks closer than this into one event

RAIN_MIN_MM = 1.0             # rain hours below this are ignored when timing drains

# ---------------- DRP score ----------------
MIN_HISTORY_EVENTS = 3        # need this many past recoveries before we score
SIMILAR_RISE_FRACTION = 0.4   # compare with past events whose rise is within +/-40 %
R_CRITICAL = 3.0              # DRP = 100 when recovery takes 3x the usual time

# ---------------- SHI ----------------
# SHI = 100 - (0.35 W + 0.30 D + 0.20 O + 0.15 Q)   (formula from SafeSewer.pdf, section 4)
SHI_WEIGHTS = {
    "water_abnormality": 0.35,
    "drainage_recovery": 0.30,
    "overflow_risk": 0.20,
    "data_quality_penalty": 0.15,
}
SHI_WINDOW_HOURS = 24         # SHI looks at the last 24 h
DRP_EVENTS_FOR_SHI = 3        # D = median DRP of the last 3 events in the window
OVERFLOW_HORIZON_MIN = 120    # rising water that would overflow within 2 h -> high O
RISE_RATE_WINDOW_MIN = 15     # rise rate measured over the last 15 min

# ---------------- Data quality ----------------
EXPECTED_INTERVAL_S = 600     # fallback only: real nodes send every 10 min (16 Dec).
                              # The actual interval is worked out from the data (median gap),
                              # so 30 s simulated data and 10 min real data both work.
MIN_COMPLETENESS = 0.5        # below 50 % of expected readings -> "insufficient data"
MAX_STALE_MIN = 30            # last reading older than this -> "insufficient data"
FLATLINE_MIN = 120            # water level identical for 2 h -> sensor may be stuck
