"""
Walkie-Talkie WebSocket Relay Server
=====================================
Forwards audio packets between clients on the same channel.

Packet format (binary): b'WALK' + 4-byte-device-id + 1-byte-channel + raw-pcm-audio
JSON join message:      {"type": "join", "channel": <int>}
"""

import asyncio
import json
import os
import time
import logging
import tempfile
import urllib.parse
from http import HTTPStatus
from collections import defaultdict, deque

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("relay")

# channel (int) -> set of connected websocket clients
channels: dict[int, set] = defaultdict(set)
# websocket -> active channel(s) the client is on
client_channels: dict = {}
# websocket -> bounded non-blocking outbound queue
client_queues: dict = {}
# websocket -> sender asyncio.Task
client_send_tasks: dict = {}
# websocket <-> 4-character Fixed ID mappings & optional private room invite codes
ws_to_id: dict = {}
ws_to_session: dict = {}
id_to_ws: dict = {}
id_to_sockets: dict[str, set] = defaultdict(set)
client_invite_codes: dict = {}
client_watch_ids: dict[object, set[str]] = {}

MAGIC = b"WALK"
HEADER_LEN = 4 + 4 + 1  # magic(4) + device_id(4) + channel(1)
AUDIO_QUEUE_MAX = 12
INBOX_MAX_PER_USER = 50
INBOX_TTL_SECONDS = 86400
INBOX_PATH = os.environ.get(
    "WALKIE_INBOX_PATH",
    os.path.join(tempfile.gettempdir(), "walkie_relay_inbox.json"),
)
pending_inbox: dict[str, deque[dict]] = defaultdict(lambda: deque(maxlen=INBOX_MAX_PER_USER))
inbox_events: dict[str, asyncio.Event] = defaultdict(asyncio.Event)
known_device_ids: set[str] = set()
_inbox_seq = 0


class PeerSendQueue:
    """Bounded outbound queue that preserves control JSON and drops oldest stale audio."""

    def __init__(self, max_audio: int = AUDIO_QUEUE_MAX):
        self.control: deque[str] = deque()
        self.audio: deque[bytes] = deque(maxlen=max_audio)
        self._notify = asyncio.Event()
        self._closed = False

    def put_control(self, msg: str) -> None:
        if not self._closed:
            self.control.append(msg)
            self._notify.set()

    def put_audio(self, data: bytes) -> None:
        if not self._closed:
            self.audio.append(data)
            self._notify.set()

    def close(self) -> None:
        self._closed = True
        self.control.clear()
        self.audio.clear()
        self._notify.set()

    async def get(self):
        while True:
            if self.control:
                return self.control.popleft()
            if self.audio:
                return self.audio.popleft()
            if self._closed:
                return None
            self._notify.clear()
            await self._notify.wait()


def enqueue_peer(ws, payload):
    """Queue an outbound control string or audio packet without blocking the sender."""
    queue = client_queues.get(ws)
    if queue is None:
        return
    if isinstance(payload, bytes):
        queue.put_audio(payload)
    else:
        queue.put_control(payload)


async def _client_sender(ws, queue: PeerSendQueue):
    """Drain a client's outbound queue sequentially."""
    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            await asyncio.wait_for(ws.send(item), timeout=3.0)
    except Exception as e:
        log.debug("Sender loop ended: %s", e)
    finally:
        queue.close()

def _next_inbox_seq() -> int:
    global _inbox_seq
    _inbox_seq += 1
    return _inbox_seq


def _clean_inbox_event(ev: dict) -> dict:
    return {k: v for k, v in ev.items() if k != "_dedup"}


def _prune_inbox_for(dev_id: str, now: float | None = None) -> bool:
    q = pending_inbox.get(dev_id)
    if not q:
        return False
    ts_now = time.time() if now is None else now
    cutoff = ts_now - INBOX_TTL_SECONDS
    before = len(q)
    kept = deque((ev for ev in q if float(ev.get("ts", 0)) >= cutoff), maxlen=INBOX_MAX_PER_USER)
    if kept:
        pending_inbox[dev_id] = kept
    else:
        pending_inbox.pop(dev_id, None)
    return len(kept) != before


def _save_inbox():
    if not INBOX_PATH:
        return
    try:
        parent = os.path.dirname(os.path.abspath(INBOX_PATH))
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {
            "seq": _inbox_seq,
            "known_ids": sorted(known_device_ids),
            "inbox": {k: list(v) for k, v in pending_inbox.items() if v},
        }
        tmp = f"{INBOX_PATH}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, INBOX_PATH)
    except Exception:
        pass


def _load_inbox():
    global _inbox_seq
    if not INBOX_PATH or not os.path.isfile(INBOX_PATH):
        return
    try:
        with open(INBOX_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return
        _inbox_seq = max(_inbox_seq, int(data.get("seq", 0) or 0))
        for raw_kid in data.get("known_ids") or []:
            kid = _clean_device_id(raw_kid)
            if kid:
                known_device_ids.add(kid)
        now = time.time()
        raw_inbox = data.get("inbox") or {}
        if isinstance(raw_inbox, dict):
            for dev_id, items in raw_inbox.items():
                clean_id = _clean_device_id(dev_id)
                if not clean_id or not isinstance(items, list):
                    continue
                for ev in items[-INBOX_MAX_PER_USER:]:
                    if isinstance(ev, dict) and float(ev.get("ts", 0)) >= (now - INBOX_TTL_SECONDS):
                        seq = int(ev.get("seq", 0) or 0)
                        _inbox_seq = max(_inbox_seq, seq)
                        pending_inbox[clean_id].append(ev)
    except Exception:
        pass


def queue_offline_event(to_id: str, event: dict, dedup_key: str = "") -> dict:
    """Queue an invite, @tag, or DM for an offline Fixed ID and wake HTTP pollers."""
    _prune_inbox_for(to_id)
    q = pending_inbox[to_id]
    if dedup_key:
        filtered = deque((ev for ev in q if ev.get("_dedup") != dedup_key), maxlen=INBOX_MAX_PER_USER)
        q.clear()
        q.extend(filtered)
    item = dict(event)
    item["seq"] = _next_inbox_seq()
    item["ts"] = time.time()
    item["queued"] = True
    if dedup_key:
        item["_dedup"] = dedup_key
    q.append(item)
    _save_inbox()
    inbox_events[to_id].set()
    return _clean_inbox_event(item)


def get_inbox_events(dev_id: str, after_seq: int = 0) -> list[dict]:
    """Return pending offline events for dev_id with seq > after_seq without deleting them."""
    _prune_inbox_for(dev_id)
    q = pending_inbox.get(dev_id)
    if not q:
        return []
    return [_clean_inbox_event(ev) for ev in q if int(ev.get("seq", 0)) > after_seq]


async def flush_inbox(ws, dev_id: str):
    """Deliver all queued offline invites, @tags, and DMs once dev_id connects via WS."""
    if not dev_id or ws not in client_queues:
        return
    _prune_inbox_for(dev_id)
    q = pending_inbox.pop(dev_id, None)
    if not q:
        return
    for ev in q:
        enqueue_peer(ws, json.dumps(_clean_inbox_event(ev)))
    _save_inbox()


async def _handle_http_inbox(raw_path: str) -> tuple[HTTPStatus, str]:
    """Serve GET /inbox?id=XXXX&after=0&wait=20 for background tag/invite notifications."""
    parsed = urllib.parse.urlsplit(raw_path or "")
    qs = urllib.parse.parse_qs(parsed.query)
    dev_id = _clean_device_id((qs.get("id") or [""])[0])
    if not dev_id:
        return HTTPStatus.BAD_REQUEST, json.dumps({"error": "invalid id"})
    try:
        after_seq = max(0, int((qs.get("after") or ["0"])[0]))
    except (TypeError, ValueError):
        after_seq = 0
    try:
        wait_sec = min(20.0, max(0.0, float((qs.get("wait") or ["0"])[0])))
    except (TypeError, ValueError):
        wait_sec = 0.0

    events = get_inbox_events(dev_id, after_seq)
    if not events and wait_sec > 0:
        ev = inbox_events[dev_id]
        ev.clear()
        events = get_inbox_events(dev_id, after_seq)
        if not events:
            try:
                await asyncio.wait_for(ev.wait(), timeout=wait_sec)
            except asyncio.TimeoutError:
                pass
            events = get_inbox_events(dev_id, after_seq)
    return HTTPStatus.OK, json.dumps({"id": dev_id, "events": events})


_load_inbox()


# Compatibility: modern websockets (>= 13.0) vs older websockets (< 13.0)
try:
    from websockets.asyncio.server import serve

    async def health_check(connection, request):
        """Respond to plain HTTP GET / health check and /inbox background polls."""
        raw_path = getattr(request, "path", "") or ""
        path = urllib.parse.urlsplit(raw_path).path
        if path in ("/", "/health", "/healthz"):
            return connection.respond(HTTPStatus.OK, "OK\n")
        if path == "/inbox":
            status, body = await _handle_http_inbox(raw_path)
            return connection.respond(status, body)
        return None

    IS_MODERN_WS = True

except ImportError:
    from websockets.server import serve

    async def health_check(path, request_headers):
        clean_path = urllib.parse.urlsplit(path or "").path
        if clean_path in ("/", "/health", "/healthz"):
            return (HTTPStatus.OK, [], b"OK\n")
        if clean_path == "/inbox":
            status, body = await _handle_http_inbox(path or "")
            return (status, [("Content-Type", "application/json")], body.encode("utf-8"))
        return None

    IS_MODERN_WS = False


def _clean_device_id(raw) -> str:
    text = str(raw or "").strip().upper()
    cleaned = "".join(ch for ch in text if ch.isascii() and ch.isalnum())
    return cleaned if len(cleaned) == 4 else ""


def _clean_session_id(raw) -> str:
    text = str(raw or "").strip()
    cleaned = "".join(ch for ch in text if ch.isascii() and ch.isalnum())
    return cleaned[:24]


def _clean_invite_code(raw) -> str | None:
    text = str(raw or "").strip().upper()
    cleaned = "".join(ch for ch in text if ch.isascii() and ch.isalnum())
    return cleaned if 4 <= len(cleaned) <= 12 else None


def is_device_online(dev_id: str) -> bool:
    """Return True if at least one live socket is currently registered for dev_id."""
    if not dev_id:
        return False
    return any(sock in client_queues for sock in id_to_sockets.get(dev_id, ()))


def get_active_ws(dev_id: str):
    """Return an active outbound-ready websocket for dev_id, or None."""
    if not dev_id:
        return None
    ws = id_to_ws.get(dev_id)
    if ws is not None and ws in client_queues:
        return ws
    for cand in list(id_to_sockets.get(dev_id, ())):
        if cand in client_queues:
            id_to_ws[dev_id] = cand
            return cand
    return None


def notify_presence_watchers(changed_id: str):
    """Push updated presence lists to connected clients watching changed_id."""
    if not changed_id:
        return
    for watcher_ws, watched in list(client_watch_ids.items()):
        if watcher_ws not in client_queues or changed_id not in watched:
            continue
        online = sorted(fid for fid in watched if is_device_online(fid))
        enqueue_peer(watcher_ws, json.dumps({"type": "presence", "online": online}))


async def _evict_socket(old_ws):
    """Immediately clean up and close a superseded or dead websocket."""
    await cleanup_client(old_ws)
    try:
        await asyncio.wait_for(old_ws.close(), timeout=1.5)
    except Exception:
        pass


async def _probe_stale_socket(old_ws):
    """Verify if an older socket for the same Fixed ID is still alive; evict if dead."""
    if old_ws not in client_queues:
        return
    try:
        pong_waiter = await old_ws.ping()
        await asyncio.wait_for(pong_waiter, timeout=2.5)
    except Exception:
        await _evict_socket(old_ws)


async def register_device_id(ws, raw_id, raw_session=None) -> str:
    """Bind a Fixed 4-char ID (and optional session_id) to this websocket connection."""
    sess_id = _clean_session_id(raw_session)
    if sess_id:
        ws_to_session[ws] = sess_id

    dev_id = _clean_device_id(raw_id)
    if not dev_id:
        return ws_to_id.get(ws, "")

    old_id = ws_to_id.get(ws)
    if old_id and old_id != dev_id:
        socks = id_to_sockets.get(old_id)
        if socks is not None:
            socks.discard(ws)
            if not socks:
                id_to_sockets.pop(old_id, None)
        if id_to_ws.get(old_id) is ws:
            id_to_ws.pop(old_id, None)
            get_active_ws(old_id)
        if not is_device_online(old_id):
            notify_presence_watchers(old_id)

    was_online = is_device_online(dev_id)
    existing = [s for s in list(id_to_sockets.get(dev_id, ())) if s is not ws]

    ws_to_id[ws] = dev_id
    id_to_ws[dev_id] = ws
    id_to_sockets[dev_id].add(ws)
    if dev_id not in known_device_ids:
        known_device_ids.add(dev_id)
        _save_inbox()

    for old_ws in existing:
        if sess_id and ws_to_session.get(old_ws) == sess_id:
            await _evict_socket(old_ws)
        elif old_ws in client_queues:
            asyncio.create_task(_probe_stale_socket(old_ws))

    if not was_online:
        notify_presence_watchers(dev_id)
    return dev_id


def room_peers(channel: int, invite_code: str | None = None) -> list:
    """Return live peers on channel matching the given private invite_code (or public None)."""
    return [
        peer for peer in list(channels.get(channel, ()))
        if peer in client_queues and client_invite_codes.get(peer) == invite_code
    ]


def count_room_peers(channel: int, invite_code: str | None = None) -> int:
    """Count unique active devices in a public channel or private invite room."""
    seen = set()
    for peer in room_peers(channel, invite_code):
        seen.add(ws_to_id.get(peer) or id(peer))
    return len(seen)


async def broadcast_peer_count(channel: int, invite_code: str | None = None, exclude=None):
    """Notify clients in a public channel or private invite room of active peer count."""
    peers = room_peers(channel, invite_code)
    if not peers:
        return
    msg = json.dumps({
        "type": "peers",
        "channel": channel,
        "invite_code": invite_code or "",
        "count": count_room_peers(channel, invite_code),
    })
    for peer in peers:
        if peer is not exclude:
            enqueue_peer(peer, msg)


async def leave_other_channels(ws, keep_channel: int, prev_invite_code: str | None = None):
    """Remove client from any previously joined channels other than keep_channel."""
    old_channels = [ch for ch in list(client_channels.get(ws, ())) if ch != keep_channel]
    for ch in old_channels:
        channels[ch].discard(ws)
        client_channels[ws].discard(ch)
        if not channels[ch]:
            channels.pop(ch, None)
        else:
            await broadcast_peer_count(ch, prev_invite_code)


async def cleanup_client(ws):
    """Idempotently remove a client from queues, presence maps, and rooms."""
    queue = client_queues.pop(ws, None)
    if queue is None:
        return
    queue.close()
    sender_task = client_send_tasks.pop(ws, None)
    if sender_task is not None and not sender_task.done():
        sender_task.cancel()
        try:
            await sender_task
        except (asyncio.CancelledError, Exception):
            pass

    client_watch_ids.pop(ws, None)
    ws_to_session.pop(ws, None)
    left_code = client_invite_codes.pop(ws, None)
    dev_id = ws_to_id.pop(ws, None)
    if dev_id:
        socks = id_to_sockets.get(dev_id)
        if socks is not None:
            socks.discard(ws)
            if not socks:
                id_to_sockets.pop(dev_id, None)
        if id_to_ws.get(dev_id) is ws:
            id_to_ws.pop(dev_id, None)
            get_active_ws(dev_id)

    left_channels = list(client_channels.pop(ws, set()))
    for ch in left_channels:
        channels[ch].discard(ws)
        if not channels[ch]:
            channels.pop(ch, None)
        else:
            await broadcast_peer_count(ch, left_code)

    if dev_id and not is_device_online(dev_id):
        notify_presence_watchers(dev_id)


async def handler(ws):
    """Handle a single WebSocket client connection."""
    client_channels[ws] = set()
    client_invite_codes[ws] = None
    queue = PeerSendQueue(max_audio=AUDIO_QUEUE_MAX)
    client_queues[ws] = queue
    sender_task = asyncio.create_task(_client_sender(ws, queue))
    client_send_tasks[ws] = sender_task
    remote = getattr(ws, "remote_address", "client")
    log.info("Client connected: %s", remote)

    try:
        async for message in ws:
            if isinstance(message, bytes):
                await handle_audio(ws, message)
            elif isinstance(message, str):
                await handle_text(ws, message)
    except Exception as e:
        log.debug("Client loop exception: %s", e)
    finally:
        await cleanup_client(ws)
        log.info("Client disconnected: %s", remote)


async def handle_audio(sender, data: bytes):
    """Parse an audio packet and relay it to other clients on the same room/channel."""
    if len(data) < HEADER_LEN:
        return

    if data[:4] != MAGIC:
        return

    if sender not in ws_to_id:
        await register_device_id(sender, data[4:8].decode("ascii", errors="ignore"))

    channel = data[8]
    sender_code = client_invite_codes.get(sender)
    active_channels = client_channels.get(sender, set())

    # Only auto-join on audio if client hasn't joined any room yet; drop stale packets from prior rooms
    if not active_channels:
        join_channel(sender, channel)
        await broadcast_peer_count(channel, sender_code)
    elif channel not in active_channels:
        return

    # Forward only to peers on the matching channel and invite_code scope (never back to same device_id)
    sender_id = ws_to_id.get(sender)
    for peer in list(channels[channel]):
        if peer is not sender and client_invite_codes.get(peer) == sender_code:
            if sender_id and ws_to_id.get(peer) == sender_id:
                continue
            enqueue_peer(peer, data)


async def handle_text(ws, text: str):
    """Handle JSON control messages: join, register, presence, invite, invite_reply."""
    try:
        msg = json.loads(text)
    except json.JSONDecodeError:
        return

    mtype = msg.get("type")

    if mtype == "register":
        dev_id = await register_device_id(ws, msg.get("device_id"), msg.get("session_id"))
        if dev_id:
            enqueue_peer(ws, json.dumps({"type": "registered", "device_id": dev_id}))
            await flush_inbox(ws, dev_id)
        return

    if mtype == "presence":
        raw_ids = msg.get("ids") or []
        watched = []
        seen = set()
        if isinstance(raw_ids, list):
            for raw in raw_ids[:60]:
                nid = _clean_device_id(raw)
                if nid and nid not in seen:
                    seen.add(nid)
                    watched.append(nid)
        client_watch_ids[ws] = seen
        online = [nid for nid in watched if is_device_online(nid)]
        enqueue_peer(ws, json.dumps({"type": "presence", "online": online}))
        req_ch = msg.get("channel")
        if isinstance(req_ch, int) and req_ch in client_channels.get(ws, set()):
            req_code = _clean_invite_code(msg.get("invite_code"))
            if req_code == client_invite_codes.get(ws):
                enqueue_peer(ws, json.dumps({
                    "type": "peers",
                    "channel": req_ch,
                    "invite_code": req_code or "",
                    "count": count_room_peers(req_ch, req_code),
                }))
        return

    if mtype == "invite":
        to_id = _clean_device_id(msg.get("to"))
        from_id = ws_to_id.get(ws) or _clean_device_id(msg.get("from"))
        invite_code = _clean_invite_code(msg.get("invite_code")) or ""
        ch = msg.get("channel")
        if not to_id or not invite_code or not isinstance(ch, int):
            enqueue_peer(ws, json.dumps({"type": "invite_status", "to": to_id, "ok": False, "reason": "invalid"}))
            return
        invite_ev = {
            "type": "invite_incoming",
            "from": from_id or "????",
            "invite_code": invite_code,
            "channel": ch,
        }
        target_ws = get_active_ws(to_id)
        if target_ws is None:
            if to_id not in known_device_ids:
                enqueue_peer(ws, json.dumps({"type": "invite_status", "to": to_id, "ok": False, "reason": "not_found"}))
                return
            queue_offline_event(to_id, invite_ev, dedup_key=f"inv:{from_id}:{invite_code}")
            enqueue_peer(ws, json.dumps({
                "type": "invite_status",
                "to": to_id,
                "ok": True,
                "queued": True,
                "invite_code": invite_code,
            }))
            return
        enqueue_peer(target_ws, json.dumps(invite_ev))
        enqueue_peer(ws, json.dumps({
            "type": "invite_status",
            "to": to_id,
            "ok": True,
            "invite_code": invite_code,
        }))
        return

    if mtype == "friend_request":
        to_id = _clean_device_id(msg.get("to"))
        from_id = ws_to_id.get(ws) or _clean_device_id(msg.get("from"))
        if not to_id or to_id == from_id:
            enqueue_peer(ws, json.dumps({"type": "friend_status", "to": to_id, "ok": False, "reason": "invalid"}))
            return
        target_ws = get_active_ws(to_id)
        if target_ws is None and to_id not in known_device_ids:
            enqueue_peer(ws, json.dumps({"type": "friend_status", "to": to_id, "ok": False, "reason": "not_found"}))
            return
        req_ev = {"type": "friend_request", "from": from_id or "????"}
        if target_ws is None:
            queue_offline_event(to_id, req_ev, dedup_key=f"freq:{from_id}")
            enqueue_peer(ws, json.dumps({"type": "friend_status", "to": to_id, "ok": True, "queued": True}))
            return
        enqueue_peer(target_ws, json.dumps(req_ev))
        enqueue_peer(ws, json.dumps({"type": "friend_status", "to": to_id, "ok": True}))
        return

    if mtype == "friend_reply":
        to_id = _clean_device_id(msg.get("to"))
        from_id = ws_to_id.get(ws) or _clean_device_id(msg.get("from"))
        accepted = bool(msg.get("accepted"))
        if not to_id:
            return
        rep_ev = {"type": "friend_reply", "from": from_id or "????", "accepted": accepted}
        target_ws = get_active_ws(to_id)
        if target_ws is not None:
            enqueue_peer(target_ws, json.dumps(rep_ev))
        elif accepted and to_id in known_device_ids:
            queue_offline_event(to_id, rep_ev, dedup_key=f"frep:{from_id}")
        return

    if mtype == "invite_reply":
        to_id = _clean_device_id(msg.get("to"))
        from_id = ws_to_id.get(ws) or _clean_device_id(msg.get("from"))
        invite_code = _clean_invite_code(msg.get("invite_code")) or ""
        target_ws = get_active_ws(to_id)
        if target_ws is not None:
            enqueue_peer(target_ws, json.dumps({
                "type": "invite_reply",
                "from": from_id or "????",
                "accepted": bool(msg.get("accepted")),
                "invite_code": invite_code,
            }))
        return

    if mtype == "chat":
        text = str(msg.get("text") or "").strip()[:400]
        if not text:
            return
        if msg.get("device_id") or msg.get("from"):
            await register_device_id(ws, msg.get("device_id") or msg.get("from"), msg.get("session_id"))
        from_id = ws_to_id.get(ws) or _clean_device_id(msg.get("from")) or "????"
        to_id = _clean_device_id(msg.get("to"))
        mentions = []
        for raw_m in (msg.get("mentions") or [])[:10]:
            mid = _clean_device_id(raw_m)
            if mid and mid not in mentions:
                mentions.append(mid)

        if to_id:
            dm_ev = {
                "type": "chat",
                "from": from_id,
                "to": to_id,
                "dm": True,
                "text": text,
                "mentions": mentions,
            }
            target_ws = get_active_ws(to_id)
            if target_ws is None:
                if not msg.get("from_invite"):
                    queue_offline_event(to_id, dm_ev)
                enqueue_peer(ws, json.dumps({"type": "chat_status", "to": to_id, "ok": True, "queued": True}))
                return
            enqueue_peer(target_ws, json.dumps(dm_ev))
            return

        ch = msg.get("channel")
        if not isinstance(ch, int) or not (0 <= ch <= 255):
            ch = next(iter(client_channels.get(ws, ())), 1)
        code = _clean_invite_code(msg.get("invite_code"))
        if ws in client_invite_codes and code is None and ch in client_channels.get(ws, set()):
            code = client_invite_codes.get(ws)
        payload = json.dumps({
            "type": "chat",
            "from": from_id,
            "channel": ch,
            "invite_code": code or "",
            "dm": False,
            "text": text,
            "mentions": mentions,
        })
        delivered = set()
        for peer in room_peers(ch, code):
            if peer is not ws:
                enqueue_peer(peer, payload)
                delivered.add(peer)
        for mid in mentions:
            tag_ev = {
                "type": "tag_alert",
                "from": from_id,
                "to": mid,
                "channel": ch,
                "invite_code": code or "",
                "text": text,
            }
            target_ws = get_active_ws(mid)
            if target_ws is not None and target_ws is not ws and target_ws not in delivered:
                enqueue_peer(target_ws, json.dumps(tag_ev))
            elif target_ws is None and mid != from_id:
                queue_offline_event(mid, tag_ev)
        return

    if mtype == "join":
        ch = msg.get("channel")
        if isinstance(ch, int) and 0 <= ch <= 255:
            if msg.get("device_id"):
                await register_device_id(ws, msg.get("device_id"), msg.get("session_id"))
            new_code = _clean_invite_code(msg.get("invite_code"))
            prev_code = client_invite_codes.get(ws)
            prev_ch_set = set(client_channels.get(ws, set()))
            already = ch in prev_ch_set and prev_code == new_code
            await leave_other_channels(ws, ch, prev_invite_code=prev_code)
            client_invite_codes[ws] = new_code
            if not already and ch in prev_ch_set and prev_code != new_code:
                await broadcast_peer_count(ch, prev_code)
            join_channel(ws, ch)
            count = count_room_peers(ch, new_code)
            enqueue_peer(ws, json.dumps({
                "type": "joined",
                "channel": ch,
                "invite_code": new_code or "",
                "peers": count,
            }))
            if ws_to_id.get(ws):
                await flush_inbox(ws, ws_to_id[ws])
            if not already:
                await broadcast_peer_count(ch, new_code, exclude=ws)
            remote = getattr(ws, "remote_address", "client")
            log.info("Client %s joined channel %d (code=%s, %d peers)", remote, ch, new_code or "PUBLIC", count)


def join_channel(ws, channel: int):
    """Register a client on a channel."""
    channels[channel].add(ws)
    client_channels[ws].add(channel)
    remote = getattr(ws, "remote_address", "client")
    log.info("Client %s on channel %d (%d unique)", remote, channel, count_room_peers(channel, client_invite_codes.get(ws)))


async def main():
    port = int(os.environ.get("PORT", 10000))
    log.info("Starting relay server on 0.0.0.0:%d", port)

    if IS_MODERN_WS:
        server = await serve(
            handler,
            "0.0.0.0",
            port,
            process_request=health_check,
            ping_interval=10,
            ping_timeout=8,
            max_size=2**16,
        )
        await server.serve_forever()
    else:
        async with serve(
            handler,
            "0.0.0.0",
            port,
            process_request=health_check,
            ping_interval=10,
            ping_timeout=8,
            max_size=2**16,
        ):
            await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
