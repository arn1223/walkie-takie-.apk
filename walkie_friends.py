"""
Persistent Fixed ID, Saved Friends list, and Private Invite Room helpers.
Pure standard library so it works identically on Android (p4a) and Desktop.
"""

import os
import json
import zlib
import random
import threading

ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
FIXED_ID_LEN = 4
INVITE_CODE_LEN = 6
PRIVATE_CH_MIN = 10
PRIVATE_CH_SPAN = 230  # Wire channels 10..239 reserved for invite codes
PRIVATE_MODE_OFFSET = 240  # Wire channels 241..246 isolated for Private CH 1..6


def normalize_fixed_id(raw) -> str:
    """Clean and validate a 4-character Fixed Walkie ID (A-Z, 0-9)."""
    if isinstance(raw, bytes):
        raw = raw.decode("ascii", errors="ignore")
    text = (raw or "").strip().upper()
    for prefix in ("WT-", "WT:", "ID:", "USER-", "#"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    cleaned = "".join(ch for ch in text if ch.isascii() and ch.isalnum())
    if len(cleaned) != FIXED_ID_LEN:
        return ""
    return cleaned


def normalize_invite_code(raw: str) -> str:
    """Clean and validate a private room invite code (4..12 ASCII alphanumerics)."""
    text = (raw or "").strip().upper()
    cleaned = "".join(ch for ch in text if ch.isascii() and ch.isalnum())
    if 4 <= len(cleaned) <= 12:
        return cleaned
    return ""


def generate_fixed_id() -> str:
    """Generate a readable 4-character Fixed ID."""
    return "".join(random.choices(ID_ALPHABET, k=FIXED_ID_LEN))


def generate_invite_code() -> str:
    """Generate a shareable 6-character private room invite code."""
    return "".join(random.choices(ID_ALPHABET, k=INVITE_CODE_LEN))


def invite_code_to_channel(code: str) -> int:
    """Map an invite code deterministically to a private wire channel byte (10..239)."""
    cleaned = normalize_invite_code(code)
    if not cleaned:
        raise ValueError("Invite code must be 4-12 letters or digits")
    digest = zlib.crc32(cleaned.encode("ascii"))
    return PRIVATE_CH_MIN + (digest % PRIVATE_CH_SPAN)


def compute_wire_channel(channel: int, is_private: bool = False, invite_code: str = "") -> int:
    """Return isolated wire channel: 1..6 Public, 241..246 Private, 10..239 Invite room."""
    clean_code = normalize_invite_code(invite_code)
    if clean_code:
        return invite_code_to_channel(clean_code)
    base = max(1, min(6, int(channel)))
    return (PRIVATE_MODE_OFFSET + base) if is_private else base


def default_profile_path(app_data_dir: str = None) -> str:
    """Return a writable profile JSON path for Android app storage or Desktop home."""
    env_dir = os.environ.get("WALKIE_PROFILE_DIR", "").strip()
    if env_dir:
        return os.path.join(env_dir, "walkie_profile.json")
    if app_data_dir:
        return os.path.join(app_data_dir, "walkie_profile.json")
    home = os.path.expanduser("~")
    if not home or home == "~":
        home = os.getcwd()
    return os.path.join(home, ".retro_walkie_talkie", "walkie_profile.json")


class FriendsStore:
    """Thread-safe persistent store for this device's permanent Fixed ID and saved Friends."""

    def __init__(self, storage_path: str = None, app_data_dir: str = None):
        self.storage_path = storage_path or default_profile_path(app_data_dir=app_data_dir)
        self._lock = threading.Lock()
        self._fixed_id = ""
        self._friends: list[dict] = []
        self._load_or_create()

    def _load_or_create(self):
        with self._lock:
            data = {}
            if os.path.isfile(self.storage_path):
                try:
                    with open(self.storage_path, "r", encoding="utf-8") as fh:
                        loaded = json.load(fh)
                        if isinstance(loaded, dict):
                            data = loaded
                except Exception:
                    data = {}

            fixed_id = normalize_fixed_id(data.get("fixed_id", ""))
            needs_save = False
            if not fixed_id:
                fixed_id = generate_fixed_id()
                needs_save = True
            self._fixed_id = fixed_id

            friends = []
            seen = set()
            for entry in data.get("friends", []):
                if not isinstance(entry, dict):
                    continue
                fid = normalize_fixed_id(entry.get("id", ""))
                if not fid or fid == fixed_id or fid in seen:
                    continue
                seen.add(fid)
                name = str(entry.get("name", "")).strip()[:24] or f"Friend-{fid}"
                friends.append({"id": fid, "name": name})
            self._friends = friends

            if needs_save or not os.path.isfile(self.storage_path):
                self._save_locked()

    def _save_locked(self):
        parent = os.path.dirname(os.path.abspath(self.storage_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {
            "fixed_id": self._fixed_id,
            "friends": self._friends,
        }
        tmp_path = self.storage_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp_path, self.storage_path)

    @property
    def fixed_id(self) -> str:
        return self._fixed_id

    @property
    def device_id_bytes(self) -> bytes:
        return self._fixed_id.encode("ascii")

    def list_friends(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._friends]

    def friend_ids(self) -> list[str]:
        with self._lock:
            return [item["id"] for item in self._friends]

    def add_friend(self, raw_id: str, name: str = "") -> tuple[bool, str]:
        fid = normalize_fixed_id(raw_id)
        if not fid:
            return False, "Enter a valid 4-char ID (e.g. K7M2)"
        clean_name = (name or "").strip()[:24]
        with self._lock:
            if fid == self._fixed_id:
                return False, "Cannot add your own Fixed ID"
            for entry in self._friends:
                if entry["id"] == fid:
                    if clean_name:
                        entry["name"] = clean_name
                        self._save_locked()
                        return True, f"Updated {clean_name} ({fid})"
                    return True, f"{entry['name']} ({fid}) already saved"
            label = clean_name or f"Friend-{fid}"
            self._friends.append({"id": fid, "name": label})
            self._save_locked()
            return True, f"Added {label} ({fid})"

    def remove_friend(self, raw_id: str) -> bool:
        fid = normalize_fixed_id(raw_id)
        if not fid:
            return False
        with self._lock:
            before = len(self._friends)
            self._friends = [item for item in self._friends if item["id"] != fid]
            if len(self._friends) != before:
                self._save_locked()
                return True
            return False

    def display_name(self, raw_id) -> str:
        fid = normalize_fixed_id(raw_id)
        if not fid:
            if isinstance(raw_id, bytes):
                return f"User-{raw_id.decode('ascii', errors='ignore')}"
            return f"User-{raw_id}"
        if fid == self._fixed_id:
            return f"Me ({fid})"
        with self._lock:
            for item in self._friends:
                if item["id"] == fid:
                    return f"{item['name']} ({fid})"
        return f"User-{fid}"
