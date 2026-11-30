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
    BASE_PORT,
    DEFAULT_RELAY_URL,
    TX_GAIN,
    RX_GAIN,
    HALF_DUPLEX_TAIL,
    SimpleWebSocket,
    NoiseGate,
    generate_device_id,
    normalize_relay_url,
    get_broadcast_targets,
    get_my_ip,
)

CHANNELS = 1
DTYPE = 'int16'

MY_DEVICE_ID = generate_device_id("PC")
running = True
is_transmitting = False
mute_rx_until = 0.0
current_channel = 1
active_ws = None


def _rx_is_muted():
    return is_transmitting or time.time() < mute_rx_until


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
                ch = current_channel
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
    """Listens for LAN UDP broadcasts on the active channel."""
    global running, current_channel
    sock = None
    bound_channel = None

    with sd.OutputStream(samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE, blocksize=CHUNK_SIZE) as stream:
        while running:
            ch = current_channel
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
                    sock.settimeout(0.5)
                    sock.bind(('', port))
                    bound_channel = ch
                    print(f"[*] LAN Receiver listening on Channel {ch} (Port {port})...")
                except Exception as e:
                    print(f"[!] Bind error on port {port}: {e}")
                    time.sleep(1.0)
                    continue

            try:
                packet, _ = sock.recvfrom(BUFFER_SIZE + 64)
            except socket.timeout:
                continue
            except Exception:
                sock = None
                continue

            if not packet or len(packet) < 9 or packet[:4] != MAGIC_HEADER:
                continue
            if _rx_is_muted():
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
    global running, is_transmitting, current_channel, active_ws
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
                ch = current_channel
                header = MAGIC_HEADER + MY_DEVICE_ID + bytes([ch])
                boosted = np.clip(audio_chunk.astype(np.float32) * TX_GAIN, -32768, 32767).astype(np.int16)
                ws.send_binary(header + boosted.tobytes())
    except Exception as e:
        print(f"[!] Mic input error: {e}")


def run_cloud_connection(relay_url: str, out_stream):
    """Connect and automatically maintain/reconnect the WebSocket relay connection."""
    global running, current_channel, active_ws
    reconnect_event = threading.Event()

    def on_ws_message(data, opcode):
        if opcode == 0x02:
            if not data or len(data) < 9 or data[:4] != MAGIC_HEADER:
                return
            if _rx_is_muted():
                return
            if data[4:8] == MY_DEVICE_ID or data[8] != current_channel:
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
        elif opcode == 0x01:
            try:
                msg = json.loads(data.decode('utf-8'))
                mtype = msg.get("type")
                if mtype == "joined":
                    print(f"[+] Joined Channel {msg.get('channel')} ({msg.get('peers', 1)} device(s) online)")
                elif mtype == "peers":
                    print(f"[*] Channel {msg.get('channel')} now has {msg.get('count', 1)} device(s) online")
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
                ws.send_text(json.dumps({"type": "join", "channel": current_channel}))
                reconnect_event.wait()
                active_ws = None
                ws.close()
                if running:
                    time.sleep(2.5)
            else:
                print(f"[!] Could not reach relay ({ws.last_error}). Retrying in 5s...")
                time.sleep(5.0)

    threading.Thread(target=manager_loop, daemon=True).start()


def input_command_loop(use_cloud: bool):
    """Handle interactive Enter-to-talk, channel switching (1-6), and quit (q)."""
    global is_transmitting, mute_rx_until, running, current_channel, active_ws
    try:
        while running:
            cmd = input().strip().lower()
            if cmd == 'q':
                break
            if cmd in ['1', '2', '3', '4', '5', '6']:
                current_channel = int(cmd)
                print(f"[+] Switched to Channel {current_channel}")
                if use_cloud and active_ws and active_ws.connected:
                    active_ws.send_text(json.dumps({"type": "join", "channel": current_channel}))
                continue

            if is_transmitting:
                mute_rx_until = time.time() + HALF_DUPLEX_TAIL
                is_transmitting = False
                print(f"-- [MUTED] Listening on Channel {current_channel}... --")
            else:
                is_transmitting = True
                mode_tag = "Cloud Relay" if use_cloud else "LAN Broadcast"
                print(f">> [TALKING on CH {current_channel} via {mode_tag}...] Press [ENTER] to mute <<")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        print("\n[*] Exiting Walkie-Talkie...")
        running = False


def main():
    global current_channel, active_ws
    local_ip = get_my_ip()
    print("=" * 60)
    print("       Multi-User Group Walkie-Talkie (PC Console)")
    print("=" * 60)
    print(f"My PC ID: {MY_DEVICE_ID.decode('ascii')} | My IP: {local_ip}")

    print("\nSelect mode:")
    print("  1. LAN Mode (local Wi-Fi, zero-config)")
    print("  2. Cloud Mode (Render relay, global internet)")
    mode_input = input("Enter mode [1/2] (Default 2 - Cloud): ").strip()
    use_cloud = mode_input != "1"

    print("\nSelect a Channel (1 to 6) to connect with your Android phones:")
    ch_input = input("Enter Channel [1-6] (Default 1): ").strip()
    current_channel = int(ch_input) if ch_input in ['1', '2', '3', '4', '5', '6'] else 1

    if use_cloud:
        relay_input = input(f"Enter relay URL (Press Enter for default: {DEFAULT_RELAY_URL}): ").strip()
        relay_url = normalize_relay_url(relay_input) if relay_input else DEFAULT_RELAY_URL

        print("-" * 60)
        print(f"[+] Relay Target: {relay_url} | Channel {current_channel}")
        print("[+] Render free servers sleep when idle; first wake-up can take ~25-45s.")
        print("[+] Controls: [ENTER] = Talk/Mute | [1-6]+Enter = Switch CH | [q]+Enter = Quit")
        print("-" * 60)

        out_stream = sd.OutputStream(samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE, blocksize=CHUNK_SIZE)
        out_stream.start()

        run_cloud_connection(relay_url, out_stream)
        threading.Thread(target=send_loop_cloud, daemon=True).start()

        try:
            input_command_loop(use_cloud=True)
        finally:
            if active_ws:
                active_ws.close()
            out_stream.stop()
            out_stream.close()
            sys.exit(0)
    else:
        extra_input = input("Optional direct phone IPs (comma-separated, or press Enter to skip): ").strip()
        extra_peers = [ip.strip() for ip in extra_input.split(',') if ip.strip()]

        print("-" * 60)
        print(f"[+] Connected to Channel {current_channel} (Zero-config LAN broadcast)")
        print("[+] Controls: [ENTER] = Talk/Mute | [1-6]+Enter = Switch CH | [q]+Enter = Quit")
        print("-" * 60)

        threading.Thread(target=receive_loop_lan, daemon=True).start()
        threading.Thread(target=send_loop_lan, args=(extra_peers,), daemon=True).start()

        input_command_loop(use_cloud=False)
        sys.exit(0)


if __name__ == '__main__':
    main()
