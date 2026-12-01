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
import socket
import base64
import random
import threading
import subprocess
from xml.sax.saxutils import escape as _xml_escape

from walkie_net import (
    BASE_PORT,
    BEACON_HEADER,
    LAN_BEACON_INTERVAL,
    LAN_DISCOVERY_PORT,
    LAN_PEER_TTL,
    MAGIC_HEADER,
    PRES_HEADER,
    TEXT_HEADER,
    get_broadcast_targets,
)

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


def default_bg_state_path(app_data_dir: str = None) -> str:
    """Return path for background service coordination state next to walkie_profile.json."""
    profile_path = default_profile_path(app_data_dir=app_data_dir)
    return os.path.join(os.path.dirname(os.path.abspath(profile_path)), "walkie_bg_state.json")


def read_profile_readonly(app_data_dir: str = None) -> tuple[str, dict[str, str]]:
    """Read fixed_id and {id: name} map from walkie_profile.json without creating/mutating it."""
    path = default_profile_path(app_data_dir=app_data_dir)
    if not os.path.isfile(path):
        return "", {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return "", {}
    if not isinstance(data, dict):
        return "", {}
    fid = normalize_fixed_id(data.get("fixed_id", ""))
    names: dict[str, str] = {}
    for entry in data.get("friends", []):
        if not isinstance(entry, dict):
            continue
        eid = normalize_fixed_id(entry.get("id", ""))
        if eid:
            names[eid] = str(entry.get("name", "")).strip()[:24] or f"Friend-{eid}"
    return fid, names


class BgStateStore:
    """Thread- and multi-process-safe state shared between main app and background service."""

    def __init__(self, storage_path: str = None, app_data_dir: str = None):
        self.storage_path = storage_path or default_bg_state_path(app_data_dir=app_data_dir)
        self._lock = threading.Lock()

    def read(self) -> dict:
        with self._lock:
            return self._read_locked()

    def _read_locked(self) -> dict:
        if not os.path.isfile(self.storage_path):
            return {}
        try:
            with open(self.storage_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def update(self, **fields) -> dict:
        with self._lock:
            data = self._read_locked()
            data.update(fields)
            parent = os.path.dirname(os.path.abspath(self.storage_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = f"{self.storage_path}.{os.getpid()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp_path, self.storage_path)
            return data

    def mark_main_active(self, relay_url: str = "", active: bool = True, last_seq: int | None = None):
        patch = {
            "main_active": bool(active),
            "main_active_ts": time.time(),
        }
        if relay_url:
            patch["relay_url"] = relay_url
        if last_seq is not None:
            cur = int(self.read().get("last_inbox_seq", 0) or 0)
            patch["last_inbox_seq"] = max(cur, int(last_seq))
        return self.update(**patch)

    def mark_bg_notified(self, seq: int):
        cur = self.read()
        val = int(seq)
        return self.update(
            last_inbox_seq=max(int(cur.get("last_inbox_seq", 0) or 0), val),
            last_bg_notified_seq=max(int(cur.get("last_bg_notified_seq", 0) or 0), val),
        )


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
        '<audio src="ms-winsoundevent:Notification.Looping.Call"/>'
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
        '$appId = "RetroWalkieTalkie.App"\n'
        '$regPath = "HKCU:\\Software\\Classes\\AppUserModelId\\$appId"\n'
        'if (-not (Test-Path $regPath)) { New-Item -Path $regPath -Force | Out-Null }\n'
        'Set-ItemProperty -Path $regPath -Name "DisplayName" -Value "Retro Walkie-Talkie" -Force\n'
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


_ANDROID_NOTIF_SEQ = [2000]


def send_android_notification(
    title: str,
    body: str,
    context=None,
    activity_cls_name: str = "org.walkietalkie.pttwalkietalkie.WalkieActivity",
    notif_id: int | None = None,
) -> bool:
    """Post a high-priority Android notification from either an Activity or background Service."""
    try:
        from jnius import autoclass
        Context = autoclass("android.content.Context")
        Intent = autoclass("android.content.Intent")
        PendingIntent = autoclass("android.app.PendingIntent")
        NotificationManager = autoclass("android.app.NotificationManager")
        NotificationBuilder = autoclass("android.app.Notification$Builder")
        BigTextStyle = autoclass("android.app.Notification$BigTextStyle")
        RingtoneManager = autoclass("android.media.RingtoneManager")
        BuildVersion = autoclass("android.os.Build$VERSION")
        JString = autoclass("java.lang.String")
    except Exception:
        return False

    try:
        if context is None:
            PythonActivity = autoclass("org.kivy.android.PythonActivity")
            context = PythonActivity.mActivity
        if context is None:
            return False
        ctx = context.getApplicationContext()
        nm = ctx.getSystemService(Context.NOTIFICATION_SERVICE)
        if nm is None:
            return False

        sdk = BuildVersion.SDK_INT
        channel_id = "walkie_ring_ch"
        sound_uri = (
            RingtoneManager.getDefaultUri(RingtoneManager.TYPE_RINGTONE)
            or RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)
        )
        if sdk >= 26:
            NotificationChannel = autoclass("android.app.NotificationChannel")
            AudioAttributesBuilder = autoclass("android.media.AudioAttributes$Builder")
            AudioAttributes = autoclass("android.media.AudioAttributes")
            ch = NotificationChannel(
                JString(channel_id),
                JString("Walkie Ring & Invites"),
                NotificationManager.IMPORTANCE_HIGH,
            )
            ch.enableVibration(True)
            attrs = (
                AudioAttributesBuilder()
                .setUsage(AudioAttributes.USAGE_NOTIFICATION_RINGTONE)
                .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                .build()
            )
            ch.setSound(sound_uri, attrs)
            nm.createNotificationChannel(ch)
            builder = NotificationBuilder(ctx, JString(channel_id))
        else:
            builder = NotificationBuilder(ctx)
            builder.setPriority(1)
            builder.setSound(sound_uri)

        target_cls = autoclass(activity_cls_name)
        launch_intent = Intent(ctx, target_cls)
        launch_intent.setFlags(
            Intent.FLAG_ACTIVITY_NEW_TASK
            | Intent.FLAG_ACTIVITY_SINGLE_TOP
            | Intent.FLAG_ACTIVITY_CLEAR_TOP
        )
        flags = PendingIntent.FLAG_UPDATE_CURRENT
        if sdk >= 23:
            flags |= PendingIntent.FLAG_IMMUTABLE
        pi = PendingIntent.getActivity(ctx, 0, launch_intent, flags)

        app_info = ctx.getApplicationInfo()
        small_icon = getattr(app_info, "icon", 0) or 17301659
        clean_title = str(title)[:64]
        clean_body = str(body)[:240]
        builder.setSmallIcon(int(small_icon))
        builder.setContentTitle(JString(clean_title))
        builder.setContentText(JString(clean_body))
        builder.setStyle(BigTextStyle().bigText(JString(clean_body)))
        builder.setWhen(int(time.time() * 1000))
        builder.setShowWhen(True)
        builder.setAutoCancel(True)
        builder.setContentIntent(pi)
        if notif_id is None:
            _ANDROID_NOTIF_SEQ[0] += 1
            nid = _ANDROID_NOTIF_SEQ[0]
        else:
            nid = int(notif_id)
        nm.notify(nid, builder.build())
        return True
    except Exception as e:
        print(f"[Notify] Android notification skipped: {e}")
        return False


def encode_beacon_packet(
    device_id: bytes,
    fixed_id: str,
    wire_ch: int,
    bye: bool = False,
    probe: bool = False,
) -> bytes:
    """Build a tiny LAN UDP presence beacon (b'BEAC' + dev_id(4) + ch(1) + JSON)."""
    data = {
        "id": normalize_fixed_id(fixed_id),
        "ch": int(wire_ch),
        "bye": bool(bye),
    }
    if probe:
        data["probe"] = True
    payload = json.dumps(data).encode("utf-8")
    return BEACON_HEADER + device_id[:4].ljust(4, b"?") + bytes([max(0, min(255, int(wire_ch)))]) + payload


def decode_beacon_packet_ex(packet: bytes) -> tuple[str, int, bool, bool] | None:
    """Decode a b'BEAC'/b'PRES' UDP packet into (fixed_id, wire_channel, is_bye, is_probe) or None."""
    if not packet or len(packet) < 10 or packet[:4] not in (BEACON_HEADER, PRES_HEADER):
        return None
    try:
        info = json.loads(packet[9:].decode("utf-8"))
        pid = normalize_fixed_id(info.get("id") or packet[4:8])
        if not pid:
            return None
        ch = int(info.get("ch", packet[8]))
        bye = bool(info.get("bye", False))
        probe = bool(info.get("probe", False))
        return pid, ch, bye, probe
    except Exception:
        return None


def decode_beacon_packet(packet: bytes) -> tuple[str, int, bool] | None:
    """Decode a b'BEAC' UDP packet into (fixed_id, wire_channel, is_bye) or None."""
    decoded = decode_beacon_packet_ex(packet)
    if decoded is None:
        return None
    pid, ch, bye, _ = decoded
    return pid, ch, bye


class PeerPresenceTracker:
    """Thread-safe tracker for active LAN peers per wire channel and friend presence."""

    def __init__(self, self_id: str, ttl_seconds: float = 11.0):
        self.self_id = normalize_fixed_id(self_id)
        self.ttl_seconds = float(ttl_seconds)
        self._lock = threading.Lock()
        self._peers: dict[str, tuple[int, float]] = {}

    def _prune_locked(self, now: float):
        cutoff = now - self.ttl_seconds
        stale = [pid for pid, (_, ts) in self._peers.items() if ts < cutoff]
        for pid in stale:
            self._peers.pop(pid, None)

    def record_beacon(self, raw_id: str, wire_ch: int, bye: bool = False, now: float | None = None) -> bool:
        """Record or remove a peer beacon. Returns True if peer/channel membership changed."""
        pid = normalize_fixed_id(raw_id)
        if not pid or pid == self.self_id:
            return False
        ts = time.monotonic() if now is None else float(now)
        ch_int = int(wire_ch)
        with self._lock:
            self._prune_locked(ts)
            prev = self._peers.get(pid)
            if bye:
                if prev is not None and (ch_int == 0 or prev[0] == ch_int):
                    self._peers.pop(pid, None)
                    return True
                return False
            self._peers[pid] = (ch_int, ts)
            return prev is None or prev[0] != ch_int

    def prune(self, now: float | None = None) -> bool:
        """Remove expired peers and return True if any were dropped."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            before = len(self._peers)
            self._prune_locked(ts)
            return len(self._peers) != before

    def room_peer_count(self, wire_ch: int, include_self: bool = True, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else float(now)
        ch_int = int(wire_ch)
        with self._lock:
            self._prune_locked(ts)
            others = sum(1 for ch, _ in self._peers.values() if ch == ch_int)
        return (1 + others) if include_self else others

    def online_ids(self, candidate_ids=None, now: float | None = None) -> set[str]:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune_locked(ts)
            active = set(self._peers.keys())
        if candidate_ids is None:
            return active
        wanted = {normalize_fixed_id(cid) for cid in candidate_ids}
        wanted.discard("")
        return active & wanted

    def clear(self):
        with self._lock:
            self._peers.clear()


class LanPresenceService:
    """Background LAN UDP presence broadcaster & listener across all rooms."""

    def __init__(
        self,
        device_id: bytes,
        fixed_id: str,
        on_change=None,
        ttl_seconds: float = LAN_PEER_TTL,
        beacon_interval: float = LAN_BEACON_INTERVAL,
        discovery_port: int = LAN_DISCOVERY_PORT,
        base_port: int = BASE_PORT,
        targets_fn=None,
    ):
        self.device_id = device_id
        self.tracker = PeerPresenceTracker(fixed_id, ttl_seconds=ttl_seconds)
        self.on_change = on_change
        self.beacon_interval = float(beacon_interval)
        self.discovery_port = int(discovery_port)
        self.base_port = int(base_port)
        self._targets_fn = targets_fn or get_broadcast_targets

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._running = False
        self._wire_ch = 1
        self._sock = None
        self._send_sock = None
        self._bound_discovery = False
        self._recv_thread = None
        self._tick_thread = None
        self._last_probe_reply: dict[str, float] = {}

    @property
    def is_running(self) -> bool:
        return self._running

    def _notify_change(self):
        cb = self.on_change
        if cb:
            try:
                cb()
            except Exception as e:
                print(f"[LAN Presence] Callback error: {e}")

    def _send_to_targets(self, sock, pkt: bytes, port: int):
        for addr, p in self._targets_fn(port):
            try:
                sock.sendto(pkt, (addr, p))
            except Exception:
                pass

    def _send_beacon(
        self,
        wire_ch: int,
        bye: bool = False,
        probe: bool = False,
        dest_addr: tuple[str, int] | None = None,
        extra_room_ch: int | None = None,
    ):
        pkt = encode_beacon_packet(
            self.device_id,
            self.tracker.self_id,
            wire_ch,
            bye=bye,
            probe=probe,
        )
        sock = self._send_sock or self._sock
        tmp_sock = None
        if sock is None:
            try:
                tmp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                tmp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock = tmp_sock
            except Exception:
                return
        try:
            if dest_addr is not None:
                try:
                    sock.sendto(pkt, dest_addr)
                except Exception:
                    pass
                return
            self._send_to_targets(sock, pkt, self.discovery_port)
            room_ch = extra_room_ch if extra_room_ch is not None else int(wire_ch)
            if room_ch > 0:
                self._send_to_targets(sock, pkt, self.base_port + room_ch)
        finally:
            if tmp_sock is not None:
                try:
                    tmp_sock.close()
                except Exception:
                    pass

    def _handle_beacon(self, pid: str, ch: int, bye: bool, probe: bool, addr=None):
        if not pid or pid == self.tracker.self_id:
            return
        changed = self.tracker.record_beacon(pid, ch, bye=bye)
        if probe and not bye and self._running:
            now = time.monotonic()
            with self._lock:
                prev_reply = self._last_probe_reply.get(pid, 0.0)
                should_reply = (now - prev_reply) >= 0.4
                if should_reply:
                    self._last_probe_reply[pid] = now
                my_ch = self._wire_ch
            if should_reply:
                sender_ip = addr[0] if (addr and isinstance(addr, tuple) and addr[0]) else ""
                if sender_ip:
                    self._send_beacon(my_ch, bye=False, probe=False, dest_addr=(sender_ip, self.discovery_port))
                    if ch > 0:
                        self._send_beacon(my_ch, bye=False, probe=False, dest_addr=(sender_ip, self.base_port + ch))
                else:
                    self._send_beacon(my_ch, bye=False, probe=False)
        if changed:
            self._notify_change()

    def observe_packet(self, packet: bytes, listen_ch: int, addr=None) -> bool:
        """Process a packet from a room UDP socket. Returns True if consumed as a beacon."""
        if not packet or len(packet) < 9:
            return False
        if packet[:4] in (BEACON_HEADER, PRES_HEADER):
            decoded = decode_beacon_packet_ex(packet)
            if decoded and self._running:
                self._handle_beacon(*decoded, addr=addr)
            return True
        if packet[:4] in (MAGIC_HEADER, TEXT_HEADER):
            pid = normalize_fixed_id(packet[4:8])
            pkt_ch = packet[8]
            if self._running and pid and pid != self.tracker.self_id and pkt_ch == listen_ch:
                if self.tracker.record_beacon(pid, pkt_ch, bye=False):
                    self._notify_change()
        return False

    def start(self, wire_ch: int):
        with self._lock:
            if self._running:
                already = True
                self._wire_ch = int(wire_ch)
            else:
                already = False
                self._wire_ch = int(wire_ch)
                self.tracker.clear()
                self._last_probe_reply.clear()
                self._stop_event.clear()
                self._running = True

                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                if hasattr(socket, "SIO_UDP_CONNRESET"):
                    try:
                        sock.ioctl(socket.SIO_UDP_CONNRESET, False)
                    except Exception:
                        pass
                sock.settimeout(0.8)
                try:
                    sock.bind(("", self.discovery_port))
                    self._bound_discovery = True
                except Exception as e:
                    print(f"[LAN Presence] Discovery port {self.discovery_port} busy ({e}); using room socket")
                    self._bound_discovery = False
                self._sock = sock

                send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                send_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                self._send_sock = send_sock

                if self._bound_discovery:
                    self._recv_thread = threading.Thread(target=self._recv_loop, daemon=True)
                    self._recv_thread.start()
                self._tick_thread = threading.Thread(target=self._tick_loop, daemon=True)
                self._tick_thread.start()

        self._send_beacon(int(wire_ch), bye=False, probe=True)
        self._notify_change()
        if already:
            return

    def set_channel(self, wire_ch: int):
        with self._lock:
            self._wire_ch = int(wire_ch)
            active = self._running
        if active:
            self._send_beacon(int(wire_ch), bye=False, probe=True)
            self._notify_change()

    def probe_now(self):
        with self._lock:
            active = self._running
            ch = self._wire_ch
        if active:
            self._send_beacon(ch, bye=False, probe=True)

    def stop(self):
        with self._lock:
            if not self._running:
                return
            self._running = False
            last_ch = self._wire_ch
            self._stop_event.set()
            sock = self._sock
            send_sock = self._send_sock
            recv_t = self._recv_thread
            tick_t = self._tick_thread

        for _ in range(2):
            self._send_beacon(0, bye=True, probe=False, extra_room_ch=last_ch)

        with self._lock:
            self._sock = None
            self._send_sock = None
            self._recv_thread = None
            self._tick_thread = None
            self._bound_discovery = False
            self._last_probe_reply.clear()

        for s in (sock, send_sock):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        cur = threading.current_thread()
        for t in (recv_t, tick_t):
            if t and t.is_alive() and t is not cur:
                t.join(timeout=1.0)
        self.tracker.clear()

    def _recv_loop(self):
        while self._running:
            sock = self._sock
            if sock is None:
                break
            try:
                packet, addr = sock.recvfrom(1024)
            except (socket.timeout, TimeoutError, ConnectionResetError):
                continue
            except OSError:
                if not self._running:
                    break
                continue
            except Exception:
                continue
            decoded = decode_beacon_packet_ex(packet)
            if decoded:
                self._handle_beacon(*decoded, addr=addr)

    def _tick_loop(self):
        last_beacon = time.monotonic()
        while not self._stop_event.wait(1.0):
            if not self._running:
                break
            now = time.monotonic()
            if now - last_beacon >= self.beacon_interval:
                with self._lock:
                    ch = self._wire_ch
                self._send_beacon(ch, bye=False, probe=False)
                last_beacon = now
            if self.tracker.prune():
                self._notify_change()

    def room_peer_count(self, wire_ch: int, include_self: bool = True) -> int:
        return self.tracker.room_peer_count(wire_ch, include_self=include_self)

    def online_friend_ids(self, friend_ids=None) -> set[str]:
        return self.tracker.online_ids(friend_ids)
