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
import logging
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

# Compatibility: modern websockets (>= 13.0) vs older websockets (< 13.0)
try:
    from websockets.asyncio.server import serve

    def health_check(connection, request):
        """Respond to plain HTTP GET / with 200 OK so Render health check passes."""
        if getattr(request, "path", "") in ("/", "/health", "/healthz"):
            return connection.respond(HTTPStatus.OK, "OK\n")
        return None

    IS_MODERN_WS = True

except ImportError:
    from websockets.server import serve

    async def health_check(path, request_headers):
        if path in ("/", "/health", "/healthz"):
            return (HTTPStatus.OK, [], b"OK\n")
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

    # Forward only to peers on the matching channel and invite_code scope
    for peer in list(channels[channel]):
        if peer is not sender and client_invite_codes.get(peer) == sender_code:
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
        target_ws = get_active_ws(to_id)
        if target_ws is None:
            enqueue_peer(ws, json.dumps({"type": "invite_status", "to": to_id, "ok": False, "reason": "offline"}))
            return
        enqueue_peer(target_ws, json.dumps({
            "type": "invite_incoming",
            "from": from_id or "????",
            "invite_code": invite_code,
            "channel": ch,
        }))
        enqueue_peer(ws, json.dumps({
            "type": "invite_status",
            "to": to_id,
            "ok": True,
            "invite_code": invite_code,
        }))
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
            target_ws = get_active_ws(to_id)
            if target_ws is None:
                enqueue_peer(ws, json.dumps({"type": "chat_status", "to": to_id, "ok": False, "reason": "offline"}))
                return
            enqueue_peer(target_ws, json.dumps({
                "type": "chat",
                "from": from_id,
                "to": to_id,
                "dm": True,
                "text": text,
                "mentions": mentions,
            }))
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
            target_ws = get_active_ws(mid)
            if target_ws is not None and target_ws is not ws and target_ws not in delivered:
                enqueue_peer(target_ws, json.dumps({
                    "type": "tag_alert",
                    "from": from_id,
                    "to": mid,
                    "channel": ch,
                    "invite_code": code or "",
                    "text": text,
                }))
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
