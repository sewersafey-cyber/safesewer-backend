"""Simple worker login for the demo: phone + PIN -> signed token.
PINs are stored as salted PBKDF2 hashes, never in plain text."""
import base64
import hashlib
import hmac
import json
import secrets
import time

from .config import settings

_SECRET = (settings.app_secret or secrets.token_hex(32)).encode()
_ITER = 200_000


def hash_pin(pin: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, _ITER)
    return f"pbkdf2${_ITER}${salt.hex()}${dk.hex()}"


def check_pin(pin: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        _, it, salt, dk = stored.split("$")
    except ValueError:
        return False
    test = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), int(it))
    return hmac.compare_digest(test.hex(), dk)


def normalize_phone(p: str) -> str:
    digits = "".join(ch for ch in p if ch.isdigit())
    return digits[-10:]


def make_token(worker_id: str) -> str:
    return make_role_token(worker_id, "worker")


# ---------------- roles ----------------
# admin / supervisor = website staff. worker = cleaner app.
STAFF = ("admin", "supervisor")


def make_role_token(sub: str, role: str) -> str:
    body = base64.urlsafe_b64encode(json.dumps(
        {"sub": sub, "role": role, "exp": int(time.time()) + settings.token_hours * 3600}).encode()).decode().rstrip("=")
    sig = hmac.new(_SECRET, body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def read_role_token(token: str) -> tuple[str, str] | None:
    try:
        body, sig = token.split(".")
    except ValueError:
        return None
    if not hmac.compare_digest(hmac.new(_SECRET, body.encode(), hashlib.sha256).hexdigest(), sig):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except ValueError:
        return None
    if data.get("exp", 0) <= time.time():
        return None
    return data["sub"], data.get("role", "worker")


def hash_password(pw: str) -> str:
    return hash_pin(pw)


check_password = check_pin
