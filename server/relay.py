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
from collections import defaultdict

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("relay")

# channel (int) -> set of connected websocket clients
channels: dict[int, set] = defaultdict(set)
# websocket -> active channel(s) the client is on
client_channels: dict = {}

MAGIC = b"WALK"
HEADER_LEN = 4 + 4 + 1  # magic(4) + device_id(4) + channel(1)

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


async def broadcast_peer_count(channel: int):
    """Notify clients on a channel how many clients are currently online there."""
    peers = list(channels.get(channel, ()))
    if not peers:
        return
    msg = json.dumps({"type": "peers", "channel": channel, "count": len(peers)})
    await asyncio.gather(
        *(peer.send(msg) for peer in peers),
        return_exceptions=True,
    )


async def leave_other_channels(ws, keep_channel: int):
    """Remove client from any previously joined channels other than keep_channel."""
    old_channels = [ch for ch in list(client_channels.get(ws, ())) if ch != keep_channel]
    for ch in old_channels:
        channels[ch].discard(ws)
        client_channels[ws].discard(ch)
        if not channels[ch]:
            channels.pop(ch, None)
        else:
            await broadcast_peer_count(ch)


async def handler(ws):
    """Handle a single WebSocket client connection."""
    client_channels[ws] = set()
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
        # Clean up: remove client from all channels and notify remaining peers
        left_channels = list(client_channels.pop(ws, set()))
        for ch in left_channels:
            channels[ch].discard(ws)
            if not channels[ch]:
                channels.pop(ch, None)
            else:
                await broadcast_peer_count(ch)
        log.info("Client disconnected: %s", remote)


async def handle_audio(sender, data: bytes):
    """Parse an audio packet and relay it to other clients on the same channel."""
    if len(data) < HEADER_LEN:
        return

    if data[:4] != MAGIC:
        return

    channel = data[8]

    # Auto-join the channel on first audio send if not already on it
    if channel not in client_channels.get(sender, set()):
        await leave_other_channels(sender, channel)
        join_channel(sender, channel)
        await broadcast_peer_count(channel)

    # Forward to everyone else on this channel
    peers = [c for c in channels[channel] if c is not sender]
    if peers:
        await asyncio.gather(
            *(peer.send(data) for peer in peers),
            return_exceptions=True,
        )


async def handle_text(ws, text: str):
    """Handle JSON text messages (e.g. channel join requests)."""
    try:
        msg = json.loads(text)
    except json.JSONDecodeError:
        return

    if msg.get("type") == "join":
        ch = msg.get("channel")
        if isinstance(ch, int) and 0 <= ch <= 255:
            await leave_other_channels(ws, ch)
            already = ch in client_channels.get(ws, set())
            join_channel(ws, ch)
            count = len(channels[ch])
            try:
                await ws.send(json.dumps({"type": "joined", "channel": ch, "peers": count}))
            except Exception:
                pass
            if not already:
                await broadcast_peer_count(ch)
            remote = getattr(ws, "remote_address", "client")
            log.info("Client %s joined channel %d via JSON (%d peers)", remote, ch, count)


def join_channel(ws, channel: int):
    """Register a client on a channel."""
    channels[channel].add(ws)
    client_channels[ws].add(channel)
    remote = getattr(ws, "remote_address", "client")
    log.info("Client %s on channel %d (%d peers)", remote, channel, len(channels[channel]))


async def main():
    port = int(os.environ.get("PORT", 10000))
    log.info("Starting relay server on 0.0.0.0:%d", port)

    if IS_MODERN_WS:
        server = await serve(
            handler,
            "0.0.0.0",
            port,
            process_request=health_check,
            ping_interval=25,
            ping_timeout=20,
            max_size=2**16,
        )
        await server.serve_forever()
    else:
        async with serve(
            handler,
            "0.0.0.0",
            port,
            process_request=health_check,
            ping_interval=25,
            ping_timeout=20,
            max_size=2**16,
        ):
            await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
