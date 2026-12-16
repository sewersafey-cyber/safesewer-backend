"""Loaded before any test file, so tests never use the real database, keys or SMS provider from .env."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(__file__))

os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["SIM_ENABLED"] = "false"
os.environ["STAGNANT_WINDOW_MIN"] = "2"
os.environ["ADMIN_PASSWORD"] = "test-admin-pw"
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["DEVICE_KEYS"] = "SS-PN-001:dev-key-001,SS-PN-002:dev-key-002"
os.environ["SMS_PROVIDER"] = "console"
