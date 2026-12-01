"""
Persistent Fixed ID, Saved Friends list, and Private Invite Room helpers.
Pure standard library so it works identically on Android (p4a) and Desktop.
"""

import os
import re
import sys
import json
import time
import zlib
import base64
import random
import threading
import subprocess
from xml.sax.saxutils import escape as _xml_escape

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

    def is_friend(self, raw_id) -> bool:
        fid = normalize_fixed_id(raw_id)
        if not fid:
            return False
        with self._lock:
            return any(item["id"] == fid for item in self._friends)

    def get_name(self, raw_id) -> str:
        fid = normalize_fixed_id(raw_id)
        if not fid:
            return ""
        with self._lock:
            for item in self._friends:
                if item["id"] == fid:
                    return item["name"]
        return ""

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


_MENTION_RE = re.compile(r"@([A-Za-z0-9_-]{2,24})")


def extract_mentions(text: str, friends: list[dict] | None = None) -> list[str]:
    """Resolve @ID and @FriendName mentions from message text into unique 4-char IDs."""
    if not text:
        return []
    by_name = {}
    if friends:
        for entry in friends:
            name_key = str(entry.get("name", "")).strip().lower()
            if name_key:
                by_name[name_key] = entry.get("id", "")
    found = []
    seen = set()
    for token in _MENTION_RE.findall(text):
        fid = by_name.get(token.lower()) or normalize_fixed_id(token)
        if fid and fid not in seen:
            seen.add(fid)
            found.append(fid)
    return found


def format_chat_entry(
    from_id: str,
    text: str,
    to_id: str = "",
    dm: bool = False,
    local_id: str = "",
    friends_store: FriendsStore | None = None,
    mentions: list[str] | None = None,
    tag_room: str = "",
) -> dict:
    """Build a standardized chat record showing clear YOU-to-OTHER and OTHER-to-YOU direction."""
    ts = time.strftime("%H:%M")
    clean_from = normalize_fixed_id(from_id) or str(from_id or "????")
    clean_to = normalize_fixed_id(to_id) if to_id else ""
    clean_local = normalize_fixed_id(local_id) or (friends_store.fixed_id if friends_store else "")
    is_mine = bool(clean_local and clean_from == clean_local)
    mention_list = list(mentions or [])
    tagged_me = bool(clean_local and clean_local in mention_list and not is_mine)

    def _label(fid: str) -> str:
        return friends_store.display_name(fid) if friends_store else f"User-{fid}"

    if dm:
        if is_mine:
            header = f"[{ts}] YOU -> {_label(clean_to)}"
            kind = "me_dm"
        else:
            header = f"[{ts}] {_label(clean_from)} -> YOU"
            kind = "peer_dm"
    elif tag_room:
        header = f"[{ts}] @TAG {_label(clean_from)} -> YOU"
        kind = "tag"
    elif is_mine:
        header = f"[{ts}] YOU -> Room"
        kind = "me_room"
    else:
        tag_mark = " [@YOU]" if tagged_me else ""
        header = f"[{ts}] {_label(clean_from)} -> Room{tag_mark}"
        kind = "tag" if tagged_me else "peer_room"

    return {
        "kind": kind,
        "header": header,
        "text": str(text or "").strip(),
        "from_id": clean_from,
        "to_id": clean_to,
        "dm": bool(dm),
        "tagged_me": tagged_me or bool(tag_room),
        "line": f"{header}: {str(text or '').strip()}",
    }


def send_windows_notification(title: str, body: str) -> bool:
    """Post a persistent notification into the Windows 10/11 Notification Center asynchronously."""
    if not sys.platform.startswith("win"):
        return False
    if os.environ.get("WALKIE_DISABLE_TOASTS") == "1":
        return False

    safe_title = _xml_escape(str(title or "Walkie-Talkie")[:80], {"'": "&apos;", '"': "&quot;"})
    safe_body = _xml_escape(str(body or "")[:240], {"'": "&apos;", '"': "&quot;"})
    xml_payload = (
        '<toast>'
        '<visual><binding template="ToastGeneric">'
        f'<text>{safe_title}</text>'
        f'<text>{safe_body}</text>'
        '<text placement="attribution">Retro Walkie-Talkie</text>'
        '</binding></visual>'
        '<audio src="ms-winsoundevent:Notification.IM"/>'
        '</toast>'
    ).replace("'@", "' @")

    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
        "$xmlStr = @'\n"
        f"{xml_payload}\n"
        "'@\n"
        "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
        "$doc.LoadXml($xmlStr)\n"
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc\n"
        '$appId = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"\n'
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)\n"
    )
    encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")

    def _dispatch():
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                capture_output=True,
                timeout=12,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass

    threading.Thread(target=_dispatch, daemon=True).start()
    return True
