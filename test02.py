import os
import socket
import threading
import sys
import time
import json
import numpy as np
import sounddevice as sd

from walkie_net import (
    SAMPLE_RATE,
    CHUNK_SIZE,
    BUFFER_SIZE,
    MAGIC_HEADER,
    TEXT_HEADER,
    BASE_PORT,
    DEFAULT_RELAY_URL,
    TX_GAIN,
    RX_GAIN,
    SimpleWebSocket,
    NoiseGate,
    AudioPlaybackQueue,
    normalize_relay_url,
    get_broadcast_targets,
    get_my_ip,
)
from walkie_friends import (
    FriendsStore,
    LanPresenceService,
    normalize_fixed_id,
    normalize_invite_code,
    generate_invite_code,
    compute_wire_channel,
    extract_mentions,
    format_chat_entry,
    send_windows_notification,
)

CHANNELS = 1
DTYPE = 'int16'

friends_store = FriendsStore()
MY_FIXED_ID = friends_store.fixed_id
MY_DEVICE_ID = friends_store.device_id_bytes
SESSION_ID = os.urandom(6).hex()
running = True
is_transmitting = False
current_channel = 1
is_private_mode = False
active_invite_code = ""
pending_invite = None
active_ws = None
rx_queue = None
lan_presence = LanPresenceService(MY_DEVICE_ID, MY_FIXED_ID)


def _wire_channel() -> int:
    return compute_wire_channel(current_channel, is_private_mode, active_invite_code)


def _room_label() -> str:
    if active_invite_code:
        return f"INV {active_invite_code}"
    prefix = "PVT" if is_private_mode else "PUB"
    return f"{prefix} CH {current_channel}"


def _send_cloud_join(ws=None):
    target_ws = ws or active_ws
    if not target_ws or not target_ws.connected:
        return
    payload = {
        "type": "join",
        "channel": _wire_channel(),
        "device_id": MY_FIXED_ID,
        "session_id": SESSION_ID,
    }
    if active_invite_code:
        payload["invite_code"] = active_invite_code
    target_ws.send_text(json.dumps(payload))


def _send_chat_message(use_cloud: bool, text: str, to_id: str = ""):
    text = (text or "").strip()[:400]
    if not text:
        return
    clean_to = normalize_fixed_id(to_id) if to_id else ""
    mentions = extract_mentions(text, friends_store.list_friends())
    entry = format_chat_entry(
        from_id=MY_FIXED_ID,
        text=text,
        to_id=clean_to,
        dm=bool(clean_to),
        local_id=MY_FIXED_ID,
        friends_store=friends_store,
        mentions=mentions,
    )
    print(entry["line"])
    if use_cloud and active_ws and active_ws.connected:
        active_ws.send_text(json.dumps({
            "type": "chat",
            "from": MY_FIXED_ID,
            "device_id": MY_FIXED_ID,
            "to": clean_to,
            "channel": _wire_channel(),
            "invite_code": active_invite_code,
            "text": text,
            "mentions": mentions,
        }))
    else:
        wire_ch = _wire_channel()
        body = json.dumps({"text": text, "to": clean_to, "mentions": mentions}).encode("utf-8")
        pkt = TEXT_HEADER + MY_DEVICE_ID + bytes([wire_ch]) + body
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            for addr, p in get_broadcast_targets(BASE_PORT + wire_ch):
                try:
                    sock.sendto(pkt, (addr, p))
                except Exception:
                    pass
        finally:
            sock.close()


def send_loop_lan(extra_peers: list):
    """Continuously drains mic and broadcasts UDP audio when is_transmitting is True."""
    global running, is_transmitting, current_channel
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

    gate = NoiseGate()
    try:
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE, blocksize=CHUNK_SIZE) as stream:
            while running:
                audio_chunk, _ = stream.read(CHUNK_SIZE)
                if not is_transmitting:
                    gate.reset()
                    continue
                if not gate.allow_numpy(audio_chunk):
                    continue
                ch = _wire_channel()
                port = BASE_PORT + ch
                targets = get_broadcast_targets(port)
                for peer in extra_peers:
                    targets.append((peer, port))

                header = MAGIC_HEADER + MY_DEVICE_ID + bytes([ch])
                boosted = np.clip(audio_chunk.astype(np.float32) * TX_GAIN, -32768, 32767).astype(np.int16)
                packet = header + boosted.tobytes()
                for addr, p in targets:
                    try:
                        sock.sendto(packet, (addr, p))
                    except Exception:
                        pass
    except Exception as e:
        print(f"[!] Mic input error: {e}")


def receive_loop_lan():
    """Listens for LAN UDP broadcasts on the active room/channel (always listening)."""
    global running
    sock = None
    bound_channel = None

    with sd.OutputStream(samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE, blocksize=0) as stream:
        while running:
            ch = _wire_channel()
            if ch != bound_channel or sock is None:
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
                port = BASE_PORT + ch
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    if hasattr(socket, "SIO_UDP_CONNRESET"):
                        try:
                            sock.ioctl(socket.SIO_UDP_CONNRESET, False)
                        except Exception:
                            pass
                    sock.settimeout(0.5)
                    sock.bind(('', port))
                    bound_channel = ch
                    lan_presence.start(ch)
                    print(f"[*] LAN Receiver listening on {_room_label()} (Wire CH {ch}, Port {port}, {lan_presence.room_peer_count(ch)} online)...")
                except Exception as e:
                    print(f"[!] Bind error on port {port}: {e}")
                    time.sleep(1.0)
                    continue

            try:
                packet, addr = sock.recvfrom(max(BUFFER_SIZE + 64, 2048))
            except (socket.timeout, ConnectionResetError):
                continue
            except Exception:
                sock = None
                continue

            if lan_presence.observe_packet(packet, ch, addr=addr):
                continue
            if not packet or len(packet) < 9:
                continue
            if packet[:4] == TEXT_HEADER:
                if packet[4:8] != MY_DEVICE_ID and packet[8] == ch:
                    try:
                        payload = json.loads(packet[9:].decode("utf-8"))
                        to_id = normalize_fixed_id(payload.get("to", ""))
                        if not to_id or to_id == MY_FIXED_ID:
                            entry = format_chat_entry(
                                from_id=packet[4:8].decode("ascii", errors="ignore"),
                                text=payload.get("text", ""),
                                to_id=to_id,
                                dm=bool(to_id),
                                local_id=MY_FIXED_ID,
                                friends_store=friends_store,
                                mentions=payload.get("mentions"),
                            )
                            print("\n" + entry["line"])
                    except Exception:
                        pass
                continue
            if packet[:4] != MAGIC_HEADER:
                continue
            if packet[4:8] == MY_DEVICE_ID or packet[8] != ch:
                continue

            raw_audio = packet[9:]
            usable = len(raw_audio) - (len(raw_audio) % 2)
            if usable <= 0:
                continue
            audio_data = np.frombuffer(raw_audio[:usable], dtype=np.int16)
            boosted = np.clip(audio_data.astype(np.float32) * RX_GAIN, -32768, 32767).astype(np.int16)
            stream.write(boosted)

    if sock:
        try:
            sock.close()
        except Exception:
            pass


def send_loop_cloud():
    """Continuously drains mic and sends audio over active WebSocket when is_transmitting is True."""
    global running, is_transmitting, active_ws
    gate = NoiseGate()
    try:
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE, blocksize=CHUNK_SIZE) as stream:
            while running:
                audio_chunk, _ = stream.read(CHUNK_SIZE)
                ws = active_ws
                if not is_transmitting or not ws or not ws.connected:
                    gate.reset()
                    continue
                if not gate.allow_numpy(audio_chunk):
                    continue
                ch = _wire_channel()
                header = MAGIC_HEADER + MY_DEVICE_ID + bytes([ch])
                boosted = np.clip(audio_chunk.astype(np.float32) * TX_GAIN, -32768, 32767).astype(np.int16)
                ws.send_binary(header + boosted.tobytes())
    except Exception as e:
        print(f"[!] Mic input error: {e}")


def run_cloud_connection(relay_url: str, out_stream):
    """Connect and automatically maintain/reconnect the WebSocket relay connection."""
    global running, active_ws, rx_queue, pending_invite
    reconnect_event = threading.Event()

    def _play_cloud_packet(data):
        if not running:
            return
        if data[4:8] == MY_DEVICE_ID or data[8] != _wire_channel():
            return
        raw_audio = data[9:]
        usable = len(raw_audio) - (len(raw_audio) % 2)
        if usable <= 0:
            return
        audio_data = np.frombuffer(raw_audio[:usable], dtype=np.int16)
        boosted = np.clip(audio_data.astype(np.float32) * RX_GAIN, -32768, 32767).astype(np.int16)
        try:
            out_stream.write(boosted)
        except Exception:
            pass

    rx_queue = AudioPlaybackQueue(max_packets=6, on_packet=_play_cloud_packet)
    rx_queue.start()

    def on_ws_message(data, opcode):
        global pending_invite
        if opcode == 0x02:
            if not data or len(data) < 9 or data[:4] != MAGIC_HEADER:
                return
            if data[4:8] == MY_DEVICE_ID or data[8] != _wire_channel():
                return
            rx_queue.push(data)
        elif opcode == 0x01:
            try:
                msg = json.loads(data.decode('utf-8'))
                mtype = msg.get("type")
                if mtype == "joined":
                    code = msg.get("invite_code") or "PUBLIC/PRIVATE"
                    print(f"[+] Joined wire CH {msg.get('channel')} ({code}) - {msg.get('peers', 1)} online")
                elif mtype == "peers":
                    if msg.get("channel") == _wire_channel() and msg.get("invite_code", "") == active_invite_code:
                        print(f"[*] {_room_label()} now has {msg.get('count', 1)} device(s) online")
                elif mtype == "presence":
                    online = set(msg.get("online") or [])
                    print(f"\n[*] Fixed ID: {MY_FIXED_ID} | Saved Friends:")
                    for f in friends_store.list_friends():
                        tag = "ON " if f["id"] in online else "OFF"
                        print(f"    [{tag}] {f['name']} ({f['id']})")
                elif mtype == "invite_incoming":
                    pending_invite = msg
                    who = friends_store.display_name(msg.get("from", ""))
                    code = msg.get("invite_code", "")
                    send_windows_notification(
                        f"Invite from @{who}",
                        f"Private Room Code: {code} — Type /accept or open app to join!",
                    )
                    print(f"\n[!] @TAG INVITE from @{who} -> Room {code}! Type /accept or /decline")
                elif mtype == "chat":
                    is_dm = bool(msg.get("dm"))
                    if is_dm or (
                        msg.get("channel") == _wire_channel()
                        and msg.get("invite_code", "") == active_invite_code
                    ):
                        entry = format_chat_entry(
                            from_id=msg.get("from", ""),
                            text=msg.get("text", ""),
                            to_id=msg.get("to", ""),
                            dm=is_dm,
                            local_id=MY_FIXED_ID,
                            friends_store=friends_store,
                            mentions=msg.get("mentions"),
                        )
                        if (entry["dm"] or entry["tagged_me"]) and not msg.get("from_invite"):
                            who = friends_store.display_name(msg.get("from", ""))
                            send_windows_notification(f"@{who}", entry["text"])
                        print("\n" + entry["line"])
                elif mtype == "tag_alert":
                    room_tag = msg.get("invite_code") or f"CH {msg.get('channel', 1)}"
                    entry = format_chat_entry(
                        from_id=msg.get("from", ""),
                        text=msg.get("text", ""),
                        local_id=MY_FIXED_ID,
                        friends_store=friends_store,
                        mentions=[MY_FIXED_ID],
                        tag_room=room_tag,
                    )
                    who = friends_store.display_name(msg.get("from", ""))
                    send_windows_notification(f"@{who} tagged you ({room_tag})", entry["text"])
                    print("\n" + entry["line"])
                elif mtype == "chat_status":
                    who = friends_store.display_name(msg.get("to", ""))
                    if msg.get("queued"):
                        print(f"[*] Queued message for {who} (delivers when online)")
                    elif not msg.get("ok"):
                        print(f"[!] {who} is offline")
                elif mtype == "invite_status":
                    who = friends_store.display_name(msg.get("to", ""))
                    code = msg.get("invite_code", "")
                    if msg.get("ok") and msg.get("queued"):
                        print(f"[*] Invite queued for {who} (Room {code} - delivers when online)")
                    elif msg.get("ok"):
                        print(f"[+] Invite sent to {who} (Room {code})")
                    else:
                        print(f"[!] {who} is offline (share code {code})")
                elif mtype == "invite_reply":
                    who = friends_store.display_name(msg.get("from", ""))
                    print(f"[*] {who} {'ACCEPTED' if msg.get('accepted') else 'DECLINED'} invite")
                elif mtype == "info":
                    print(f"[Server] {msg.get('message', '')}")
            except Exception:
                pass

    def on_ws_close():
        if running:
            print("[!] Relay connection dropped. Reconnecting...")
            reconnect_event.set()

    def manager_loop():
        global active_ws
        while running:
            reconnect_event.clear()
            ws = SimpleWebSocket(relay_url, on_message=on_ws_message, on_close=on_ws_close)
            ok = ws.connect_with_retry(
                max_wait_seconds=65,
                stop_check=lambda: not running,
                on_status=lambda msg: print(f"[*] {msg}"),
            )
            if not running:
                ws.close()
                break
            if ok:
                active_ws = ws
                _send_cloud_join(ws)
                reconnect_event.wait()
                active_ws = None
                ws.close()
                if running:
                    time.sleep(2.5)
            else:
                print(f"[!] Could not reach relay ({ws.last_error}). Retrying in 5s...")
                time.sleep(5.0)

    threading.Thread(target=manager_loop, daemon=True).start()


def _sync_room_change(use_cloud: bool):
    if rx_queue:
        rx_queue.clear()
    if use_cloud:
        _send_cloud_join()
    else:
        lan_presence.set_channel(_wire_channel())


def input_command_loop(use_cloud: bool):
    """Handle Enter full-duplex talk/mute toggle, channel/mode/invite commands, and quit."""
    global is_transmitting, running, current_channel, is_private_mode, active_invite_code, pending_invite
    try:
        while running:
            raw_cmd = input().strip()
            cmd = raw_cmd.lower()
            if cmd == 'q':
                break
            if cmd in ['1', '2', '3', '4', '5', '6']:
                active_invite_code = ""
                current_channel = int(cmd)
                _sync_room_change(use_cloud)
                print(f"[+] Switched to {_room_label()}")
                continue
            if cmd in ('p', '/private'):
                active_invite_code = ""
                is_private_mode = True
                _sync_room_change(use_cloud)
                print(f"[+] Private Isolated Mode: {_room_label()}")
                continue
            if cmd in ('u', '/public'):
                active_invite_code = ""
                is_private_mode = False
                _sync_room_change(use_cloud)
                print(f"[+] Public Mode: {_room_label()}")
                continue
            if cmd == '/friends':
                friends = friends_store.list_friends()
                if use_cloud:
                    print(f"[*] My Fixed ID: {MY_FIXED_ID} | Saved Friends ({len(friends)}):")
                    for f in friends:
                        print(f"    - {f['name']} ({f['id']})")
                    if active_ws and active_ws.connected and friends:
                        active_ws.send_text(json.dumps({"type": "presence", "ids": friends_store.friend_ids()}))
                else:
                    lan_presence.probe_now()
                    online = lan_presence.online_friend_ids(friends_store.friend_ids())
                    room_cnt = lan_presence.room_peer_count(_wire_channel(), include_self=True)
                    print(f"[*] My Fixed ID: {MY_FIXED_ID} | {_room_label()}: {room_cnt} online | Friends ({len(online)}/{len(friends)}):")
                    for f in friends:
                        tag = "ON " if f["id"] in online else "OFF"
                        print(f"    [{tag}] {f['name']} ({f['id']})")
                continue
            if cmd == '/peers' and not use_cloud:
                lan_presence.probe_now()
                room_cnt = lan_presence.room_peer_count(_wire_channel(), include_self=True)
                print(f"[*] {_room_label()} (LAN) has {room_cnt} device(s) online")
                continue
            if cmd.startswith('/add '):
                parts = raw_cmd[5:].strip().split(maxsplit=1)
                fid = parts[0] if parts else ""
                fname = parts[1] if len(parts) > 1 else ""
                _, msg = friends_store.add_friend(fid, fname)
                print(f"[*] {msg}")
                continue
            if cmd.startswith('/invite '):
                fid = normalize_fixed_id(raw_cmd[8:])
                if not fid or fid == MY_FIXED_ID:
                    print("[!] Enter valid 4-char friend ID (not your own)")
                    continue
                if not active_invite_code:
                    active_invite_code = generate_invite_code()
                    is_private_mode = True
                    _sync_room_change(use_cloud)
                tag_text = f"@{fid} invited you to Private Room {active_invite_code}!"
                if use_cloud and active_ws and active_ws.connected:
                    active_ws.send_text(json.dumps({
                        "type": "invite", "to": fid, "from": MY_FIXED_ID,
                        "invite_code": active_invite_code, "channel": _wire_channel(),
                    }))
                    _send_chat_message(True, tag_text, to_id=fid)
                else:
                    _send_chat_message(False, tag_text, to_id=fid)
                    print(f"[*] Share Private Invite Code {active_invite_code} with {fid}")
                continue
            if cmd == '/code' or cmd.startswith('/code '):
                arg = raw_cmd[5:].strip()
                code = normalize_invite_code(arg) if arg else generate_invite_code()
                if not code:
                    print("[!] Code must be 4-12 letters/digits")
                    continue
                active_invite_code = code
                is_private_mode = True
                _sync_room_change(use_cloud)
                print(f"[+] Joined Private Invite Room: {code}")
                continue
            if cmd in ('/accept', '/decline') and pending_invite:
                accepted = (cmd == '/accept')
                inv = pending_invite
                pending_invite = None
                if use_cloud and active_ws and active_ws.connected:
                    active_ws.send_text(json.dumps({
                        "type": "invite_reply", "to": inv.get("from", ""),
                        "from": MY_FIXED_ID, "accepted": accepted,
                        "invite_code": inv.get("invite_code", ""),
                    }))
                if accepted:
                    active_invite_code = normalize_invite_code(inv.get("invite_code", ""))
                    is_private_mode = True
                    _sync_room_change(use_cloud)
                    print(f"[+] Accepted invite -> Room {active_invite_code}")
                else:
                    print("[*] Declined invite.")
                continue
            if cmd.startswith('/say ') or cmd.startswith('/chat '):
                msg_text = raw_cmd.split(None, 1)[1] if len(raw_cmd.split(None, 1)) > 1 else ""
                _send_chat_message(use_cloud, msg_text)
                continue
            if cmd.startswith('/dm '):
                parts = raw_cmd[4:].strip().split(None, 1)
                if len(parts) < 2:
                    print("[!] Usage: /dm <4-char ID> <message>")
                else:
                    _send_chat_message(use_cloud, parts[1], to_id=parts[0])
                continue
            if cmd.startswith('@'):
                _send_chat_message(use_cloud, raw_cmd)
                continue

            if is_transmitting:
                is_transmitting = False
                print(f"-- [MIC MUTED] Listening on {_room_label()}... --")
            else:
                is_transmitting = True
                mode_tag = "Cloud Relay" if use_cloud else "LAN Broadcast"
                print(f">> [TX+RX LIVE on {_room_label()} ({mode_tag})] Always listening — [ENTER] to mute mic <<")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        print("\n[*] Exiting Walkie-Talkie...")
        running = False
        lan_presence.stop()


def main():
    global current_channel, active_ws
    local_ip = get_my_ip()
    print("=" * 60)
    print("       Multi-User Group Walkie-Talkie (PC Console)")
    print("=" * 60)
    print(f"My Permanent Fixed ID: {MY_FIXED_ID} | My IP: {local_ip}")

    print("\nSelect mode:")
    print("  1. LAN Mode (local Wi-Fi, zero-config)")
    print("  2. Cloud Mode (Render relay, global internet)")
    mode_input = input("Enter mode [1/2] (Default 2 - Cloud): ").strip()
    use_cloud = mode_input != "1"

    print("\nSelect a Channel (1 to 6) to connect with your Android phones:")
    ch_input = input("Enter Channel [1-6] (Default 1): ").strip()
    current_channel = int(ch_input) if ch_input in ['1', '2', '3', '4', '5', '6'] else 1

    print("[+] Controls: [ENTER] = Talk+Listen | [1-6] CH | /private /public | /friends /add /invite /code | /say /dm | q Quit")

    if use_cloud:
        relay_input = input(f"Enter relay URL (Press Enter for default: {DEFAULT_RELAY_URL}): ").strip()
        relay_url = normalize_relay_url(relay_input) if relay_input else DEFAULT_RELAY_URL

        print("-" * 60)
        print(f"[+] Relay Target: {relay_url} | {_room_label()}")
        print("[+] Render free servers sleep when idle; first wake-up can take ~25-45s.")
        print("-" * 60)

        out_stream = sd.OutputStream(samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE, blocksize=0)
        out_stream.start()

        run_cloud_connection(relay_url, out_stream)
        threading.Thread(target=send_loop_cloud, daemon=True).start()

        try:
            input_command_loop(use_cloud=True)
        finally:
            if rx_queue:
                rx_queue.stop()
            if active_ws:
                active_ws.close()
            out_stream.stop()
            out_stream.close()
            sys.exit(0)
    else:
        extra_input = input("Optional direct phone IPs (comma-separated, or press Enter to skip): ").strip()
        extra_peers = [ip.strip() for ip in extra_input.split(',') if ip.strip()]

        print("-" * 60)
        print(f"[+] Connected to {_room_label()} (Zero-config LAN broadcast)")
        print("-" * 60)

        threading.Thread(target=receive_loop_lan, daemon=True).start()
        threading.Thread(target=send_loop_lan, args=(extra_peers,), daemon=True).start()

        input_command_loop(use_cloud=False)
        sys.exit(0)


if __name__ == '__main__':
    main()
