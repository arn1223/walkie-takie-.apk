"""
Shared networking, protocol, and RFC 6455 WebSocket client for Walkie-Talkie.
Zero external dependencies so it runs cleanly on both Android (Kivy/p4a) and Desktop.
"""

import os
import ssl
import json
import time
import math
import array
import socket
import struct
import base64
import random
import string
import threading
import collections
import urllib.parse
import urllib.request

SAMPLE_RATE = 16000
CHUNK_SIZE = 512
DTYPE_BYTES = 2
BUFFER_SIZE = CHUNK_SIZE * DTYPE_BYTES

MAGIC_HEADER = b'WALK'
TEXT_HEADER = b'TEXT'
PRES_HEADER = b'PRES'
BEACON_HEADER = b'BEAC'
BASE_PORT = 50000
LAN_DISCOVERY_PORT = BASE_PORT
LAN_BEACON_INTERVAL = 2.5
LAN_PEER_TTL = 10.0

DEFAULT_RELAY_URL = "wss://walkie-takie-relay.onrender.com/ws"

# Full-duplex voice gain & echo-suppression settings
TX_GAIN = 1.05
RX_GAIN = 1.5
HALF_DUPLEX_TAIL = 0.0   # Full-duplex enabled: keep listening while transmitting
NOISE_GATE_RMS = 180     # Suppresses room echo bleed & idle mic hiss


def scale_pcm_bytes(raw_audio, gain):
    """Scale 16-bit signed PCM bytes cleanly with saturation clamping."""
    usable = len(raw_audio) - (len(raw_audio) % 2)
    if usable <= 0:
        return b""
    samples = array.array('h', raw_audio[:usable])
    if abs(gain - 1.0) < 0.02:
        return samples.tobytes()
    return array.array('h', (min(32767, max(-32768, int(s * gain))) for s in samples)).tobytes()


class NoiseGate:
    """Simple RMS noise gate with hangover tail to suppress room echo & mic hiss."""

    def __init__(self, threshold_rms=NOISE_GATE_RMS, hold_chunks=8):
        self.threshold_rms = threshold_rms
        self.hold_chunks = hold_chunks
        self._hold = 0

    def reset(self):
        self._hold = 0

    def allow_bytes(self, raw_audio, rx_active=False):
        """Return True if PCM bytes contain voice above threshold (or inside hold tail)."""
        usable = len(raw_audio) - (len(raw_audio) % 2)
        if usable <= 0:
            return False
        samples = array.array('h', raw_audio[:usable])[::4]
        if not samples:
            return False
        rms = math.sqrt(sum(s * s for s in samples) / len(samples))
        thresh = self.threshold_rms * 3.0 if rx_active else self.threshold_rms
        if rms >= thresh:
            self._hold = self.hold_chunks
            return True
        if self._hold > 0 and not rx_active:
            self._hold -= 1
            return True
        return False

    def allow_numpy(self, arr, rx_active=False):
        """Return True if int16 numpy array contains voice above threshold."""
        if arr.size == 0:
            return False
        sub = arr.ravel()[::4].astype(float)
        rms = math.sqrt(float((sub * sub).mean()))
        thresh = self.threshold_rms * 3.0 if rx_active else self.threshold_rms
        if rms >= thresh:
            self._hold = self.hold_chunks
            return True
        if self._hold > 0 and not rx_active:
            self._hold -= 1
            return True
        return False


class AudioPlaybackQueue:
    """Bounded playback queue that decouples WS receive from audio hardware and drops stale lag."""

    def __init__(self, max_packets=6, on_packet=None):
        self.max_packets = max_packets
        self.on_packet = on_packet
        self._q = collections.deque()
        self._cond = threading.Condition()
        self._running = False
        self._thread = None

    def start(self):
        with self._cond:
            if self._running:
                return
            self._running = True
            self._q.clear()
            self._thread = threading.Thread(target=self._worker, daemon=True)
            self._thread.start()

    def stop(self):
        with self._cond:
            self._running = False
            self._q.clear()
            self._cond.notify_all()
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)
        self._thread = None

    def clear(self):
        with self._cond:
            self._q.clear()

    def push(self, packet):
        with self._cond:
            if not self._running:
                return
            while len(self._q) >= self.max_packets:
                self._q.popleft()
            self._q.append(packet)
            self._cond.notify()

    def _worker(self):
        while True:
            with self._cond:
                while self._running and not self._q:
                    self._cond.wait(timeout=0.5)
                if not self._running:
                    return
                pkt = self._q.popleft()
            if self.on_packet:
                try:
                    self.on_packet(pkt)
                except Exception as e:
                    print(f"[AudioQueue] Worker error: {e}")


def generate_device_id(prefix=""):
    """Generate a 4-byte ASCII device ID."""
    chars = string.ascii_uppercase + string.digits
    if prefix:
        rem = max(0, 4 - len(prefix))
        raw = (prefix[:4] + ''.join(random.choices(string.digits, k=rem)))[:4]
    else:
        raw = ''.join(random.choices(chars, k=4))
    return raw.encode('ascii')


def normalize_relay_url(url):
    """Normalize user-entered domain/HTTP/WS URL into a valid ws:// or wss:// /ws endpoint."""
    url = (url or "").strip()
    if not url:
        return ""
    if not url.startswith("ws://") and not url.startswith("wss://"):
        if url.startswith("https://"):
            url = "wss://" + url[8:]
        elif url.startswith("http://"):
            url = "ws://" + url[7:]
        else:
            url = "wss://" + url
    if not url.endswith("/ws"):
        if url.endswith("/"):
            url += "ws"
        else:
            url += "/ws"
    return url


def relay_http_base(url):
    """Convert a ws:// or wss:// relay endpoint into its corresponding HTTP(S) base URL."""
    ws_url = normalize_relay_url(url)
    if not ws_url:
        return ""
    if ws_url.startswith("wss://"):
        http_url = "https://" + ws_url[6:]
    elif ws_url.startswith("ws://"):
        http_url = "http://" + ws_url[5:]
    else:
        http_url = ws_url
    if http_url.endswith("/ws"):
        http_url = http_url[:-3]
    return http_url.rstrip("/")


def fetch_cloud_inbox(relay_url, fixed_id, after_seq=0, wait_seconds=0.0, timeout=28.0):
    """Fetch queued offline @tags, DMs, and invites from the relay HTTP /inbox endpoint."""
    base = relay_http_base(relay_url)
    fid = (fixed_id or "").strip().upper()
    if not base or not fid:
        return []
    query = urllib.parse.urlencode({
        "id": fid,
        "after": int(after_seq),
        "wait": round(max(0.0, float(wait_seconds)), 1),
    })
    req = urllib.request.Request(f"{base}/inbox?{query}", method="GET")
    ctx = _create_ssl_context() if base.startswith("https://") else None
    with urllib.request.urlopen(req, timeout=max(2.0, float(timeout)), context=ctx) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
    data = json.loads(raw or "{}")
    events = data.get("events")
    return events if isinstance(events, list) else []


def _local_ipv4_addresses():
    """Collect active local non-loopback IPv4 addresses without requiring internet access."""
    addrs = []
    seen = set()

    def _add(ip):
        if ip and not ip.startswith("127.") and ip not in seen:
            parts = ip.split(".")
            if len(parts) == 4:
                seen.add(ip)
                addrs.append(ip)

    for probe in (('10.255.255.255', 1), ('8.8.8.8', 80)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(0.5)
            s.connect(probe)
            _add(s.getsockname()[0])
        except Exception:
            pass
        finally:
            s.close()

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(info[4][0])
    except Exception:
        pass
    return addrs


def get_broadcast_targets(port):
    """Return LAN UDP broadcast targets for zero-config local discovery."""
    targets = [('255.255.255.255', port)]
    seen = {'255.255.255.255'}
    for ip in _local_ipv4_addresses():
        parts = ip.split('.')
        bcast = f"{parts[0]}.{parts[1]}.{parts[2]}.255"
        if bcast not in seen:
            seen.add(bcast)
            targets.append((bcast, port))
    return targets


def get_my_ip():
    """Return local LAN IP address."""
    addrs = _local_ipv4_addresses()
    return addrs[0] if addrs else '127.0.0.1'


def _create_ssl_context():
    """Create an SSL context that works on Android (via certifi / system certs) and Desktop."""
    ctx = ssl.create_default_context()
    loaded = False
    try:
        import certifi
        cafile = certifi.where()
        if cafile and os.path.isfile(cafile):
            ctx.load_verify_locations(cafile=cafile)
            loaded = True
    except Exception:
        pass

    if not loaded:
        for capath in ("/system/etc/security/cacerts", "/apex/com.android.conscrypt/cacerts"):
            if os.path.isdir(capath):
                try:
                    ctx.load_verify_locations(capath=capath)
                    loaded = True
                    break
                except Exception:
                    pass
    return ctx


class SimpleWebSocket:
    """Thread-safe RFC 6455 WebSocket client using raw sockets with keepalive pings."""

    def __init__(self, url, on_message=None, on_close=None, on_error=None, ping_interval=10.0, rx_timeout=26.0):
        self.url = normalize_relay_url(url)
        self.on_message = on_message
        self.on_close = on_close
        self.on_error = on_error
        self.sock = None
        self.connected = False
        self.last_error = ""
        self._recv_thread = None
        self._ping_thread = None
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._recv_buf = b""
        self._manual_close = False
        self._close_notified = False
        self._ping_interval = float(ping_interval)
        self._rx_timeout = float(rx_timeout)
        self._last_rx_time = 0.0
        self._host = ""
        self._port = 443
        self._path = "/"
        self._use_ssl = False

    def _parse_url(self):
        url = self.url
        if url.startswith("wss://"):
            self._use_ssl = True
            url = url[6:]
        elif url.startswith("ws://"):
            self._use_ssl = False
            url = url[5:]
        else:
            self._use_ssl = url.startswith("https://")
            url = url.split("://", 1)[-1]

        if "/" in url:
            hostport, self._path = url.split("/", 1)
            self._path = "/" + self._path
        else:
            hostport = url
            self._path = "/"

        if ":" in hostport:
            self._host, port_str = hostport.rsplit(":", 1)
            self._port = int(port_str)
        else:
            self._host = hostport
            self._port = 443 if self._use_ssl else 80

    def connect(self, timeout=45):
        """Perform TCP/TLS connect + WebSocket HTTP Upgrade handshake."""
        raw_sock = None
        try:
            self._parse_url()
            self._recv_buf = b""
            self._manual_close = False
            self._close_notified = False
            self.last_error = ""

            raw_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            raw_sock.settimeout(timeout)
            raw_sock.connect((self._host, self._port))

            if self._use_ssl:
                ctx = _create_ssl_context()
                self.sock = ctx.wrap_socket(raw_sock, server_hostname=self._host)
            else:
                self.sock = raw_sock

            ws_key = base64.b64encode(os.urandom(16)).decode('ascii')
            handshake = (
                f"GET {self._path} HTTP/1.1\r\n"
                f"Host: {self._host}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n"
                f"\r\n"
            )
            self.sock.sendall(handshake.encode('ascii'))

            response = b""
            while b"\r\n\r\n" not in response:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise ConnectionError("Server closed during handshake")
                response += chunk
                if len(response) > 32768:
                    raise ConnectionError("Handshake header too large")

            hdr_part, leftover = response.split(b"\r\n\r\n", 1)
            self._recv_buf = leftover

            status_line = hdr_part.split(b"\r\n")[0].decode('ascii', errors='ignore')
            if "101" not in status_line:
                raise ConnectionError(f"HTTP {status_line}")

            # Use TCP keepalive + bounded socket timeout so half-open links time out cleanly
            self.sock.settimeout(min(5.0, max(0.1, self._rx_timeout / 2.0)))
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except Exception:
                pass
            try:
                self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass

            self._stop_event.clear()
            self._last_rx_time = time.monotonic()
            self.connected = True
            self._recv_thread = threading.Thread(target=self._recv_loop, daemon=True)
            self._recv_thread.start()
            self._ping_thread = threading.Thread(target=self._ping_loop, daemon=True)
            self._ping_thread.start()
            return True

        except Exception as e:
            self.last_error = str(e)
            print(f"[WS] Connect error: {e}")
            for s in (self.sock, raw_sock):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
            self.sock = None
            self.connected = False
            if self.on_error:
                try:
                    self.on_error(e)
                except Exception:
                    pass
            return False

    def connect_with_retry(self, max_wait_seconds=65, stop_check=None, on_status=None):
        """
        Retry WebSocket connection cleanly to tolerate Render.com free-tier cold starts (20-55s).
        Returns True if connected, False if stopped or timed out.
        """
        start_time = time.time()
        attempt = 0
        while True:
            if stop_check and stop_check():
                return False
            attempt += 1
            elapsed = time.time() - start_time
            remaining = max_wait_seconds - elapsed
            if remaining <= 0:
                return False

            if on_status:
                if attempt == 1:
                    on_status("Connecting to cloud relay...")
                else:
                    on_status(f"Waking cloud server ({int(elapsed)}s)...")

            per_try_timeout = min(45.0, max(10.0, remaining))
            if self.connect(timeout=per_try_timeout):
                return True

            # Wait briefly before retrying (e.g. if server returned 502/503 while booting)
            if stop_check and stop_check():
                return False
            if time.time() - start_time >= max_wait_seconds:
                return False
            time.sleep(2.0)

    def _send_frame(self, payload, opcode):
        if not self.connected or not self.sock:
            return False
        frame = self._build_frame(payload, opcode=opcode)
        try:
            with self._send_lock:
                if not self.connected or not self.sock:
                    return False
                self.sock.sendall(frame)
            return True
        except Exception as e:
            self.last_error = str(e)
            print(f"[WS] Send error: {e}")
            self._close_internal()
            return False

    def send_binary(self, data):
        """Send a binary WebSocket frame (opcode 0x02, masked)."""
        return self._send_frame(data, opcode=0x02)

    def send_text(self, text):
        """Send a text WebSocket frame (opcode 0x01, masked)."""
        return self._send_frame(text.encode('utf-8'), opcode=0x01)

    def close(self):
        """Close the WebSocket connection cleanly without triggering unexpected disconnect callback."""
        self._manual_close = True
        if self.connected and self.sock:
            try:
                frame = self._build_frame(b'', opcode=0x08)
                with self._send_lock:
                    if self.sock:
                        self.sock.sendall(frame)
            except Exception:
                pass
        self._close_internal()

    def _build_frame(self, payload, opcode=0x02):
        """Build a masked WebSocket frame per RFC 6455."""
        header = bytes([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header += bytes([0x80 | length])
        elif length < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", length)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", length)

        mask = os.urandom(4)
        masked = bytearray(payload)
        mask0, mask1, mask2, mask3 = mask[0], mask[1], mask[2], mask[3]
        masks = (mask0, mask1, mask2, mask3)
        for i in range(len(masked)):
            masked[i] ^= masks[i & 3]
        return header + mask + bytes(masked)

    def _ping_loop(self):
        """Send periodic WebSocket pings so NAT/Cloudflare/mobile carriers don't drop idle links."""
        while self.connected and not self._stop_event.wait(self._ping_interval):
            if self.connected:
                self._send_frame(b'ping', opcode=0x09)

    def _recv_loop(self):
        """Continuously read WebSocket frames from the server."""
        try:
            while self.connected:
                data = self._read_frame()
                if data is None:
                    break
                self._last_rx_time = time.monotonic()
                opcode, payload = data
                if opcode == 0x08:  # Close
                    break
                elif opcode == 0x09:  # Ping -> Pong
                    if not self._send_frame(payload, opcode=0x0A):
                        break
                elif opcode == 0x0A:  # Pong
                    continue
                elif opcode in (0x01, 0x02):  # Text or Binary
                    if self.on_message:
                        self.on_message(payload, opcode)
        except Exception as e:
            if self.connected and not self._manual_close:
                self.last_error = str(e)
                print(f"[WS] Recv error: {e}")
        finally:
            self._close_internal()

    def _read_exact(self, n):
        """Read exactly n bytes, consuming any leftover handshake bytes first."""
        if n == 0:
            return b""
        buf = bytearray()
        if self._recv_buf:
            take = min(n, len(self._recv_buf))
            buf.extend(self._recv_buf[:take])
            self._recv_buf = self._recv_buf[take:]
        while len(buf) < n:
            sock = self.sock
            if not sock or not self.connected:
                return None
            try:
                chunk = sock.recv(n - len(buf))
            except (socket.timeout, TimeoutError):
                if not self.connected or self._manual_close:
                    return None
                if time.monotonic() - self._last_rx_time > self._rx_timeout:
                    raise ConnectionError("WebSocket keepalive timeout")
                continue
            if not chunk:
                return None
            self._last_rx_time = time.monotonic()
            buf.extend(chunk)
        return bytes(buf)

    def _read_frame(self):
        """Read and decode one WebSocket frame from the server."""
        hdr = self._read_exact(2)
        if not hdr:
            return None
        opcode = hdr[0] & 0x0F
        masked = bool(hdr[1] & 0x80)
        length = hdr[1] & 0x7F

        if length == 126:
            ext = self._read_exact(2)
            if not ext:
                return None
            length = struct.unpack("!H", ext)[0]
        elif length == 127:
            ext = self._read_exact(8)
            if not ext:
                return None
            length = struct.unpack("!Q", ext)[0]

        mask_key = None
        if masked:
            mask_key = self._read_exact(4)
            if not mask_key:
                return None

        payload = self._read_exact(length) if length > 0 else b""
        if payload is None:
            return None

        if masked and mask_key:
            arr = bytearray(payload)
            for i in range(len(arr)):
                arr[i] ^= mask_key[i & 3]
            payload = bytes(arr)

        return (opcode, payload)

    def _close_internal(self):
        should_notify = False
        self._stop_event.set()
        with self._state_lock:
            self.connected = False
            if self.sock:
                try:
                    self.sock.close()
                except Exception:
                    pass
                self.sock = None
            if not self._manual_close and not self._close_notified:
                self._close_notified = True
                should_notify = True

        if should_notify and self.on_close:
            try:
                self.on_close()
            except Exception:
                pass
