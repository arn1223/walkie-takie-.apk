import os
import time
import socket
import threading
import json

from walkie_net import (
    SAMPLE_RATE,
    CHUNK_SIZE,
    DTYPE_BYTES,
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
    scale_pcm_bytes,
    normalize_relay_url,
    get_broadcast_targets,
)
from walkie_friends import (
    BgStateStore,
    FriendsStore,
    LanPresenceService,
    normalize_fixed_id,
    normalize_invite_code,
    generate_invite_code,
    invite_code_to_channel,
    compute_wire_channel,
    extract_mentions,
    format_chat_entry,
    send_android_notification,
    send_windows_notification,
)
from walkie_qr import (
    encode_qr_matrix,
    format_friend_qr,
    parse_friend_qr,
    decode_qr_image_file,
)

try:
    from kivy.app import App
    from kivy.uix.boxlayout import BoxLayout
    from kivy.uix.button import Button
    from kivy.uix.label import Label
    from kivy.uix.widget import Widget
    from kivy.uix.textinput import TextInput
    from kivy.uix.popup import Popup
    from kivy.uix.scrollview import ScrollView
    from kivy.graphics import Color, RoundedRectangle, Line, Rectangle
    from kivy.utils import platform
    from kivy.core.window import Window
    from kivy.clock import Clock, mainthread
    try:
        from kivy.core.clipboard import Clipboard
    except Exception:
        Clipboard = None
    try:
        from kivy.metrics import dp
    except Exception:
        dp = lambda v: v
    HAS_KIVY = True
except ImportError:
    HAS_KIVY = False
    platform = 'desktop'


if HAS_KIVY:
    # Android-specific PyJNIus imports for Hardware Key Interception & Telemetry
    if platform == 'android':
        from jnius import autoclass, PythonJavaClass, java_method
        from android.runnable import run_on_ui_thread

        class AndroidVolumeKeyListener(PythonJavaClass):
            """Fallback OnKeyListener when custom WalkieActivity wrapper is unavailable."""
            __javainterfaces__ = ['android/view/View$OnKeyListener']
            __javacontext__ = 'app'

            def __init__(self, app_instance):
                super().__init__()
                self.app = app_instance
                self.is_pressed = False

            @java_method('(Landroid/view/View;ILandroid/view/KeyEvent;)Z')
            def onKey(self, view, keyCode, event):
                try:
                    if keyCode == 24:  # Volume-UP controls transmitter; Volume-DOWN stays Media
                        action = event.getAction()
                        if action == 0:
                            if not self.is_pressed:
                                self.is_pressed = True
                                Clock.schedule_once(lambda dt: self.app.toggle_ptt(), 0)
                        elif action == 1:
                            self.is_pressed = False
                        return True
                except Exception as e:
                    print(f"Volume key event error: {e}")
                return False

        def _configure_media_keys(intercept_vol_up=True):
            """Keep Android Volume-DOWN on STREAM_MUSIC media stream & Vol-UP for PTT."""
            try:
                WalkieActivity = autoclass('org.walkietalkie.pttwalkietalkie.WalkieActivity')
                WalkieActivity.enableVolumeIntercept(bool(intercept_vol_up))
            except Exception:
                pass
            try:
                PythonActivity = autoclass('org.kivy.android.PythonActivity')
                AudioManager = autoclass('android.media.AudioManager')
                act = PythonActivity.mActivity
                if act:
                    act.setVolumeControlStream(AudioManager.STREAM_MUSIC)
            except Exception as e:
                print(f"[Audio] Media volume setup skipped: {e}")

        def _get_android_media_vol_percent():
            """Read current Android Media (STREAM_MUSIC) volume as 0..100%."""
            try:
                PythonActivity = autoclass('org.kivy.android.PythonActivity')
                Context = autoclass('android.content.Context')
                AudioManager = autoclass('android.media.AudioManager')
                act = PythonActivity.mActivity
                if not act:
                    return None
                am = act.getSystemService(Context.AUDIO_SERVICE)
                if not am:
                    return None
                max_v = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC)
                cur_v = am.getStreamVolume(AudioManager.STREAM_MUSIC)
                if max_v <= 0:
                    return 100
                return int(round((cur_v / float(max_v)) * 100.0))
            except Exception:
                return None

        def _set_android_media_vol_percent(percent, show_ui=True):
            """Set Android Media (STREAM_MUSIC) system volume directly."""
            try:
                PythonActivity = autoclass('org.kivy.android.PythonActivity')
                Context = autoclass('android.content.Context')
                AudioManager = autoclass('android.media.AudioManager')
                act = PythonActivity.mActivity
                if not act:
                    return False
                am = act.getSystemService(Context.AUDIO_SERVICE)
                if not am:
                    return False
                max_v = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC)
                target = max(0, min(max_v, int(round((percent / 100.0) * max_v))))
                flags = AudioManager.FLAG_SHOW_UI if show_ui else 0
                am.setStreamVolume(AudioManager.STREAM_MUSIC, target, flags)
                return True
            except Exception:
                return False

        def _send_android_notification(title, body, notif_id=None):
            """Fire an expandable Android notification banner in the Notification Drawer (Android 5-17+)."""
            send_android_notification(title, body, notif_id=notif_id)

    else:
        def _configure_media_keys(intercept_vol_up=True):
            pass

        def _get_android_media_vol_percent():
            return None

        def _set_android_media_vol_percent(percent, show_ui=True):
            return False

        def _send_android_notification(title, body, notif_id=None):
            send_windows_notification(title, body)

    # Color Palette matching the hardware retro walkie-talkie
    COLOR_BG = (0.07, 0.07, 0.09, 1)          # Dark chassis #121317
    COLOR_LCD_GREEN = (0.08, 0.90, 0.28, 1)   # Neon Green display
    COLOR_LCD_ORANGE = (1.00, 0.58, 0.05, 1)  # Warm Amber display
    COLOR_LCD_TEXT = (0.05, 0.12, 0.05, 1)    # Dark LCD pixel text
    COLOR_BTN_DARK = (0.17, 0.18, 0.22, 1)    # Hardware matte button

    def get_actual_battery():
        """Reads battery % safely across Android 5 through Android 17+."""
        if platform == 'android':
            try:
                PythonActivity = autoclass('org.kivy.android.PythonActivity')
                Context = autoclass('android.content.Context')
                BatteryManager = autoclass('android.os.BatteryManager')
                activity = PythonActivity.mActivity
                if activity:
                    bm = activity.getSystemService(Context.BATTERY_SERVICE)
                    if bm:
                        cap = bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY)
                        if 1 <= cap <= 100:
                            return int(cap)
                    Intent = autoclass('android.content.Intent')
                    IntentFilter = autoclass('android.content.IntentFilter')
                    battery_intent = activity.registerReceiver(None, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
                    if battery_intent:
                        level = battery_intent.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
                        scale = battery_intent.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
                        if level >= 0 and scale > 0:
                            return max(1, min(100, int((level / float(scale)) * 100)))
            except Exception as e:
                print(f"Battery telemetry error: {e}")
        return 85

    def get_actual_wifi_bars():
        """Determines network connectivity safely on Android 10 through Android 17+."""
        if platform == 'android':
            try:
                PythonActivity = autoclass('org.kivy.android.PythonActivity')
                Context = autoclass('android.content.Context')
                BuildVersion = autoclass('android.os.Build$VERSION')
                activity = PythonActivity.mActivity
                if activity:
                    cm = activity.getSystemService(Context.CONNECTIVITY_SERVICE)
                    if cm:
                        if BuildVersion.SDK_INT >= 23:
                            NetworkCapabilities = autoclass('android.net.NetworkCapabilities')
                            net = cm.getActiveNetwork()
                            if not net:
                                return "NET: [OFFLINE]"
                            caps = cm.getNetworkCapabilities(net)
                            if not caps:
                                return "NET: [OFFLINE]"
                            if caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI):
                                return "WIFI: [||||]"
                            if caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR):
                                return "MOBILE: [||||]"
                            if caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET):
                                return "ETH: [||||]"
                            return "NET: [||||]"
                        info = cm.getActiveNetworkInfo()
                        if info and info.isConnected():
                            tname = str(info.getTypeName()).upper()
                            return f"{tname}: [||||]"
                        return "NET: [OFFLINE]"
            except Exception as e:
                print(f"Wi-Fi telemetry error: {e}")
        return "NET: [||||]"

    def _get_root_padding():
        """Add safe status/navigation bar padding for Android 15/16/17+ Edge-to-Edge displays."""
        if platform == 'android':
            try:
                PythonActivity = autoclass('org.kivy.android.PythonActivity')
                activity = PythonActivity.mActivity
                if activity:
                    res = activity.getResources()
                    top_pad, bot_pad = 15, 10
                    sid = res.getIdentifier("status_bar_height", "dimen", "android")
                    if sid > 0:
                        top_pad = max(15, min(140, int(res.getDimensionPixelSize(sid)) + 8))
                    nid = res.getIdentifier("navigation_bar_height", "dimen", "android")
                    if nid > 0:
                        bot_pad = max(10, min(140, int(res.getDimensionPixelSize(nid)) + 6))
                    return [20, top_pad, 20, bot_pad]
            except Exception:
                pass
            return [20, 48, 20, 32]
        return [20, 15, 20, 10]

    def _boost_pcm_desktop(raw_audio, gain):
        """Scale 16-bit PCM bytes using numpy for desktop sounddevice."""
        import numpy as np
        usable = len(raw_audio) - (len(raw_audio) % 2)
        if usable <= 0:
            return np.zeros(0, dtype=np.int16)
        audio_data = np.frombuffer(raw_audio[:usable], dtype=np.int16)
        return np.clip(audio_data.astype(np.float32) * gain, -32768, 32767).astype(np.int16)

    def _create_android_recorder():
        """Initialize Android AudioRecord with Voice Communication AEC/NS when supported."""
        AudioRecord = autoclass('android.media.AudioRecord')
        AudioSource = autoclass('android.media.MediaRecorder$AudioSource')
        AudioFormat = autoclass('android.media.AudioFormat')

        min_buf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
        )
        if min_buf <= 0:
            min_buf = BUFFER_SIZE
        buf_size = max(min_buf, BUFFER_SIZE)

        recorder = None
        for source in (AudioSource.VOICE_COMMUNICATION, AudioSource.MIC):
            cand = AudioRecord(
                source, SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT, buf_size
            )
            if cand.getState() == AudioRecord.STATE_INITIALIZED:
                recorder = cand
                break
            try:
                cand.release()
            except Exception:
                pass

        if recorder is None:
            raise RuntimeError("Mic permission needed or audio busy")

        effects = []
        try:
            session_id = recorder.getAudioSessionId()
            AEC = autoclass('android.media.audiofx.AcousticEchoCanceler')
            if AEC.isAvailable():
                aec = AEC.create(session_id)
                if aec:
                    aec.setEnabled(True)
                    effects.append(aec)
            NS = autoclass('android.media.audiofx.NoiseSuppressor')
            if NS.isAvailable():
                ns = NS.create(session_id)
                if ns:
                    ns.setEnabled(True)
                    effects.append(ns)
        except Exception as e:
            print(f"[Audio] FX init skipped: {e}")

        return recorder, min(buf_size, BUFFER_SIZE), effects

    def _create_android_track():
        """Initialize Android AudioTrack on STREAM_MUSIC loudspeaker safely."""
        AudioTrack = autoclass('android.media.AudioTrack')
        AudioManager = autoclass('android.media.AudioManager')
        AudioFormat = autoclass('android.media.AudioFormat')

        min_buf = AudioTrack.getMinBufferSize(
            SAMPLE_RATE, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT
        )
        if min_buf <= 0:
            min_buf = BUFFER_SIZE
        track = AudioTrack(
            AudioManager.STREAM_MUSIC, SAMPLE_RATE, AudioFormat.CHANNEL_OUT_MONO,
            AudioFormat.ENCODING_PCM_16BIT, max(min_buf, BUFFER_SIZE), AudioTrack.MODE_STREAM
        )
        if track.getState() != AudioTrack.STATE_INITIALIZED:
            try:
                track.release()
            except Exception:
                pass
            raise RuntimeError("Audio output unavailable")
        track.play()
        return track

    # ─── Unified Transmitter & Receiver ──────────────────────────────────────

    class BaseTransmitter:
        """Captures microphone audio on Android or Desktop and forwards encoded packets."""
        def __init__(self, device_id, on_error=None):
            self.device_id = device_id
            self.on_error = on_error
            self.is_recording = False
            self.thread = None
            self.channel = 1
            self._lock = threading.Lock()
            self._last_rx_ts_fn = None

        def start(self, channel):
            with self._lock:
                if self.is_recording:
                    return
                self.channel = channel
                self.is_recording = True
                self.thread = threading.Thread(target=self._record_loop, daemon=True)
                self.thread.start()

        def stop(self):
            with self._lock:
                self.is_recording = False

        def _send_packet(self, packet):
            raise NotImplementedError

        def _record_loop(self):
            header = MAGIC_HEADER + self.device_id + bytes([self.channel])
            gate = NoiseGate()
            try:
                if platform == 'android':
                    recorder, chunk_bytes, effects = _create_android_recorder()
                    recorder.startRecording()
                    byte_buf = bytearray(chunk_bytes)
                    try:
                        while self.is_recording:
                            read_bytes = recorder.read(byte_buf, 0, len(byte_buf))
                            if read_bytes > 0:
                                raw = bytes(byte_buf[:read_bytes])
                                rx_active = bool(self._last_rx_ts_fn and (time.monotonic() - self._last_rx_ts_fn()) < 0.25)
                                if not gate.allow_bytes(raw, rx_active=rx_active):
                                    continue
                                boosted = scale_pcm_bytes(raw, TX_GAIN)
                                if boosted:
                                    self._send_packet(header + boosted)
                    finally:
                        try:
                            recorder.stop()
                        except Exception:
                            pass
                        try:
                            recorder.release()
                        except Exception:
                            pass
                        for fx in effects:
                            try:
                                fx.release()
                            except Exception:
                                pass
                else:
                    import sounddevice as sd
                    import numpy as np
                    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype='int16', blocksize=CHUNK_SIZE) as stream:
                        while self.is_recording:
                            data, _ = stream.read(CHUNK_SIZE)
                            rx_active = bool(self._last_rx_ts_fn and (time.monotonic() - self._last_rx_ts_fn()) < 0.25)
                            if not gate.allow_numpy(data, rx_active=rx_active):
                                continue
                            boosted = np.clip(data.astype(np.float32) * TX_GAIN, -32768, 32767).astype(np.int16)
                            self._send_packet(header + boosted.tobytes())
            except Exception as e:
                print(f"[TX] Capture error: {e}")
                self.is_recording = False
                if self.on_error:
                    self.on_error(str(e))

    class CloudTransmitter(BaseTransmitter):
        """Sends captured audio through the active WebSocket client."""
        def __init__(self, device_id, ws_getter, on_error=None):
            super().__init__(device_id, on_error=on_error)
            self.ws_getter = ws_getter

        def _send_packet(self, packet):
            ws = self.ws_getter()
            if ws and ws.connected:
                ws.send_binary(packet)

    class GroupTransmitter(BaseTransmitter):
        """Broadcasts captured audio via LAN UDP."""
        def __init__(self, device_id, on_error=None):
            super().__init__(device_id, on_error=on_error)
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self._targets = []

        def start(self, channel):
            self._targets = get_broadcast_targets(BASE_PORT + channel)
            super().start(channel)

        def _send_packet(self, packet):
            for addr, p in self._targets:
                try:
                    self.sock.sendto(packet, (addr, p))
                except Exception:
                    pass

    class BaseReceiver:
        """Handles audio output track management on Android and Desktop."""
        def __init__(self, device_id, on_speaker_detected, is_rx_muted=None):
            self.device_id = device_id
            self.on_speaker_detected = on_speaker_detected
            self.is_rx_muted = is_rx_muted
            self.running = False
            self.channel = 1
            self.volume_factor = 1.0
            self._player = None
            self._player_lock = threading.Lock()
            self._last_rx_ts = 0.0

        def set_volume(self, percent):
            self.volume_factor = max(0.0, min(1.0, percent / 100.0))

        def _start_player(self):
            with self._player_lock:
                if self._player is not None:
                    return
                try:
                    if platform == 'android':
                        self._player = _create_android_track()
                    else:
                        import sounddevice as sd
                        self._player = sd.OutputStream(
                            samplerate=SAMPLE_RATE, channels=1, dtype='int16', blocksize=0
                        )
                        self._player.start()
                except Exception as e:
                    print(f"[RX] Output init error: {e}")
                    self._player = None

        def _stop_player(self):
            with self._player_lock:
                if self._player is not None:
                    try:
                        if platform == 'android':
                            self._player.stop()
                            self._player.release()
                        else:
                            self._player.stop()
                            self._player.close()
                    except Exception:
                        pass
                    self._player = None

        def flush(self):
            """Discard any queued hardware playback audio immediately."""
            with self._player_lock:
                if self._player is not None and platform == 'android':
                    try:
                        self._player.pause()
                        self._player.flush()
                        self._player.play()
                    except Exception:
                        pass

        def _play_packet(self, packet):
            if not self.running or not packet or len(packet) < 9:
                return
            if self.is_rx_muted and self.is_rx_muted():
                return
            if packet[:4] != MAGIC_HEADER:
                return
            if packet[4:8] == self.device_id or packet[8] != self.channel:
                return
            if self.volume_factor <= 0.01:
                return

            self.on_speaker_detected(packet[4:8].decode('ascii', errors='ignore'))
            self._last_rx_ts = time.monotonic()
            raw_audio = packet[9:]
            current_gain = self.volume_factor * RX_GAIN

            with self._player_lock:
                if not self._player:
                    return
                try:
                    if platform == 'android':
                        boosted = scale_pcm_bytes(raw_audio, current_gain)
                        if boosted:
                            self._player.write(boosted, 0, len(boosted))
                    else:
                        boosted = _boost_pcm_desktop(raw_audio, current_gain)
                        if len(boosted) > 0:
                            self._player.write(boosted)
                except Exception as e:
                    print(f"[RX] Write error: {e}")

    class CloudReceiver(BaseReceiver):
        """Receives audio from the Render WebSocket relay server and plays it."""
        def __init__(self, device_id, on_speaker_detected, is_rx_muted=None):
            super().__init__(device_id, on_speaker_detected, is_rx_muted=is_rx_muted)
            self._rx_queue = AudioPlaybackQueue(max_packets=6, on_packet=self._play_packet)

        def start(self, channel):
            self.channel = channel
            self.running = True
            self._start_player()
            self._rx_queue.start()

        def stop(self):
            self.running = False
            self._rx_queue.stop()
            self._stop_player()

        def flush(self):
            self._rx_queue.clear()
            super().flush()

        def handle_audio_packet(self, packet):
            if not self.running:
                return
            if self.is_rx_muted and self.is_rx_muted():
                return
            self._rx_queue.push(packet)

    class GroupReceiver(BaseReceiver):
        """Listens for LAN UDP broadcast audio and chat packets."""
        def __init__(self, device_id, on_speaker_detected, is_rx_muted=None, on_text_packet=None, packet_observer=None):
            super().__init__(device_id, on_speaker_detected, is_rx_muted=is_rx_muted)
            self.on_text_packet = on_text_packet
            self.packet_observer = packet_observer
            self.thread = None
            self.sock = None

        def start(self, channel):
            self.stop()
            self.channel = channel
            self.running = True
            self.thread = threading.Thread(target=self._receive_loop, daemon=True)
            self.thread.start()

        def stop(self):
            self.running = False
            if self.sock:
                try:
                    self.sock.close()
                except Exception:
                    pass
                self.sock = None
            t = self.thread
            if t and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=1.0)
            self.thread = None

        def _receive_loop(self):
            port = BASE_PORT + self.channel
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                if hasattr(socket, "SIO_UDP_CONNRESET"):
                    try:
                        self.sock.ioctl(socket.SIO_UDP_CONNRESET, False)
                    except Exception:
                        pass
                self.sock.bind(('', port))
            except Exception as e:
                print(f"Bind error on port {port}: {e}")
                return

            self._start_player()
            try:
                while self.running:
                    try:
                        packet, addr = self.sock.recvfrom(max(BUFFER_SIZE + 64, 2048))
                    except ConnectionResetError:
                        continue
                    except Exception:
                        break
                    if self.packet_observer and self.packet_observer(packet, self.channel, addr):
                        continue
                    if packet and len(packet) >= 9 and packet[:4] == TEXT_HEADER:
                        if self.on_text_packet:
                            self.on_text_packet(packet)
                        continue
                    self._play_packet(packet)
            finally:
                self._stop_player()

    class SpeakerGrille(Widget):
        """Draws realistic horizontal speaker vents at the bottom of the radio chassis."""
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.bind(pos=self.redraw, size=self.redraw)

        def redraw(self, *args):
            self.canvas.clear()
            with self.canvas:
                Color(0.04, 0.04, 0.05, 1)
                rows = 5
                slot_h = 3
                spacing = 7
                start_y = self.y + 10
                for i in range(rows):
                    y = start_y + (i * spacing)
                    w_offset = (i % 2) * 15
                    RoundedRectangle(
                        pos=(self.x + 30 + w_offset, y),
                        size=(self.width - 60 - (w_offset * 2), slot_h),
                        radius=[2]
                    )

    class QrCodeWidget(Widget):
        """Renders a crisp white-bordered QR code matrix on a Kivy canvas."""
        def __init__(self, qr_text, **kwargs):
            super().__init__(**kwargs)
            self.matrix = encode_qr_matrix(qr_text)
            self.bind(pos=self.redraw, size=self.redraw)

        def redraw(self, *args):
            self.canvas.clear()
            n = len(self.matrix)
            quiet = 4
            total = n + quiet * 2
            side = min(self.width, self.height)
            if side <= 0 or total <= 0:
                return
            cell = side / float(total)
            x0 = self.x + (self.width - side) / 2.0
            y0 = self.y + (self.height - side) / 2.0
            with self.canvas:
                Color(1, 1, 1, 1)
                Rectangle(pos=(x0, y0), size=(side, side))
                Color(0.04, 0.04, 0.06, 1)
                for r in range(n):
                    for c in range(n):
                        if self.matrix[r][c]:
                            ry = (n - 1 - r) + quiet
                            cx = c + quiet
                            Rectangle(
                                pos=(x0 + cx * cell, y0 + ry * cell),
                                size=(cell + 0.5, cell + 0.5),
                            )

    class WalkieTalkieApp(App):
        def build(self):
            self.title = "Retro Walkie-Talkie"
            self.friends_store = FriendsStore(app_data_dir=self.user_data_dir)
            self.bg_state = BgStateStore(app_data_dir=self.user_data_dir)
            self._app_in_foreground = True
            self.fixed_id = self.friends_store.fixed_id
            self.device_id = self.friends_store.device_id_bytes
            self.current_channel = 1
            self.total_channels = 6
            self.active_invite_code = ""
            self.online_friends = set()
            self.is_private_mode = False
            self.is_powered_on = True
            self.volume_steps = [25, 50, 75, 100, 0]
            self.vol_index = 3  # Default 100%
            self.speaker_reset_event = None
            self.is_transmitting = False
            self._space_held = False
            self._friends_popup = None
            self._friends_list_box = None
            self._friends_popup_status = None
            self._pending_friend_names = {}
            self._invite_code_input = None
            self._invite_popup = None
            self.chat_history = []
            self.chat_unread = 0
            self.chat_target_id = ""
            self._chat_popup = None
            self._chat_box = None
            self._chat_scroll = None
            self._chat_input = None
            self._chat_target_btn = None
            self._tag_cycle_idx = 0
            self._qr_popup = None
            self._qr_poll_event = None

            # Network state
            self.net_mode = "lan"
            self.relay_url = DEFAULT_RELAY_URL
            self.want_cloud = bool(self.relay_url)
            self.is_connecting = False
            self._connect_gen = 0
            self._stopping = False
            self.session_id = os.urandom(6).hex()
            self.peer_count = 0
            self._room_count_synced = False
            self.ws_client = None

            self.lan_presence = LanPresenceService(
                self.device_id,
                self.fixed_id,
                on_change=lambda: Clock.schedule_once(lambda dt: self._on_lan_presence_changed(), 0),
            )

            # Full-duplex Transmitters / Receivers (always listens even while transmitting)
            self.lan_transmitter = GroupTransmitter(self.device_id, on_error=self._handle_tx_error)
            self.lan_receiver = GroupReceiver(
                self.device_id,
                self.handle_speaker_detected,
                on_text_packet=lambda pkt: Clock.schedule_once(lambda dt, p=pkt: self._on_lan_text_packet(p), 0),
                packet_observer=self.lan_presence.observe_packet,
            )
            self.lan_receiver.set_volume(self.volume_steps[self.vol_index])

            self.cloud_transmitter = CloudTransmitter(
                self.device_id, lambda: self.ws_client, on_error=self._handle_tx_error
            )
            self.cloud_receiver = CloudReceiver(self.device_id, self.handle_speaker_detected)
            self.cloud_receiver.set_volume(self.volume_steps[self.vol_index])
            self.lan_transmitter._last_rx_ts_fn = lambda: self.lan_receiver._last_rx_ts
            self.cloud_transmitter._last_rx_ts_fn = lambda: self.cloud_receiver._last_rx_ts

            # Android Runtime Permissions & Media Volume Routing (leave Vol Up/Down for Media)
            self._walkie_activity_cls = None
            self._vol_pressed_keys = set()
            if platform == 'android':
                try:
                    from android.permissions import request_permissions, Permission
                    perms = [
                        Permission.RECORD_AUDIO,
                        Permission.INTERNET,
                        Permission.ACCESS_NETWORK_STATE,
                        'android.permission.CHANGE_WIFI_MULTICAST_STATE',
                        'android.permission.ACCESS_WIFI_STATE',
                    ]
                    try:
                        BuildVersion = autoclass('android.os.Build$VERSION')
                        if BuildVersion.SDK_INT >= 33:
                            perms.append('android.permission.POST_NOTIFICATIONS')
                    except Exception:
                        pass
                    request_permissions(perms)
                except Exception as e:
                    print(f"Permissions request error: {e}")
                try:
                    BuildVersion = autoclass('android.os.Build$VERSION')
                    if BuildVersion.SDK_INT >= 23:
                        PythonActivity = autoclass('org.kivy.android.PythonActivity')
                        Context = autoclass('android.content.Context')
                        Intent = autoclass('android.content.Intent')
                        Settings = autoclass('android.provider.Settings')
                        Uri = autoclass('android.net.Uri')
                        act = PythonActivity.mActivity
                        pkg = act.getPackageName()
                        pm = act.getSystemService(Context.POWER_SERVICE)
                        if pm and not pm.isIgnoringBatteryOptimizations(pkg):
                            intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS)
                            intent.setData(Uri.parse(f"package:{pkg}"))
                            act.startActivity(intent)
                except Exception as e:
                    print(f"Battery optimization request error: {e}")
                try:
                    PythonActivity = autoclass('org.kivy.android.PythonActivity')
                    Context = autoclass('android.content.Context')
                    wifi = PythonActivity.mActivity.getSystemService(Context.WIFI_SERVICE)
                    self.multicast_lock = wifi.createMulticastLock("walkie_lock")
                    self.multicast_lock.setReferenceCounted(True)
                    self.multicast_lock.acquire()
                except Exception as e:
                    print(f"MulticastLock error: {e}")

                Clock.schedule_once(lambda dt: self.attach_android_volume_listener(), 0.3)
                Clock.schedule_once(lambda dt: self._sync_android_media_vol_ui(), 0.5)

            Window.bind(on_key_down=self.on_desktop_key_down, on_key_up=self.on_desktop_key_up)

            # Root Chassis Layout (respects Android 15/16/17+ edge-to-edge bars)
            root = BoxLayout(orientation='vertical', padding=_get_root_padding(), spacing=8)

            with root.canvas.before:
                Color(*COLOR_BG)
                self.bg_rect = Rectangle(pos=root.pos, size=root.size)
            root.bind(pos=lambda obj, val: setattr(self.bg_rect, 'pos', val),
                      size=lambda obj, val: setattr(self.bg_rect, 'size', val))

            # 1. Top Status Header
            top_bar = BoxLayout(orientation='horizontal', size_hint_y=0.05)
            self.led_label = Label(
                text="* ON AIR", font_size='12sp', bold=True,
                color=COLOR_LCD_GREEN, halign='left', size_hint_x=0.5
            )
            self.led_label.bind(size=self.led_label.setter('text_size'))
            top_bar.add_widget(self.led_label)

            id_btn = Button(
                text=f"ID: {self.fixed_id} [COPY]", font_size='12sp', bold=True,
                color=(0.75, 0.95, 0.78, 1), background_color=(0.14, 0.16, 0.2, 1),
                halign='center', size_hint_x=0.52
            )
            id_btn.bind(on_release=lambda *a: self.copy_fixed_id())
            top_bar.add_widget(id_btn)
            root.add_widget(top_bar)

            # 2. Backlit LCD Display Screen
            self.lcd_box = BoxLayout(orientation='vertical', padding=12, spacing=4, size_hint_y=0.33)
            with self.lcd_box.canvas.before:
                self.lcd_color = Color(*COLOR_LCD_GREEN)
                self.lcd_rect = RoundedRectangle(pos=self.lcd_box.pos, size=self.lcd_box.size, radius=[14])
            self.lcd_box.bind(pos=lambda obj, val: setattr(self.lcd_rect, 'pos', val),
                              size=lambda obj, val: setattr(self.lcd_rect, 'size', val))

            # LCD Top: Mode, Online Count & REAL Battery Level
            lcd_top = BoxLayout(orientation='horizontal', size_hint_y=0.2)
            self.mode_btn = Button(
                text="[b]PUBLIC[/b]  Private", markup=True,
                font_size='12sp', color=COLOR_LCD_TEXT,
                background_color=(0, 0, 0, 0), halign='left', size_hint_x=0.47
            )
            self.mode_btn.bind(size=self.mode_btn.setter('text_size'))
            self.mode_btn.bind(on_release=self.toggle_mode)
            lcd_top.add_widget(self.mode_btn)

            self.online_label = Label(
                text="ONLINE: --", font_size='11sp', bold=True,
                color=COLOR_LCD_TEXT, halign='center', size_hint_x=0.29
            )
            self.online_label.bind(size=self.online_label.setter('text_size'))
            lcd_top.add_widget(self.online_label)

            self.battery_label = Label(
                text=f"BAT {get_actual_battery()}%", font_size='11sp', bold=True,
                color=COLOR_LCD_TEXT, halign='right', size_hint_x=0.24
            )
            self.battery_label.bind(size=self.battery_label.setter('text_size'))
            lcd_top.add_widget(self.battery_label)
            self.lcd_box.add_widget(lcd_top)

            # LCD Middle: Channel Number & Hashtag Name
            self.channel_title = Label(
                text=f"CH {self.current_channel} / {self.total_channels}",
                font_size='15sp', bold=True, color=COLOR_LCD_TEXT,
                halign='left', size_hint_y=0.22
            )
            self.channel_title.bind(size=self.channel_title.setter('text_size'))
            self.lcd_box.add_widget(self.channel_title)

            self.hashtag_label = Label(
                text="#MainSquad", font_size='26sp', bold=True,
                color=COLOR_LCD_TEXT, halign='left', size_hint_y=0.28
            )
            self.hashtag_label.bind(size=self.hashtag_label.setter('text_size'))
            self.lcd_box.add_widget(self.hashtag_label)

            # LCD Status Message
            self.lcd_status = Label(
                text="Starting up...", font_size='13sp',
                color=COLOR_LCD_TEXT, halign='left', size_hint_y=0.15
            )
            self.lcd_status.bind(size=self.lcd_status.setter('text_size'))
            self.lcd_box.add_widget(self.lcd_status)

            # LCD Bottom: CONTROLLABLE Volume Button & Network Signal Bars
            lcd_bottom = BoxLayout(orientation='horizontal', size_hint_y=0.18)

            current_vol = self.volume_steps[self.vol_index]
            vol_str = f"VOL {current_vol}%" if current_vol > 0 else "MUTE"
            self.vol_btn = Button(
                text=f"[b]{vol_str}[/b] (tap)", markup=True,
                font_size='13sp', color=COLOR_LCD_TEXT,
                background_color=(0, 0, 0, 0.08), halign='left', size_hint_x=0.48
            )
            self.vol_btn.bind(size=self.vol_btn.setter('text_size'))
            self.vol_btn.bind(on_release=self.cycle_volume)
            lcd_bottom.add_widget(self.vol_btn)

            self.wifi_label = Label(
                text=get_actual_wifi_bars(), font_size='13sp', bold=True,
                color=COLOR_LCD_TEXT, halign='right', size_hint_x=0.52
            )
            self.wifi_label.bind(size=self.wifi_label.setter('text_size'))
            lcd_bottom.add_widget(self.wifi_label)

            self.lcd_box.add_widget(lcd_bottom)
            root.add_widget(self.lcd_box)

            # 3. Network Mode Toggle Bar (LAN <-> CLOUD)
            net_bar = BoxLayout(orientation='horizontal', spacing=8, size_hint_y=0.06)
            self.net_mode_btn = Button(
                text="LAN Mode", font_size='12sp', bold=True,
                background_color=(0.1, 0.4, 0.15, 1), color=(1, 1, 1, 1),
                size_hint_x=0.35
            )
            self.net_mode_btn.bind(on_release=self.toggle_net_mode)
            net_bar.add_widget(self.net_mode_btn)

            self.relay_input = TextInput(
                text=self.relay_url,
                hint_text="wss://walkie-takie-relay.onrender.com/ws",
                font_size='11sp', multiline=False,
                size_hint_x=0.65,
                background_color=(0.12, 0.12, 0.15, 1),
                foreground_color=(0.8, 1.0, 0.8, 1),
                cursor_color=(0, 1, 0, 1)
            )
            net_bar.add_widget(self.relay_input)
            root.add_widget(net_bar)

            # 3b. Friends, Chat & Private Invite Room Bar
            social_bar = BoxLayout(orientation='horizontal', spacing=8, size_hint_y=0.07)
            self.friends_btn = Button(
                text="FRIENDS (0)", font_size='12sp', bold=True,
                background_color=(0.16, 0.24, 0.36, 1), color=(1, 1, 1, 1),
                size_hint_x=0.36
            )
            self.friends_btn.bind(on_release=lambda *a: self.open_friends_popup())
            social_bar.add_widget(self.friends_btn)

            self.chat_btn = Button(
                text="CHAT (0)", font_size='12sp', bold=True,
                background_color=(0.14, 0.32, 0.30, 1), color=(1, 1, 1, 1),
                size_hint_x=0.34
            )
            self.chat_btn.bind(on_release=lambda *a: self.open_chat_popup())
            social_bar.add_widget(self.chat_btn)

            self.room_btn = Button(
                text="ROOM: PUB", font_size='12sp', bold=True,
                background_color=(0.18, 0.20, 0.25, 1), color=(0.85, 0.95, 0.85, 1),
                size_hint_x=0.30
            )
            self.room_btn.bind(on_release=lambda *a: self._on_room_btn())
            social_bar.add_widget(self.room_btn)
            root.add_widget(social_bar)
            self._update_friends_btn_label()
            self._update_chat_btn_label()

            # 4. Four Round Hardware Controls (+, ▲, ▼, PWR)
            btn_row = BoxLayout(orientation='horizontal', spacing=15, size_hint_y=0.09)
            btn_row.add_widget(Widget(size_hint_x=0.05))

            btn_plus = Button(text="+", font_size='22sp', bold=True,
                              background_color=COLOR_BTN_DARK, size_hint=(0.22, 1))
            btn_plus.bind(on_release=self.toggle_mode)
            btn_row.add_widget(btn_plus)

            btn_up = Button(text="CH+", font_size='16sp', bold=True,
                            background_color=COLOR_BTN_DARK, size_hint=(0.22, 1))
            btn_up.bind(on_release=self.channel_up)
            btn_row.add_widget(btn_up)

            btn_down = Button(text="CH-", font_size='16sp', bold=True,
                              background_color=COLOR_BTN_DARK, size_hint=(0.22, 1))
            btn_down.bind(on_release=self.channel_down)
            btn_row.add_widget(btn_down)

            btn_power = Button(text="PWR", font_size='15sp', bold=True,
                               background_color=COLOR_BTN_DARK, size_hint=(0.22, 1))
            btn_power.bind(on_release=self.toggle_power)
            btn_row.add_widget(btn_power)

            btn_row.add_widget(Widget(size_hint_x=0.05))
            root.add_widget(btn_row)

            # 5. Large Capsule PTT Button (Tap-to-Toggle Full-Duplex)
            ptt_container = BoxLayout(size_hint_y=0.195, padding=[10, 5, 10, 5])
            self.ptt_btn = Button(
                text="( )  TAP TO TALK & LISTEN  ( )\n[size=12sp](Tap Button or Vol-UP — Vol-DOWN controls Media)[/size]",
                markup=True,
                bold=True,
                font_size='15sp',
                background_color=(0.14, 0.15, 0.18, 1),
                color=(0.9, 0.9, 0.9, 1)
            )
            self.ptt_btn.bind(on_press=lambda *a: self.toggle_ptt())

            with self.ptt_btn.canvas.before:
                self.ptt_border_color = Color(*COLOR_LCD_GREEN)
                self.ptt_border = Line(
                    rounded_rectangle=[self.ptt_btn.x, self.ptt_btn.y, self.ptt_btn.width, self.ptt_btn.height, 22],
                    width=2.5
                )
            self.ptt_btn.bind(pos=self._update_ptt_border, size=self._update_ptt_border)

            ptt_container.add_widget(self.ptt_btn)
            root.add_widget(ptt_container)

            # 6. Realistic Speaker Vents
            self.grille = SpeakerGrille(size_hint_y=0.075)
            root.add_widget(self.grille)

            self._presence_tick = 0
            self._bg_service_started = False
            self.bg_state.mark_main_active(relay_url=self.relay_url, active=False)
            Clock.schedule_interval(self.refresh_telemetry, 4.0)
            if platform == 'android':
                Clock.schedule_once(lambda dt: self._start_bg_service(), 1.2)

            # Auto-connect to Cloud relay if configured, otherwise start LAN
            if self.want_cloud and self.relay_url:
                Clock.schedule_once(lambda dt: self._connect_cloud(self.relay_url), 0.5)
            else:
                self._start_lan_services(self._wire_channel())
                self.peer_count = self.lan_presence.room_peer_count(self._wire_channel(), include_self=True)
                self._update_peer_ui()

            return root

        def attach_android_volume_listener(self):
            """Enable WalkieActivity Volume-UP interception (Volume-DOWN stays on Media Volume)."""
            if platform != 'android':
                return
            _configure_media_keys(intercept_vol_up=True)
            try:
                WalkieActivity = autoclass('org.walkietalkie.pttwalkietalkie.WalkieActivity')
                self._walkie_activity_cls = WalkieActivity
                Clock.schedule_interval(self._poll_walkie_volume_keys, 0.04)
                print("[+] WalkieActivity Volume-UP PTT polling enabled!")
                return
            except Exception as inner_e:
                print(f"[!] WalkieActivity hook fallback: {inner_e}")

            try:
                @run_on_ui_thread
                def _do_attach():
                    self.vol_key_listener = AndroidVolumeKeyListener(self)
                    PythonActivity = autoclass('org.kivy.android.PythonActivity')
                    activity = PythonActivity.mActivity
                    if activity:
                        try:
                            layout = activity.getLayout()
                            if layout:
                                for i in range(layout.getChildCount()):
                                    child = layout.getChildAt(i)
                                    child.setFocusableInTouchMode(True)
                                    child.requestFocus()
                                    child.setOnKeyListener(self.vol_key_listener)
                        except Exception:
                            pass
                        decor_view = activity.getWindow().getDecorView()
                        decor_view.setOnKeyListener(self.vol_key_listener)
                _do_attach()
            except Exception as e:
                print(f"[!] Failed to attach Android volume key listener: {e}")

        def _poll_walkie_volume_keys(self, dt):
            """Drain volume button events queued by WalkieActivity.dispatchKeyEvent."""
            cls = self._walkie_activity_cls
            if not cls:
                return
            try:
                while True:
                    ev = cls.pollVolumeEvent()
                    if ev < 0:
                        break
                    action = (ev >> 8) & 0xFF
                    key_code = ev & 0xFF
                    if action == 0 and key_code == 24:
                        was_empty = len(self._vol_pressed_keys) == 0
                        self._vol_pressed_keys.add(key_code)
                        if was_empty:
                            self.toggle_ptt()
                    elif action == 1:
                        self._vol_pressed_keys.discard(key_code)
            except Exception as e:
                print(f"[!] Volume key poll error: {e}")

        def _update_ptt_border(self, instance, *args):
            self.ptt_border.rounded_rectangle = [
                instance.x + 2, instance.y + 2, instance.width - 4, instance.height - 4, 22
            ]

        def _sync_android_media_vol_ui(self):
            """Keep software VOL button synced with Android STREAM_MUSIC Media Volume."""
            pct = _get_android_media_vol_percent()
            if pct is None:
                return
            self.lan_receiver.set_volume(100 if pct > 0 else 0)
            self.cloud_receiver.set_volume(100 if pct > 0 else 0)
            self.vol_btn.text = f"[b]VOL {pct}%[/b] (tap)" if pct > 0 else "[b]MUTE[/b] (tap)"
            self.vol_index = min(
                range(len(self.volume_steps)),
                key=lambda i: abs(self.volume_steps[i] - pct),
            )

        def _start_bg_service(self):
            """Start the persistent foreground service that notifies about messages when closed."""
            if platform != 'android' or self._bg_service_started:
                return
            try:
                PythonActivity = autoclass('org.kivy.android.PythonActivity')
                act = PythonActivity.mActivity
                if not act:
                    return
                pkg = str(act.getPackageName())
                svc_cls = autoclass(f"{pkg}.ServiceWalkiebg")
                svc_cls.start(act, str(self.user_data_dir or ""))
                self._bg_service_started = True
            except Exception as e:
                print(f"[WalkieBG] Service start skipped: {e}")

        def _sync_bg_heartbeat(self, active=None, last_seq=None):
            if active is None:
                active = (
                    self._app_in_foreground
                    and self.net_mode == "cloud"
                    and bool(self.ws_client and self.ws_client.connected)
                )
            else:
                active = bool(active and self._app_in_foreground)
            self.bg_state.mark_main_active(
                relay_url=self.relay_url or DEFAULT_RELAY_URL,
                active=active,
                last_seq=last_seq,
            )

        def _should_notify_seq(self, seq):
            if not seq:
                return True
            state = self.bg_state.read()
            already_bg = int(state.get("last_bg_notified_seq", 0) or 0)
            self._sync_bg_heartbeat(last_seq=seq)
            return int(seq) > already_bg

        def refresh_telemetry(self, dt):
            self.battery_label.text = f"BAT {get_actual_battery()}%"
            self.wifi_label.text = get_actual_wifi_bars()
            self._sync_android_media_vol_ui()
            if self.net_mode == "cloud":
                self._sync_bg_heartbeat()
            self._presence_tick = (self._presence_tick + 1) % 2
            if self._presence_tick == 0:
                self._request_presence()

        def cycle_volume(self, *args):
            self.vol_index = (self.vol_index + 1) % len(self.volume_steps)
            vol = self.volume_steps[self.vol_index]
            if _set_android_media_vol_percent(vol, show_ui=True):
                actual = _get_android_media_vol_percent()
                shown = vol if actual is None else actual
                self.lan_receiver.set_volume(100 if shown > 0 else 0)
                self.cloud_receiver.set_volume(100 if shown > 0 else 0)
                if shown > 0:
                    self.vol_btn.text = f"[b]VOL {shown}%[/b] (tap)"
                    self.lcd_status.text = f"Media Volume: {shown}%"
                else:
                    self.vol_btn.text = "[b]MUTE[/b] (tap)"
                    self.lcd_status.text = "Media Audio Muted"
                return
            self.lan_receiver.set_volume(vol)
            self.cloud_receiver.set_volume(vol)
            if vol > 0:
                self.vol_btn.text = f"[b]VOL {vol}%[/b] (tap)"
                self.lcd_status.text = f"Volume set to {vol}%"
            else:
                self.vol_btn.text = "[b]MUTE[/b] (tap)"
                self.lcd_status.text = "Audio Muted"

        def _start_lan_services(self, wire_ch):
            self.lan_receiver.start(wire_ch)
            self.lan_presence.start(wire_ch)

        def _stop_lan_services(self):
            self.lan_receiver.stop()
            self.lan_presence.stop()

        def _on_lan_presence_changed(self):
            if self.net_mode != "lan" or not self.is_powered_on or not self.lan_presence.is_running:
                return
            self.peer_count = self.lan_presence.room_peer_count(self._wire_channel(), include_self=True)
            self.online_friends = self.lan_presence.online_friend_ids(self.friends_store.friend_ids())
            self._update_friends_btn_label()
            if self._friends_popup:
                self._refresh_friends_rows()
            self._update_peer_ui()

        def _update_peer_ui(self):
            if hasattr(self, "online_label"):
                if self.net_mode == "cloud":
                    cnt = str(self.peer_count) if self._room_count_synced else "..."
                    self.online_label.text = f"ONLINE: {cnt}"
                elif self.is_connecting or (self.want_cloud and not self.lan_presence.is_running):
                    self.online_label.text = "ONLINE: --"
                elif self.is_powered_on:
                    self.online_label.text = f"ONLINE: {self.peer_count}"
                else:
                    self.online_label.text = "OFFLINE"
            if not self.is_transmitting and self.speaker_reset_event is None:
                self.reset_lcd_status(0)

        # ─── Network Mode Switching & Cloud Auto-Reconnect ───────────────────
        def toggle_net_mode(self, *args):
            if self.is_connecting:
                self.want_cloud = False
                self._connect_gen += 1
                self.is_connecting = False
                self._disconnect_cloud(to_lan=True, status_msg="Cancelled -> LAN Mode")
                return

            if self.net_mode == "lan":
                url = normalize_relay_url(self.relay_input.text)
                if not url:
                    self.lcd_status.text = "Enter relay URL first!"
                    return
                self.want_cloud = True
                self._connect_cloud(url)
            else:
                self.want_cloud = False
                self._connect_gen += 1
                self._disconnect_cloud(to_lan=True, status_msg=f"LAN CH {self.current_channel}")

        def _connect_cloud(self, url):
            """Connect to the WebSocket relay server with cold-start tolerance (up to 65s)."""
            if self.is_connecting:
                return
            url = normalize_relay_url(url)
            self.relay_url = url
            self.relay_input.text = url
            self.is_connecting = True
            self._connect_gen += 1
            gen = self._connect_gen
            self.peer_count = 0
            self._room_count_synced = False
            self._update_peer_ui()

            self.lcd_status.text = "Connecting to cloud relay..."
            self.net_mode_btn.text = "Connecting..."
            self.net_mode_btn.background_color = (0.55, 0.42, 0.0, 1)

            def _do_connect():
                ws = SimpleWebSocket(
                    url,
                    on_message=lambda data, op: self._on_ws_message(data, op, gen),
                    on_close=lambda: Clock.schedule_once(lambda dt: self._on_ws_close(gen), 0),
                    on_error=self._on_ws_error,
                )
                ok = ws.connect_with_retry(
                    max_wait_seconds=65,
                    stop_check=lambda: self._stopping or gen != self._connect_gen or not self.want_cloud,
                    on_status=lambda msg: Clock.schedule_once(lambda dt, m=msg: setattr(self.lcd_status, 'text', m), 0),
                )
                if self._stopping or gen != self._connect_gen or not self.want_cloud:
                    ws.close()
                    return
                if ok:
                    self.ws_client = ws
                    self.net_mode = "cloud"
                    self._stop_lan_services()
                    wire_ch = self._wire_channel()
                    if self.is_powered_on:
                        self.cloud_receiver.start(wire_ch)
                    self._send_cloud_join()
                    Clock.schedule_once(lambda dt: self._update_cloud_ui(True, "", gen), 0)
                else:
                    err = ws.last_error or "Timed out"
                    Clock.schedule_once(lambda dt, e=err: self._update_cloud_ui(False, e, gen), 0)

            threading.Thread(target=_do_connect, daemon=True).start()

        @mainthread
        def _update_cloud_ui(self, success, err="", gen=None):
            if gen is not None and gen != self._connect_gen:
                return
            self.is_connecting = False
            if success:
                self.net_mode = "cloud"
                self.net_mode_btn.text = "CLOUD ON"
                self.net_mode_btn.background_color = (0.1, 0.28, 0.65, 1)
                self._sync_bg_heartbeat(active=True)
                self._request_presence()
                self._update_friends_btn_label()
                self._update_peer_ui()
            else:
                self.net_mode = "lan"
                self._room_count_synced = False
                self._sync_bg_heartbeat(active=False)
                self.online_friends.clear()
                self.net_mode_btn.text = "LAN Mode"
                self.net_mode_btn.background_color = (0.1, 0.4, 0.15, 1)
                if self.is_powered_on:
                    wire_ch = self._wire_channel()
                    self._start_lan_services(wire_ch)
                    self.peer_count = self.lan_presence.room_peer_count(wire_ch, include_self=True)
                else:
                    self.peer_count = 0
                self._update_friends_btn_label()
                if self._friends_popup:
                    self._refresh_friends_rows()
                self._update_peer_ui()
                short_err = err[:26] if err else "No internet"
                self.lcd_status.text = f"Cloud err: {short_err}"
                # Keep retrying silently every 10s if cloud mode was desired (e.g. phone just got signal)
                if self.want_cloud and not self._stopping:
                    retry_gen = self._connect_gen
                    Clock.schedule_once(lambda dt: self._retry_cloud_if_wanted(retry_gen), 10.0)

        def _retry_cloud_if_wanted(self, gen):
            if not self._stopping and self.want_cloud and gen == self._connect_gen and self.net_mode != "cloud":
                self._connect_cloud(self.relay_url)

        def _disconnect_cloud(self, to_lan=True, status_msg=None):
            """Disconnect from cloud relay cleanly."""
            self.cloud_receiver.stop()
            if self.ws_client:
                self.ws_client.close()
                self.ws_client = None
            self._sync_bg_heartbeat(active=False)
            if to_lan:
                self.net_mode = "lan"
                self._room_count_synced = False
                self.online_friends.clear()
                self.net_mode_btn.text = "LAN Mode"
                self.net_mode_btn.background_color = (0.1, 0.4, 0.15, 1)
                if self.is_powered_on:
                    wire_ch = self._wire_channel()
                    self._start_lan_services(wire_ch)
                    self.peer_count = self.lan_presence.room_peer_count(wire_ch, include_self=True)
                else:
                    self.peer_count = 0
                Clock.schedule_once(lambda dt: self._update_friends_btn_label(), 0)
                if self._friends_popup:
                    Clock.schedule_once(lambda dt: self._refresh_friends_rows(), 0)
                Clock.schedule_once(lambda dt: self._update_peer_ui(), 0)
                if status_msg:
                    self.lcd_status.text = status_msg

        def _on_ws_message(self, data, opcode, gen=None):
            """Handle incoming WebSocket messages from the relay."""
            if opcode == 0x02:
                self.cloud_receiver.handle_audio_packet(data)
            elif opcode == 0x01:
                try:
                    msg = json.loads(data.decode('utf-8'))
                    mtype = msg.get("type")
                    if mtype in ("joined", "peers"):
                        msg_ch = msg.get("channel")
                        msg_code = msg.get("invite_code", "")
                        count = msg.get("peers", msg.get("count", 1))
                        Clock.schedule_once(
                            lambda dt, c=msg_ch, ic=msg_code, n=count, g=gen: self._set_peer_count(c, ic, n, g),
                            0,
                        )
                    elif mtype == "presence":
                        online = set(msg.get("online") or [])
                        Clock.schedule_once(lambda dt, o=online: self._on_presence_update(o), 0)
                    elif mtype == "invite_incoming":
                        fid = msg.get("from", "")
                        code = msg.get("invite_code", "")
                        ch = msg.get("channel", 0)
                        seq = msg.get("seq")
                        Clock.schedule_once(
                            lambda dt, f=fid, c=code, w=ch, s=seq: self._show_incoming_invite_popup(f, c, w, seq=s), 0
                        )
                    elif mtype in ("invite_status", "invite_reply"):
                        Clock.schedule_once(lambda dt, m=msg: self._on_invite_feedback(m), 0)
                    elif mtype == "friend_request":
                        fid = msg.get("from", "")
                        seq = msg.get("seq")
                        Clock.schedule_once(lambda dt, f=fid, s=seq: self._show_friend_request_popup(f, seq=s), 0)
                    elif mtype in ("friend_status", "friend_reply"):
                        Clock.schedule_once(lambda dt, m=msg: self._on_friend_feedback(m), 0)
                    elif mtype == "chat":
                        is_dm = bool(msg.get("dm"))
                        if is_dm or (
                            msg.get("channel") == self._wire_channel()
                            and msg.get("invite_code", "") == self.active_invite_code
                        ):
                            Clock.schedule_once(lambda dt, m=msg: self._on_cloud_chat(m), 0)
                    elif mtype == "tag_alert":
                        Clock.schedule_once(lambda dt, m=msg: self._on_cloud_tag_alert(m), 0)
                    elif mtype == "chat_status":
                        Clock.schedule_once(lambda dt, m=msg: self._on_chat_status(m), 0)
                    elif mtype == "info":
                        txt = msg.get("message", "")
                        Clock.schedule_once(lambda dt, t=txt: setattr(self.lcd_status, 'text', t), 0)
                except Exception:
                    pass

        @mainthread
        def _set_peer_count(self, msg_ch, msg_code, count, gen=None):
            if gen is not None and (gen != self._connect_gen or not self.want_cloud):
                return
            if msg_ch != self._wire_channel() or msg_code != self.active_invite_code:
                return
            self.peer_count = max(1, int(count))
            self._room_count_synced = True
            if self.net_mode == "cloud":
                self._update_peer_ui()

        @mainthread
        def _on_ws_close(self, gen):
            if self._stopping or gen != self._connect_gen:
                return
            if not self.want_cloud:
                return
            self.net_mode = "lan"
            self._sync_bg_heartbeat(active=False)
            self.peer_count = 0
            self._room_count_synced = False
            self.online_friends.clear()
            self._update_friends_btn_label()
            if self._friends_popup:
                self._refresh_friends_rows()
            if hasattr(self, "online_label"):
                self.online_label.text = "ONLINE: --"
            self.cloud_receiver.stop()
            self.ws_client = None
            self.net_mode_btn.text = "Reconnecting"
            self.net_mode_btn.background_color = (0.55, 0.42, 0.0, 1)
            self.lcd_status.text = "Relay dropped! Reconnecting..."
            Clock.schedule_once(lambda dt: self._retry_cloud_if_wanted(gen), 3.0)

        def _on_ws_error(self, error):
            print(f"[WS] Error: {error}")

        @mainthread
        def _handle_tx_error(self, err):
            self.lcd_status.text = f"Mic err: {err[:28]}"
            if platform == 'android':
                try:
                    from android.permissions import request_permissions, Permission
                    request_permissions([Permission.RECORD_AUDIO])
                except Exception:
                    pass

        # ─── Fixed ID, Friends, Invites, & Isolated Room Routing ──────────────
        def _wire_channel(self):
            return compute_wire_channel(
                self.current_channel, self.is_private_mode, self.active_invite_code
            )

        def _current_room_label(self):
            if self.active_invite_code:
                return f"INV {self.active_invite_code}"
            prefix = "PVT" if self.is_private_mode else "PUB"
            return f"{prefix} CH {self.current_channel}"

        def _send_cloud_json(self, payload):
            if self.ws_client and self.ws_client.connected:
                self.ws_client.send_text(json.dumps(payload))
                return True
            return False

        def _send_cloud_join(self):
            payload = {
                "type": "join",
                "channel": self._wire_channel(),
                "device_id": self.fixed_id,
                "session_id": self.session_id,
            }
            if self.active_invite_code:
                payload["invite_code"] = self.active_invite_code
            return self._send_cloud_json(payload)

        def _request_presence(self):
            ids = self.friends_store.friend_ids()
            if self.net_mode == "cloud":
                self._send_cloud_json({
                    "type": "presence",
                    "ids": ids,
                    "channel": self._wire_channel(),
                    "invite_code": self.active_invite_code,
                })
            elif self.net_mode == "lan" and self.is_powered_on and self.lan_presence.is_running:
                self.online_friends = self.lan_presence.online_friend_ids(ids)
                self._update_friends_btn_label()
                if self._friends_popup:
                    self._refresh_friends_rows()
                self.lan_presence.probe_now()

        def _update_friends_btn_label(self):
            friend_ids = set(self.friends_store.friend_ids())
            total = len(friend_ids)
            online = len(self.online_friends & friend_ids)
            if total and (self.net_mode == "cloud" or (self.net_mode == "lan" and self.is_powered_on and self.lan_presence.is_running)):
                self.friends_btn.text = f"FRIENDS ({online}/{total})"
            else:
                self.friends_btn.text = f"FRIENDS ({total})"

        def _update_chat_btn_label(self):
            if self.chat_unread > 0:
                self.chat_btn.text = f"CHAT ({self.chat_unread} NEW)"
                self.chat_btn.background_color = (0.72, 0.42, 0.05, 1)
            else:
                self.chat_btn.text = f"CHAT ({len(self.chat_history)})"
                self.chat_btn.background_color = (0.14, 0.32, 0.30, 1)

        def _append_chat_entry(self, entry, incoming=False):
            self.chat_history.append(entry)
            if len(self.chat_history) > 120:
                self.chat_history = self.chat_history[-120:]
            if incoming and not self._chat_popup:
                self.chat_unread += 1
            self._update_chat_btn_label()
            if self._chat_popup:
                self._refresh_chat_rows()

        def _on_cloud_chat(self, msg):
            entry = format_chat_entry(
                from_id=msg.get("from", ""),
                text=msg.get("text", ""),
                to_id=msg.get("to", ""),
                dm=bool(msg.get("dm")),
                local_id=self.fixed_id,
                friends_store=self.friends_store,
                mentions=msg.get("mentions"),
            )
            self._append_chat_entry(entry, incoming=True)
            who = self.friends_store.display_name(msg.get("from", ""))
            if entry["dm"] or entry["tagged_me"]:
                if not msg.get("from_invite") and self._should_notify_seq(msg.get("seq")):
                    _send_android_notification(
                        f"@{who}" if entry["tagged_me"] else f"DM from {who}",
                        entry["text"],
                    )
                self.lcd_status.text = f"@TAG {who}: {entry['text'][:24]}"
            elif not self.is_transmitting:
                self.lcd_status.text = f"CHAT {who}: {entry['text'][:24]}"

        def _on_cloud_tag_alert(self, msg):
            room_tag = msg.get("invite_code") or f"CH {msg.get('channel', 1)}"
            entry = format_chat_entry(
                from_id=msg.get("from", ""),
                text=msg.get("text", ""),
                local_id=self.fixed_id,
                friends_store=self.friends_store,
                mentions=[self.fixed_id],
                tag_room=room_tag,
            )
            self._append_chat_entry(entry, incoming=True)
            who = self.friends_store.display_name(msg.get("from", ""))
            if self._should_notify_seq(msg.get("seq")):
                _send_android_notification(f"@{who} tagged you ({room_tag})", entry["text"])
            self.lcd_status.text = f"@TAG from {who}: {entry['text'][:22]}"

        def _on_chat_status(self, msg):
            who = self.friends_store.display_name(msg.get("to", ""))
            if msg.get("queued"):
                self.lcd_status.text = f"Queued for {who} (delivers on open)"
            elif not msg.get("ok"):
                self.lcd_status.text = f"{who} is offline"

        def _on_lan_text_packet(self, packet):
            try:
                if len(packet) < 9 or packet[:4] != TEXT_HEADER:
                    return
                if packet[4:8] == self.device_id or packet[8] != self._wire_channel():
                    return
                payload = json.loads(packet[9:].decode('utf-8'))
                to_id = normalize_fixed_id(payload.get("to", ""))
                if to_id and to_id != self.fixed_id:
                    return
                from_id = packet[4:8].decode('ascii', errors='ignore')
                entry = format_chat_entry(
                    from_id=from_id,
                    text=payload.get("text", ""),
                    to_id=to_id,
                    dm=bool(to_id),
                    local_id=self.fixed_id,
                    friends_store=self.friends_store,
                    mentions=payload.get("mentions"),
                )
                inv_code = normalize_invite_code(payload.get("invite_code", ""))
                if inv_code:
                    self._show_incoming_invite_popup(from_id, inv_code, packet[8])
                    return
                self._append_chat_entry(entry, incoming=True)
                who = self.friends_store.display_name(from_id)
                if entry["dm"] or entry["tagged_me"]:
                    _send_android_notification(f"@{who}", entry["text"])
                self.lcd_status.text = f"LAN Chat {who}: {entry['text'][:22]}"
            except Exception:
                pass

        def _chat_target_label(self):
            if not self.chat_target_id:
                return f"Group: {self._current_room_label()}"
            return f"Chat: {self.friends_store.display_name(self.chat_target_id)}"

        def _chat_item_matches_target(self, item):
            if not self.chat_target_id:
                return not item.get("dm")
            return bool(item.get("dm")) and (
                item.get("from") == self.chat_target_id or item.get("to") == self.chat_target_id
            )

        def _select_chat_target(self, target_id):
            self.chat_target_id = target_id or ""
            if self._chat_target_btn:
                self._chat_target_btn.text = self._chat_target_label()
            self._refresh_chat_rows()

        def _open_chat_picker(self):
            box = BoxLayout(orientation='vertical', spacing=dp(6), padding=dp(8))
            scroll = ScrollView(size_hint_y=1.0)
            lst = BoxLayout(orientation='vertical', spacing=dp(6), size_hint_y=None)
            lst.bind(minimum_height=lst.setter('height'))
            scroll.add_widget(lst)
            box.add_widget(scroll)
            popup = Popup(title="Choose Chat (Group or Friend)", content=box, size_hint=(0.88, 0.72))

            def _pick(tid):
                popup.dismiss()
                self._select_chat_target(tid)

            grp_btn = Button(
                text=f"Group: {self._current_room_label()}",
                size_hint_y=None, height=dp(44), font_size='14sp', bold=True,
                background_color=(0.0, 0.36, 0.29, 1) if not self.chat_target_id else (0.16, 0.22, 0.26, 1)
            )
            grp_btn.bind(on_release=lambda *a: _pick(""))
            lst.add_widget(grp_btn)

            online_ids = set(getattr(self, "online_friend_ids", []) or [])
            for fr in self.friends_store.list_friends():
                fid = fr["id"]
                name = fr.get("name") or fid
                status = "Online" if fid in online_ids else "Offline"
                btn = Button(
                    text=f"{name} ({fid}) • {status}",
                    size_hint_y=None, height=dp(44), font_size='13sp',
                    background_color=(0.0, 0.36, 0.29, 1) if self.chat_target_id == fid else (0.125, 0.173, 0.20, 1)
                )
                btn.bind(on_release=lambda *a, target=fid: _pick(target))
                lst.add_widget(btn)

            btn_close = Button(text="Cancel", size_hint_y=None, height=dp(40), background_color=(0.30, 0.32, 0.38, 1))
            btn_close.bind(on_release=lambda *a: popup.dismiss())
            box.add_widget(btn_close)
            popup.open()

        def _cycle_chat_target(self):
            self._open_chat_picker()

        def _insert_tag_into_chat(self):
            friends = self.friends_store.list_friends()
            if not friends:
                self.lcd_status.text = "Add a friend first to @tag"
                return
            entry = friends[self._tag_cycle_idx % len(friends)]
            self._tag_cycle_idx += 1
            if self._chat_input is not None:
                cur = self._chat_input.text
                sep = "" if (not cur or cur.endswith(" ")) else " "
                self._chat_input.text = f"{cur}{sep}@{entry['id']} "

        def send_chat_message(self, raw_text):
            text = (raw_text or "").strip()[:400]
            if not text:
                return
            mentions = extract_mentions(text, self.friends_store.list_friends())
            dm = bool(self.chat_target_id)
            entry = format_chat_entry(
                from_id=self.fixed_id,
                text=text,
                to_id=self.chat_target_id,
                dm=dm,
                local_id=self.fixed_id,
                friends_store=self.friends_store,
                mentions=mentions,
            )
            self._append_chat_entry(entry, incoming=False)
            if self._chat_input is not None:
                self._chat_input.text = ""
            if self.net_mode == "cloud":
                self._send_cloud_json({
                    "type": "chat",
                    "from": self.fixed_id,
                    "device_id": self.fixed_id,
                    "to": self.chat_target_id,
                    "channel": self._wire_channel(),
                    "invite_code": self.active_invite_code,
                    "text": text,
                    "mentions": mentions,
                })
            else:
                wire_ch = self._wire_channel()
                body = json.dumps({
                    "text": text,
                    "to": self.chat_target_id,
                    "mentions": mentions,
                }).encode('utf-8')
                pkt = TEXT_HEADER + self.device_id + bytes([wire_ch]) + body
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

        def open_chat_popup(self):
            self.chat_unread = 0
            self._update_chat_btn_label()
            if self._chat_popup:
                self._refresh_chat_rows()
                return
            box = BoxLayout(orientation='vertical', spacing=dp(10), padding=dp(12))

            top_row = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(8))
            self._chat_target_btn = Button(
                text=self._chat_target_label(), font_size='13sp', bold=True,
                size_hint_x=0.66, background_color=(0.18, 0.34, 0.50, 1)
            )
            self._chat_target_btn.bind(on_release=lambda *a: self._cycle_chat_target())
            btn_tag = Button(
                text="@Tag", font_size='13sp', bold=True,
                size_hint_x=0.34, background_color=(0.62, 0.38, 0.08, 1)
            )
            btn_tag.bind(on_release=lambda *a: self._insert_tag_into_chat())
            top_row.add_widget(self._chat_target_btn)
            top_row.add_widget(btn_tag)
            box.add_widget(top_row)

            self._chat_scroll = ScrollView(size_hint_y=1.0)
            with self._chat_scroll.canvas.before:
                Color(0.043, 0.078, 0.102, 1)
                self._chat_bg_rect = RoundedRectangle(pos=self._chat_scroll.pos, size=self._chat_scroll.size, radius=[dp(8)])
            self._chat_scroll.bind(
                pos=lambda inst, v: setattr(self._chat_bg_rect, 'pos', v),
                size=lambda inst, v: setattr(self._chat_bg_rect, 'size', v),
            )
            self._chat_box = BoxLayout(orientation='vertical', spacing=dp(8), size_hint_y=None, padding=[dp(8), dp(8)])
            self._chat_box.bind(minimum_height=self._chat_box.setter('height'))
            self._chat_scroll.add_widget(self._chat_box)
            box.add_widget(self._chat_scroll)

            send_row = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(8))
            self._chat_input = TextInput(
                hint_text="Type message or @ID...", multiline=False, font_size='14sp', size_hint_x=0.72
            )
            self._chat_input.bind(on_text_validate=lambda *a: self.send_chat_message(self._chat_input.text))
            btn_send = Button(
                text="SEND", font_size='14sp', bold=True,
                size_hint_x=0.28, background_color=(0.12, 0.56, 0.25, 1)
            )
            btn_send.bind(on_release=lambda *a: self.send_chat_message(self._chat_input.text))
            send_row.add_widget(self._chat_input)
            send_row.add_widget(btn_send)
            box.add_widget(send_row)

            btn_close = Button(
                text="Close Chat", size_hint_y=None, height=dp(44), font_size='14sp',
                background_color=(0.30, 0.32, 0.38, 1)
            )
            box.add_widget(btn_close)

            popup = Popup(title="Walkie Chat & Direct Messages", content=box, size_hint=(0.95, 0.90))
            btn_close.bind(on_release=lambda *a: popup.dismiss())
            popup.bind(on_dismiss=lambda *a: self._clear_chat_popup_refs())
            self._chat_popup = popup
            self._refresh_chat_rows()
            popup.open()

        def _clear_chat_popup_refs(self):
            self._chat_popup = None
            self._chat_box = None
            self._chat_scroll = None
            self._chat_input = None
            self._chat_target_btn = None

        def _refresh_chat_rows(self):
            if not self._chat_box:
                return
            self._chat_box.clear_widgets()
            visible = [item for item in self.chat_history if self._chat_item_matches_target(item)]
            if not visible:
                target_name = self.friends_store.display_name(self.chat_target_id) if self.chat_target_id else self._current_room_label()
                empty = Label(
                    text=f"No messages in {target_name} yet.\nTap the top button to switch between Group and Friends.",
                    size_hint_y=None, height=dp(60), halign='center', font_size='13sp'
                )
                self._chat_box.add_widget(empty)
                return
            colors = {
                "me_room": (0.45, 0.95, 0.55, 1),
                "me_dm": (0.45, 0.95, 0.85, 1),
                "peer_room": (0.90, 0.92, 0.96, 1),
                "peer_dm": (0.65, 0.85, 1.0, 1),
                "tag": (1.0, 0.72, 0.22, 1),
            }
            for item in visible:
                is_mine = item["kind"].startswith("me_")
                is_tag = item["kind"] == "tag"
                bubble_bg = (0.0, 0.36, 0.29, 1) if is_mine else ((0.28, 0.20, 0.08, 1) if is_tag else (0.125, 0.173, 0.20, 1))
                row = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(44), spacing=dp(6))
                if is_mine:
                    row.add_widget(Widget(size_hint_x=0.18))
                bubble = BoxLayout(
                    orientation='vertical', size_hint_x=0.82, size_hint_y=None,
                    padding=[dp(10), dp(6), dp(10), dp(6)], spacing=dp(2)
                )
                with bubble.canvas.before:
                    Color(*bubble_bg)
                    rect = RoundedRectangle(pos=bubble.pos, size=bubble.size, radius=[dp(12)])
                bubble.bind(
                    pos=lambda inst, v, r=rect: setattr(r, 'pos', v),
                    size=lambda inst, v, r=rect: setattr(r, 'size', v),
                )
                lbl = Label(
                    text=item["line"],
                    color=colors.get(item["kind"], (0.94, 0.96, 0.98, 1)),
                    halign='left',
                    valign='middle',
                    font_size='13sp',
                    size_hint_y=None,
                    height=dp(28),
                )
                def _sync_h(inst, sz, b=bubble, r=row):
                    h = max(dp(30), sz[1] + dp(14))
                    inst.height = h
                    b.height = h + dp(12)
                    r.height = b.height
                lbl.bind(
                    width=lambda inst, w: setattr(inst, 'text_size', (max(100, w - dp(4)), None)),
                    texture_size=_sync_h,
                )
                bubble.add_widget(lbl)
                row.add_widget(bubble)
                if not is_mine:
                    row.add_widget(Widget(size_hint_x=0.18))
                self._chat_box.add_widget(row)
            if self._chat_scroll:
                self._chat_scroll.scroll_y = 0

        def copy_fixed_id(self):
            msg = f"Your Fixed ID: {self.fixed_id}"
            if Clipboard:
                try:
                    Clipboard.copy(self.fixed_id)
                    msg = f"Copied Fixed ID: {self.fixed_id}"
                except Exception:
                    pass
            self.lcd_status.text = msg
            if self._friends_popup_status:
                self._friends_popup_status.text = msg

        def _on_presence_update(self, online_ids):
            friend_ids = set(self.friends_store.friend_ids())
            self.online_friends = set(online_ids) & friend_ids
            self._update_friends_btn_label()
            if self._friends_popup:
                self._refresh_friends_rows()

        def _on_invite_feedback(self, msg):
            mtype = msg.get("type")
            if mtype == "invite_status":
                who = self.friends_store.display_name(msg.get("to", ""))
                code = msg.get("invite_code", "")
                if msg.get("ok") and msg.get("queued"):
                    status = f"Queued invite for {who} -> {code}"
                elif msg.get("ok"):
                    status = f"Invited {who} -> Room {code}"
                elif msg.get("reason") == "not_found":
                    status = f"User {msg.get('to', '')} does not exist!"
                elif msg.get("reason") == "offline":
                    status = f"{who} offline (share code {code})"
                else:
                    status = f"Invite failed for {who}"
            else:
                who = self.friends_store.display_name(msg.get("from", ""))
                code = msg.get("invite_code", "")
                status = f"{who} joined {code}!" if msg.get("accepted") else f"{who} declined invite"
            self.lcd_status.text = status
            if self._friends_popup_status:
                self._friends_popup_status.text = status

        def _on_room_btn(self):
            if self.active_invite_code:
                self.leave_invite_room()
            else:
                self.open_friends_popup()

        def enter_invite_room(self, code, status_msg=""):
            clean = normalize_invite_code(code)
            if not clean:
                return False
            self.active_invite_code = clean
            self.is_private_mode = True
            self._apply_room_change(status_msg or f"Private Room: {clean}")
            return True

        def leave_invite_room(self):
            self.active_invite_code = ""
            self.is_private_mode = False
            self._apply_room_change(f"Back to Public CH {self.current_channel}")

        def _restart_tx_if_active(self):
            if not self.is_transmitting:
                return
            wire_ch = self._wire_channel()
            self.cloud_transmitter.stop()
            self.lan_transmitter.stop()
            if self.net_mode == "cloud":
                self.cloud_transmitter.start(wire_ch)
            else:
                self.lan_transmitter.start(wire_ch)

        def _apply_room_change(self, status_msg=""):
            wire_ch = self._wire_channel()
            if self.net_mode == "lan":
                self.lan_receiver.stop()
                if self.is_powered_on:
                    self._start_lan_services(wire_ch)
                    self.peer_count = self.lan_presence.room_peer_count(wire_ch, include_self=True)
                    if hasattr(self, "online_label"):
                        self.online_label.text = f"ONLINE: {self.peer_count}"
            elif self.net_mode == "cloud":
                self.cloud_receiver.channel = wire_ch
                self.cloud_receiver.flush()
                if self.is_powered_on and not self.cloud_receiver.running:
                    self.cloud_receiver.start(wire_ch)
                self._room_count_synced = False
                if hasattr(self, "online_label"):
                    self.online_label.text = "ONLINE: ..."
                self._send_cloud_join()
            self._restart_tx_if_active()

            is_orange = bool(self.is_private_mode or self.active_invite_code)
            lcd_rgba = COLOR_LCD_ORANGE if is_orange else COLOR_LCD_GREEN
            self.lcd_color.rgba = lcd_rgba
            self.ptt_border_color.rgba = lcd_rgba
            self.led_label.color = lcd_rgba
            if self.active_invite_code:
                self.mode_btn.text = "Public  [b]INVITE[/b]"
                self.channel_title.text = f"INV CODE: {self.active_invite_code}"
                self.hashtag_label.text = "#InviteRoom"
                self.room_btn.text = f"EXIT: {self.active_invite_code}"
            elif self.is_private_mode:
                self.mode_btn.text = "Public  [b]PRIVATE[/b]"
                self.channel_title.text = f"PVT CH {self.current_channel} / {self.total_channels}"
                self.hashtag_label.text = "#MyFamily (Isolated)"
                self.room_btn.text = "ROOM: PVT"
            else:
                self.mode_btn.text = "[b]PUBLIC[/b]  Private"
                self.channel_title.text = f"CH {self.current_channel} / {self.total_channels}"
                self.hashtag_label.text = "#MainSquad"
                self.room_btn.text = "ROOM: PUB"
            if status_msg:
                self.lcd_status.text = status_msg
            else:
                self.reset_lcd_status(0)

        def open_friends_popup(self):
            if self._friends_popup:
                self._request_presence()
                self._refresh_friends_rows()
                return
            box = BoxLayout(orientation='vertical', spacing=dp(10), padding=dp(12))

            id_row = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(8))
            id_row.add_widget(Label(
                text=f"ID: [b]{self.fixed_id}[/b]", markup=True, font_size='15sp', size_hint_x=0.38
            ))
            btn_copy = Button(
                text="Copy ID", size_hint_x=0.31, font_size='13sp', bold=True,
                background_color=(0.15, 0.38, 0.62, 1)
            )
            btn_my_qr = Button(
                text="My QR", size_hint_x=0.31, font_size='13sp', bold=True,
                background_color=(0.14, 0.52, 0.36, 1)
            )
            btn_copy.bind(on_release=lambda *a: self.copy_fixed_id())
            btn_my_qr.bind(on_release=lambda *a: self.open_my_qr_popup())
            id_row.add_widget(btn_copy)
            id_row.add_widget(btn_my_qr)
            box.add_widget(id_row)

            qr_scan_btn = Button(
                text="Scan Friend's QR Code to Add",
                size_hint_y=None, height=dp(46), font_size='14sp', bold=True,
                background_color=(0.10, 0.45, 0.72, 1)
            )
            qr_scan_btn.bind(on_release=lambda *a: self.start_qr_friend_scan())
            box.add_widget(qr_scan_btn)

            self._invite_code_input = TextInput(
                text=self.active_invite_code, hint_text="Private Room Invite Code (optional)",
                multiline=False, font_size='14sp', size_hint_y=None, height=dp(44)
            )
            box.add_widget(self._invite_code_input)

            code_btns = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(10))
            btn_new = Button(text="New Code", font_size='13sp', bold=True, background_color=(0.68, 0.40, 0.06, 1))
            btn_join = Button(text="Join Code", font_size='13sp', bold=True, background_color=(0.12, 0.52, 0.24, 1))
            btn_pub = Button(text="Public CH", font_size='13sp', bold=True, background_color=(0.28, 0.32, 0.40, 1))
            btn_new.bind(on_release=lambda *a: self._create_new_invite_code())
            btn_join.bind(on_release=lambda *a: self._join_typed_invite_code())
            btn_pub.bind(on_release=lambda *a: self._leave_from_popup())
            code_btns.add_widget(btn_new)
            code_btns.add_widget(btn_join)
            code_btns.add_widget(btn_pub)
            box.add_widget(code_btns)

            add_inputs = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(8))
            fid_in = TextInput(hint_text="Friend ID (4ch)", multiline=False, size_hint_x=0.42, font_size='14sp')
            fname_in = TextInput(hint_text="Name (optional)", multiline=False, size_hint_x=0.58, font_size='14sp')
            add_inputs.add_widget(fid_in)
            add_inputs.add_widget(fname_in)
            box.add_widget(add_inputs)

            add_btns = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(10))
            btn_save = Button(text="+ Save Friend", font_size='13sp', bold=True, background_color=(0.15, 0.48, 0.26, 1))
            btn_inv = Button(text="@Tag / Invite", font_size='13sp', bold=True, background_color=(0.12, 0.38, 0.74, 1))
            btn_save.bind(on_release=lambda *a: self._add_friend_from_inputs(fid_in, fname_in, invite=False))
            btn_inv.bind(on_release=lambda *a: self._add_friend_from_inputs(fid_in, fname_in, invite=True))
            add_btns.add_widget(btn_save)
            add_btns.add_widget(btn_inv)
            box.add_widget(add_btns)

            scroll = ScrollView(size_hint_y=1.0)
            self._friends_list_box = BoxLayout(orientation='vertical', spacing=dp(8), size_hint_y=None)
            self._friends_list_box.bind(minimum_height=self._friends_list_box.setter('height'))
            scroll.add_widget(self._friends_list_box)
            box.add_widget(scroll)

            self._friends_popup_status = Label(
                text="Tap @Invite to ping a friend's phone like Discord!",
                size_hint_y=None, height=dp(30), font_size='12sp'
            )
            box.add_widget(self._friends_popup_status)

            btn_close = Button(
                text="Close", size_hint_y=None, height=dp(48), font_size='14sp', bold=True,
                background_color=(0.30, 0.32, 0.38, 1)
            )
            box.add_widget(btn_close)

            popup = Popup(title="Friends & Private Invites", content=box, size_hint=(0.95, 0.90))
            btn_close.bind(on_release=lambda *a: popup.dismiss())
            popup.bind(on_dismiss=lambda *a: self._clear_friends_popup_refs())
            self._friends_popup = popup
            self._refresh_friends_rows()
            popup.open()
            self._request_presence()

        def _clear_friends_popup_refs(self):
            self._friends_popup = None
            self._friends_list_box = None
            self._friends_popup_status = None
            self._pending_friend_names = {}
            self._invite_code_input = None

        def open_my_qr_popup(self):
            if self._qr_popup:
                self._qr_popup.dismiss()
            payload = format_friend_qr(self.fixed_id)
            box = BoxLayout(orientation='vertical', spacing=dp(10), padding=dp(14))
            qr_w = QrCodeWidget(payload, size_hint=(1, 1))
            box.add_widget(qr_w)
            lbl = Label(
                text=f"My Fixed ID: [b]{self.fixed_id}[/b]\nLet your friend scan this QR code",
                markup=True, halign='center', size_hint_y=None, height=dp(46), font_size='14sp'
            )
            box.add_widget(lbl)
            btn_close = Button(
                text="Close QR", size_hint_y=None, height=dp(46), font_size='14sp', bold=True,
                background_color=(0.30, 0.32, 0.38, 1)
            )
            box.add_widget(btn_close)
            popup = Popup(title=f"My Walkie QR ({self.fixed_id})", content=box, size_hint=(0.90, 0.72))
            btn_close.bind(on_release=lambda *a: popup.dismiss())
            popup.bind(on_dismiss=lambda *a, p=popup: setattr(self, '_qr_popup', None) if self._qr_popup is p else None)
            self._qr_popup = popup
            popup.open()

        def start_qr_friend_scan(self):
            if platform == 'android':
                try:
                    from android.permissions import request_permissions, Permission, check_permission
                    if not check_permission(Permission.CAMERA):
                        def _on_perm(perms, grants):
                            if grants and all(grants):
                                Clock.schedule_once(lambda dt: self._launch_android_qr_scanner() or self.open_qr_import_popup(), 0)
                            else:
                                Clock.schedule_once(lambda dt: self._set_qr_status("Camera permission needed for QR scan"), 0)
                        request_permissions([Permission.CAMERA], _on_perm)
                        return
                except Exception:
                    pass
                if self._launch_android_qr_scanner():
                    return
            self.open_qr_import_popup()

        def _launch_android_qr_scanner(self):
            try:
                WalkieActivity = autoclass('org.walkietalkie.pttwalkietalkie.WalkieActivity')
                started = WalkieActivity.startQrScan()
                if not started:
                    return False
                if self._qr_poll_event:
                    self._qr_poll_event.cancel()
                self._qr_poll_event = Clock.schedule_interval(self._poll_android_qr_scan, 0.15)
                return True
            except Exception as e:
                print(f"[QR] Android camera scanner unavailable: {e}")
                return False

        def _poll_android_qr_scan(self, dt):
            try:
                WalkieActivity = autoclass('org.walkietalkie.pttwalkietalkie.WalkieActivity')
                res = WalkieActivity.pollQrResult()
                if not res:
                    return
                if self._qr_poll_event:
                    self._qr_poll_event.cancel()
                    self._qr_poll_event = None
                if res == "__CANCELLED__":
                    self._set_qr_status("QR scan cancelled")
                    return
                if res.startswith("__ERR__:"):
                    self._set_qr_status(f"Camera error: {res[8:36]}")
                    return
                self._handle_scanned_qr(res)
            except Exception as e:
                if self._qr_poll_event:
                    self._qr_poll_event.cancel()
                    self._qr_poll_event = None
                self._set_qr_status(f"QR poll error: {e}")

        def open_qr_import_popup(self):
            if self._qr_popup:
                self._qr_popup.dismiss()
            box = BoxLayout(orientation='vertical', spacing=dp(10), padding=dp(14))
            box.add_widget(Label(
                text="Paste scanned QR text (WALKIE:XXXX) or path to QR image:",
                size_hint_y=None, height=dp(36), font_size='13sp'
            ))
            qr_in = TextInput(
                hint_text="WALKIE:K7M2 or /path/to/qr.png",
                multiline=False, size_hint_y=None, height=dp(44), font_size='14sp'
            )
            box.add_widget(qr_in)
            row = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(10))
            btn_add = Button(text="Add from QR", bold=True, background_color=(0.14, 0.52, 0.28, 1))
            btn_cancel = Button(text="Cancel", bold=True, background_color=(0.35, 0.37, 0.42, 1))

            def _submit(*a):
                val = qr_in.text.strip()
                if val and os.path.isfile(val):
                    try:
                        val = decode_qr_image_file(val)
                    except Exception:
                        val = ""
                if self._qr_popup:
                    self._qr_popup.dismiss()
                self._handle_scanned_qr(val)

            btn_add.bind(on_release=_submit)
            btn_cancel.bind(on_release=lambda *a: self._qr_popup.dismiss() if self._qr_popup else None)
            row.add_widget(btn_add)
            row.add_widget(btn_cancel)
            box.add_widget(row)
            popup = Popup(title="Add Friend via QR", content=box, size_hint=(0.90, 0.44))
            popup.bind(on_dismiss=lambda *a, p=popup: setattr(self, '_qr_popup', None) if self._qr_popup is p else None)
            self._qr_popup = popup
            popup.open()

        def _set_qr_status(self, msg):
            self.lcd_status.text = msg
            if self._friends_popup_status:
                self._friends_popup_status.text = msg

        def _stop_android_qr_scan(self):
            if getattr(self, '_qr_poll_event', None):
                self._qr_poll_event.cancel()
                self._qr_poll_event = None
            try:
                cls = self._walkie_activity_cls
                if cls is None and platform == 'android':
                    cls = autoclass('org.walkietalkie.pttwalkietalkie.WalkieActivity')
                if cls:
                    cls.cancelQrScan()
            except Exception:
                pass

        def _handle_scanned_qr(self, raw_text):
            fid, sname = parse_friend_qr(raw_text)
            if not fid:
                self._set_qr_status("Invalid Walkie QR code")
                return False
            if fid == self.fixed_id:
                self._set_qr_status("Cannot add your own Fixed ID")
                return False
            self._prompt_scanned_friend_name(fid, sname)
            return True

        def _prompt_scanned_friend_name(self, fid, suggested_name=""):
            old = self._qr_popup
            self._qr_popup = None
            if old:
                old.dismiss()

            existing = self.friends_store.get_name(fid)
            prefill = suggested_name or (existing if existing and existing != f"Friend-{fid}" else "")
            status_word = "Already in Friends list — update name?" if self.friends_store.is_friend(fid) else "New Friend Scanned!"

            box = BoxLayout(orientation='vertical', spacing=dp(10), padding=dp(14))
            box.add_widget(Label(
                text=f"{status_word}  ID: {fid}",
                size_hint_y=None, height=dp(26), font_size='15sp', bold=True, color=(0.55, 0.95, 0.65, 1)
            ))
            box.add_widget(Label(
                text="Enter name for this friend:",
                size_hint_y=None, height=dp(24), font_size='13sp', halign='left'
            ))
            name_in = TextInput(
                text=prefill, hint_text="e.g. Alex, Mom, Base",
                multiline=False, size_hint_y=None, height=dp(44), font_size='15sp'
            )
            box.add_widget(name_in)

            row_actions = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(10))
            btn_save = Button(text="Save Friend", bold=True, font_size='14sp', background_color=(0.14, 0.55, 0.30, 1))
            btn_invite = Button(text="Save & Invite", bold=True, font_size='14sp', background_color=(0.82, 0.45, 0.12, 1))

            def _commit(send_invite=False):
                fname = name_in.text.strip()
                ok, msg = self.friends_store.add_friend(fid, fname)
                cur = self._qr_popup
                self._qr_popup = None
                if cur:
                    cur.dismiss()
                if ok:
                    disp = self.friends_store.get_name(fid)
                    self._set_qr_status(f"QR saved: {disp} ({fid})")
                    self._update_friends_btn_label()
                    self._refresh_friends_rows()
                    self._request_presence()
                    if send_invite:
                        self._send_friend_invite(fid)
                else:
                    self._set_qr_status(f"QR: {msg}")

            btn_save.bind(on_release=lambda *a: _commit(False))
            btn_invite.bind(on_release=lambda *a: _commit(True))
            name_in.bind(on_text_validate=lambda *a: _commit(False))
            row_actions.add_widget(btn_save)
            row_actions.add_widget(btn_invite)
            box.add_widget(row_actions)

            btn_cancel = Button(
                text="Cancel", bold=True, size_hint_y=None, height=dp(40),
                background_color=(0.35, 0.37, 0.42, 1)
            )

            def _cancel(*a):
                cur = self._qr_popup
                self._qr_popup = None
                if cur:
                    cur.dismiss()
                self._set_qr_status("Cancelled adding scanned friend")

            btn_cancel.bind(on_release=_cancel)
            box.add_widget(btn_cancel)

            popup = Popup(title="Name Scanned Friend", content=box, size_hint=(0.90, None), height=dp(290))
            popup.bind(on_dismiss=lambda *a, p=popup: setattr(self, '_qr_popup', None) if self._qr_popup is p else None)
            self._qr_popup = popup
            popup.open()
            Clock.schedule_once(lambda dt: setattr(name_in, 'focus', True), 0.15)

        def open_my_qr_popup(self):
            if self._qr_popup:
                self._qr_popup.dismiss()
            payload = format_friend_qr(self.fixed_id)
            box = BoxLayout(orientation='vertical', spacing=dp(10), padding=dp(14))
            qr_w = QrCodeWidget(payload, size_hint=(1, 1))
            box.add_widget(qr_w)
            lbl = Label(
                text=f"My Fixed ID: [b]{self.fixed_id}[/b]\nLet your friend scan this QR code",
                markup=True, halign='center', size_hint_y=None, height=dp(46), font_size='14sp'
            )
            box.add_widget(lbl)
            btn_close = Button(
                text="Close QR", size_hint_y=None, height=dp(46), font_size='14sp', bold=True,
                background_color=(0.30, 0.32, 0.38, 1)
            )
            box.add_widget(btn_close)
            popup = Popup(title=f"My Walkie QR ({self.fixed_id})", content=box, size_hint=(0.90, 0.72))
            btn_close.bind(on_release=lambda *a: popup.dismiss())
            popup.bind(on_dismiss=lambda *a, p=popup: setattr(self, '_qr_popup', None) if self._qr_popup is p else None)
            self._qr_popup = popup
            popup.open()

        def start_qr_friend_scan(self):
            if platform == 'android':
                try:
                    from android.permissions import request_permissions, Permission, check_permission
                    if not check_permission(Permission.CAMERA):
                        def _on_perm(perms, grants):
                            if grants and all(grants):
                                Clock.schedule_once(lambda dt: self._launch_android_qr_scanner() or self.open_qr_import_popup(), 0)
                            else:
                                Clock.schedule_once(lambda dt: self._set_qr_status("Camera permission needed for QR scan"), 0)
                        request_permissions([Permission.CAMERA], _on_perm)
                        return
                except Exception:
                    pass
                if self._launch_android_qr_scanner():
                    return
            self.open_qr_import_popup()

        def _launch_android_qr_scanner(self):
            try:
                WalkieActivity = autoclass('org.walkietalkie.pttwalkietalkie.WalkieActivity')
                started = WalkieActivity.startQrScan()
                if not started:
                    return False
                if self._qr_poll_event:
                    self._qr_poll_event.cancel()
                self._qr_poll_event = Clock.schedule_interval(self._poll_android_qr_scan, 0.15)
                return True
            except Exception as e:
                print(f"[QR] Android camera scanner unavailable: {e}")
                return False

        def _poll_android_qr_scan(self, dt):
            try:
                WalkieActivity = autoclass('org.walkietalkie.pttwalkietalkie.WalkieActivity')
                res = WalkieActivity.pollQrResult()
                if not res:
                    return
                if self._qr_poll_event:
                    self._qr_poll_event.cancel()
                    self._qr_poll_event = None
                if res == "__CANCELLED__":
                    self._set_qr_status("QR scan cancelled")
                    return
                if res.startswith("__ERR__:"):
                    self._set_qr_status(f"Camera error: {res[8:36]}")
                    return
                self._handle_scanned_qr(res)
            except Exception as e:
                if self._qr_poll_event:
                    self._qr_poll_event.cancel()
                    self._qr_poll_event = None
                self._set_qr_status(f"QR poll error: {e}")

        def open_qr_import_popup(self):
            if self._qr_popup:
                self._qr_popup.dismiss()
            box = BoxLayout(orientation='vertical', spacing=dp(10), padding=dp(14))
            box.add_widget(Label(
                text="Paste scanned QR text (WALKIE:XXXX) or path to QR image:",
                size_hint_y=None, height=dp(36), font_size='13sp'
            ))
            qr_in = TextInput(
                hint_text="WALKIE:K7M2 or /path/to/qr.png",
                multiline=False, size_hint_y=None, height=dp(44), font_size='14sp'
            )
            box.add_widget(qr_in)
            row = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(10))
            btn_add = Button(text="Add from QR", bold=True, background_color=(0.14, 0.52, 0.28, 1))
            btn_cancel = Button(text="Cancel", bold=True, background_color=(0.35, 0.37, 0.42, 1))

            def _submit(*a):
                val = qr_in.text.strip()
                if val and os.path.isfile(val):
                    try:
                        val = decode_qr_image_file(val)
                    except Exception:
                        val = ""
                if self._qr_popup:
                    self._qr_popup.dismiss()
                self._handle_scanned_qr(val)

            btn_add.bind(on_release=_submit)
            btn_cancel.bind(on_release=lambda *a: self._qr_popup.dismiss() if self._qr_popup else None)
            row.add_widget(btn_add)
            row.add_widget(btn_cancel)
            box.add_widget(row)
            popup = Popup(title="Add Friend via QR", content=box, size_hint=(0.90, 0.44))
            popup.bind(on_dismiss=lambda *a, p=popup: setattr(self, '_qr_popup', None) if self._qr_popup is p else None)
            self._qr_popup = popup
            popup.open()

        def _set_qr_status(self, msg):
            self.lcd_status.text = msg
            if self._friends_popup_status:
                self._friends_popup_status.text = msg

        def _stop_android_qr_scan(self):
            if getattr(self, '_qr_poll_event', None):
                self._qr_poll_event.cancel()
                self._qr_poll_event = None
            try:
                cls = self._walkie_activity_cls
                if cls is None and platform == 'android':
                    cls = autoclass('org.walkietalkie.pttwalkietalkie.WalkieActivity')
                if cls:
                    cls.cancelQrScan()
            except Exception:
                pass

        def _handle_scanned_qr(self, raw_text):
            fid, sname = parse_friend_qr(raw_text)
            if not fid:
                self._set_qr_status("Invalid Walkie QR code")
                return False
            if fid == self.fixed_id:
                self._set_qr_status("Cannot add your own Fixed ID")
                return False
            self._prompt_scanned_friend_name(fid, sname)
            return True

        def _prompt_scanned_friend_name(self, fid, suggested_name=""):
            old = self._qr_popup
            self._qr_popup = None
            if old:
                old.dismiss()

            existing = self.friends_store.get_name(fid)
            prefill = suggested_name or (existing if existing and existing != f"Friend-{fid}" else "")
            status_word = "Already in Friends list — update name?" if self.friends_store.is_friend(fid) else "New Friend Scanned!"

            box = BoxLayout(orientation='vertical', spacing=dp(10), padding=dp(14))
            box.add_widget(Label(
                text=f"{status_word}  ID: {fid}",
                size_hint_y=None, height=dp(26), font_size='15sp', bold=True, color=(0.55, 0.95, 0.65, 1)
            ))
            box.add_widget(Label(
                text="Enter name for this friend:",
                size_hint_y=None, height=dp(24), font_size='13sp', halign='left'
            ))
            name_in = TextInput(
                text=prefill, hint_text="e.g. Alex, Mom, Base",
                multiline=False, size_hint_y=None, height=dp(44), font_size='15sp'
            )
            box.add_widget(name_in)

            row_actions = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(10))
            btn_save = Button(text="Save Friend", bold=True, font_size='14sp', background_color=(0.14, 0.55, 0.30, 1))
            btn_invite = Button(text="Save & Invite", bold=True, font_size='14sp', background_color=(0.82, 0.45, 0.12, 1))

            def _commit(send_invite=False):
                fname = name_in.text.strip()
                ok, msg = self.friends_store.add_friend(fid, fname)
                cur = self._qr_popup
                self._qr_popup = None
                if cur:
                    cur.dismiss()
                if ok:
                    disp = self.friends_store.get_name(fid)
                    self._set_qr_status(f"QR saved: {disp} ({fid})")
                    self._update_friends_btn_label()
                    self._refresh_friends_rows()
                    self._request_presence()
                    if send_invite:
                        self._send_friend_invite(fid)
                else:
                    self._set_qr_status(f"QR: {msg}")

            btn_save.bind(on_release=lambda *a: _commit(False))
            btn_invite.bind(on_release=lambda *a: _commit(True))
            name_in.bind(on_text_validate=lambda *a: _commit(False))
            row_actions.add_widget(btn_save)
            row_actions.add_widget(btn_invite)
            box.add_widget(row_actions)

            btn_cancel = Button(
                text="Cancel", bold=True, size_hint_y=None, height=dp(40),
                background_color=(0.35, 0.37, 0.42, 1)
            )

            def _cancel(*a):
                cur = self._qr_popup
                self._qr_popup = None
                if cur:
                    cur.dismiss()
                self._set_qr_status("Cancelled adding scanned friend")

            btn_cancel.bind(on_release=_cancel)
            box.add_widget(btn_cancel)

            popup = Popup(title="Name Scanned Friend", content=box, size_hint=(0.90, None), height=dp(290))
            popup.bind(on_dismiss=lambda *a, p=popup: setattr(self, '_qr_popup', None) if self._qr_popup is p else None)
            self._qr_popup = popup
            popup.open()
            Clock.schedule_once(lambda dt: setattr(name_in, 'focus', True), 0.15)

        def _refresh_friends_rows(self):
            if not self._friends_list_box:
                return
            self._friends_list_box.clear_widgets()
            friends = self.friends_store.list_friends()
            if not friends:
                self._friends_list_box.add_widget(
                    Label(text="No saved friends yet. Add a 4-char ID above!", size_hint_y=None, height=dp(44))
                )
                return
            for entry in friends:
                fid = entry["id"]
                is_on = fid in self.online_friends
                tag = "[ON]" if is_on else "[OFF]"
                row = BoxLayout(size_hint_y=None, height=dp(54), spacing=dp(8))
                lbl = Label(
                    text=f"{tag} {entry['name']} ({fid})",
                    color=(0.35, 1.0, 0.45, 1) if is_on else (0.72, 0.75, 0.80, 1),
                    halign='left', valign='middle', font_size='14sp', size_hint_x=0.48
                )
                lbl.bind(size=lbl.setter('text_size'))
                b_inv = Button(
                    text="Invite", font_size='13sp', bold=True,
                    size_hint_x=0.30, background_color=(0.12, 0.40, 0.76, 1)
                )
                b_del = Button(
                    text="Del", font_size='13sp', bold=True,
                    size_hint_x=0.22, background_color=(0.64, 0.18, 0.18, 1)
                )
                b_inv.bind(on_release=lambda *a, target=fid: self._send_friend_invite(target))
                b_del.bind(on_release=lambda *a, target=fid: self._remove_friend(target))
                row.add_widget(lbl)
                row.add_widget(b_inv)
                row.add_widget(b_del)
                self._friends_list_box.add_widget(row)

        def _create_new_invite_code(self):
            code = generate_invite_code()
            if self._invite_code_input:
                self._invite_code_input.text = code
            self.enter_invite_room(code, f"Created Private Room: {code}")
            if Clipboard:
                try:
                    Clipboard.copy(code)
                except Exception:
                    pass
            if self._friends_popup_status:
                self._friends_popup_status.text = f"Joined & copied code: {code}"

        def _join_typed_invite_code(self):
            raw = self._invite_code_input.text if self._invite_code_input else ""
            code = normalize_invite_code(raw)
            if not code:
                if self._friends_popup_status:
                    self._friends_popup_status.text = "Code must be 4-12 letters/digits"
                return
            if self._invite_code_input:
                self._invite_code_input.text = code
            self.enter_invite_room(code, f"Joined Private Room: {code}")
            if self._friends_popup_status:
                self._friends_popup_status.text = f"Active Private Room: {code}"

        def _leave_from_popup(self):
            if self._invite_code_input:
                self._invite_code_input.text = ""
            self.leave_invite_room()
            if self._friends_popup_status:
                self._friends_popup_status.text = f"Switched back to Public CH {self.current_channel}"

        def _on_friend_feedback(self, msg):
            mtype = msg.get("type")
            if mtype == "friend_status":
                to_id = msg.get("to", "")
                if msg.get("ok") and msg.get("queued"):
                    status = f"Friend request queued for {to_id}"
                elif msg.get("ok"):
                    status = f"Friend request sent to {to_id}!"
                elif msg.get("reason") == "not_found":
                    status = f"User {to_id} does not exist!"
                else:
                    status = f"Invalid friend ID {to_id}"
            else:
                from_id = msg.get("from", "")
                if msg.get("accepted"):
                    nick = self._pending_friend_names.pop(from_id, "")
                    self.friends_store.add_friend(from_id, nick)
                    self._update_friends_btn_label()
                    self._refresh_friends_rows()
                    self._request_presence()
                    who = self.friends_store.display_name(from_id)
                    status = f"You and {who} are now friends!"
                else:
                    self._pending_friend_names.pop(from_id, None)
                    status = f"User {from_id} declined friend request"
            self.lcd_status.text = status
            if self._friends_popup_status:
                self._friends_popup_status.text = status

        def _show_friend_request_popup(self, from_id, seq=None):
            fid = normalize_fixed_id(from_id)
            if not fid or fid == self.fixed_id:
                return
            if self._should_notify_seq(seq):
                _send_android_notification("Friend Request", f"User {fid}: Will you be my friend?")
            box = BoxLayout(orientation='vertical', spacing=dp(12), padding=dp(12))
            box.add_widget(Label(
                text=f"User [b]{fid}[/b]\nWill you be my friend?",
                markup=True, halign='center', font_size='15sp'
            ))
            btns = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(10))
            b_yes = Button(text="YES", background_color=(0.1, 0.65, 0.25, 1), bold=True)
            b_no = Button(text="NO", background_color=(0.65, 0.18, 0.18, 1), bold=True)
            popup = Popup(title="Friend Request", content=box, size_hint=(0.86, 0.36), auto_dismiss=False)

            def _reply(accepted):
                if accepted:
                    self.friends_store.add_friend(fid, "")
                    self._update_friends_btn_label()
                    self._refresh_friends_rows()
                    self._request_presence()
                    self.lcd_status.text = f"Added friend {fid}!"
                self._send_cloud_json({
                    "type": "friend_reply",
                    "to": fid,
                    "from": self.fixed_id,
                    "accepted": accepted,
                })
                popup.dismiss()

            b_yes.bind(on_release=lambda *a: _reply(True))
            b_no.bind(on_release=lambda *a: _reply(False))
            btns.add_widget(b_yes)
            btns.add_widget(b_no)
            box.add_widget(btns)
            popup.open()

        def _add_friend_from_inputs(self, fid_in, fname_in, invite=False):
            fid = normalize_fixed_id(fid_in.text)
            if not fid:
                if self._friends_popup_status:
                    self._friends_popup_status.text = "Enter a valid 4-char ID (e.g. K7M2)"
                return
            if fid == self.fixed_id:
                if self._friends_popup_status:
                    self._friends_popup_status.text = "Cannot add your own Fixed ID"
                return
            if self.net_mode == "cloud" and not self.friends_store.is_friend(fid) and not invite:
                nick = fname_in.text.strip()
                if nick:
                    self._pending_friend_names[fid] = nick
                self._send_cloud_json({"type": "friend_request", "to": fid, "from": self.fixed_id})
                if self._friends_popup_status:
                    self._friends_popup_status.text = f"Sending friend request to {fid}..."
                return
            ok, msg = self.friends_store.add_friend(fid_in.text, fname_in.text)
            if self._friends_popup_status:
                self._friends_popup_status.text = msg
            if ok:
                self._update_friends_btn_label()
                self._refresh_friends_rows()
                self._request_presence()
                if invite and fid:
                    self._send_friend_invite(fid)
            elif invite:
                if fid and fid != self.fixed_id:
                    self._send_friend_invite(fid)

        def _remove_friend(self, fid):
            self.friends_store.remove_friend(fid)
            self.online_friends.discard(fid)
            self._update_friends_btn_label()
            self._refresh_friends_rows()
            if self.net_mode == "cloud":
                self._request_presence()

        def _send_friend_invite(self, target_id):
            fid = normalize_fixed_id(target_id)
            if not fid or fid == self.fixed_id:
                return
            prev_ch = self._wire_channel()
            code = self.active_invite_code or generate_invite_code()
            tag_text = f"@{fid} invited you to Private Room {code}!"
            if self.net_mode != "cloud":
                body = json.dumps({
                    "text": tag_text,
                    "to": fid,
                    "mentions": [fid],
                    "invite_code": code,
                    "from_invite": True,
                }).encode('utf-8')
                pkt = TEXT_HEADER + self.device_id + bytes([prev_ch]) + body
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                try:
                    for addr, p in get_broadcast_targets(BASE_PORT + prev_ch):
                        try:
                            sock.sendto(pkt, (addr, p))
                        except Exception:
                            pass
                finally:
                    sock.close()
            if not self.active_invite_code:
                self.enter_invite_room(code)
            if self._invite_code_input:
                self._invite_code_input.text = code
            sent = self._send_cloud_json({
                "type": "invite",
                "to": fid,
                "from": self.fixed_id,
                "invite_code": code,
                "channel": self._wire_channel(),
            })
            if sent:
                self._send_cloud_json({
                    "type": "chat",
                    "from": self.fixed_id,
                    "device_id": self.fixed_id,
                    "to": fid,
                    "channel": self._wire_channel(),
                    "invite_code": code,
                    "text": tag_text,
                    "mentions": [fid],
                    "from_invite": True,
                })
            self._append_chat_entry(
                format_chat_entry(
                    from_id=self.fixed_id,
                    text=tag_text,
                    to_id=fid,
                    dm=True,
                    local_id=self.fixed_id,
                    friends_store=self.friends_store,
                    mentions=[fid],
                ),
                incoming=False,
            )
            if not sent:
                note = f"LAN @TAG sent (code {code}) -> {fid}"
                self.lcd_status.text = note
                if self._friends_popup_status:
                    self._friends_popup_status.text = note

        def _show_incoming_invite_popup(self, from_id, invite_code, channel, seq=None):
            if not invite_code:
                return
            if self._invite_popup:
                self._invite_popup.dismiss()
            who = self.friends_store.display_name(from_id)
            self._append_chat_entry(
                format_chat_entry(
                    from_id=from_id,
                    text=f"Tagged you to join Private Room {invite_code}!",
                    to_id=self.fixed_id,
                    dm=False,
                    local_id=self.fixed_id,
                    friends_store=self.friends_store,
                    mentions=[self.fixed_id],
                    tag_room=invite_code,
                ),
                incoming=True,
            )
            if self._should_notify_seq(seq):
                _send_android_notification(
                    f"Invite from @{who}",
                    f"Private Room Code: {invite_code} — Tap to open Walkie-Talkie & join!",
                )
            self.lcd_status.text = f"@TAG {who} -> Room {invite_code}"
            box = BoxLayout(orientation='vertical', spacing=dp(12), padding=dp(12))
            box.add_widget(Label(
                text=f"@{who}\ntagged you to join Private Room:\n[b]{invite_code}[/b]",
                markup=True, halign='center', font_size='15sp'
            ))
            btns = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(10))
            b_acc = Button(text="ACCEPT & JOIN", background_color=(0.1, 0.65, 0.25, 1), bold=True)
            b_dec = Button(text="DECLINE", background_color=(0.65, 0.18, 0.18, 1), bold=True)

            def _reply(accepted):
                self._send_cloud_json({
                    "type": "invite_reply",
                    "to": from_id,
                    "from": self.fixed_id,
                    "accepted": accepted,
                    "invite_code": invite_code,
                })
                if self._invite_popup:
                    self._invite_popup.dismiss()
                if accepted:
                    self.enter_invite_room(invite_code, f"Joined {who}: {invite_code}")

            b_acc.bind(on_release=lambda *a: _reply(True))
            b_dec.bind(on_release=lambda *a: _reply(False))
            btns.add_widget(b_acc)
            btns.add_widget(b_dec)
            box.add_widget(btns)

            popup = Popup(title="Private Channel Invite", content=box, size_hint=(0.88, 0.40), auto_dismiss=False)
            popup.bind(on_dismiss=lambda *a: setattr(self, '_invite_popup', None))
            self._invite_popup = popup
            popup.open()

        # ─── Channel, Power, Full-Duplex Tap-Toggle PTT Controls ──────────────
        def toggle_mode(self, *args):
            self.active_invite_code = ""
            self.is_private_mode = not self.is_private_mode
            self._apply_room_change()

        def channel_up(self, *args):
            nxt = self.current_channel + 1 if self.current_channel < self.total_channels else 1
            self.switch_channel(nxt)

        def channel_down(self, *args):
            nxt = self.current_channel - 1 if self.current_channel > 1 else self.total_channels
            self.switch_channel(nxt)

        def switch_channel(self, new_channel):
            self.active_invite_code = ""
            self.current_channel = new_channel
            self._apply_room_change(f"Connected to {'Private' if self.is_private_mode else 'Public'} CH {new_channel}")

        def toggle_power(self, *args):
            self.is_powered_on = not self.is_powered_on
            wire_ch = self._wire_channel()
            if self.is_powered_on:
                if self.net_mode == "lan":
                    self._start_lan_services(wire_ch)
                    self._on_lan_presence_changed()
                elif self.net_mode == "cloud":
                    self.cloud_receiver.start(wire_ch)
                    self._update_peer_ui()
                self.reset_lcd_status(0)
                self.led_label.text = "* ON AIR"
            else:
                self.on_ptt_release()
                self._stop_lan_services()
                self.cloud_receiver.stop()
                if self.net_mode == "lan":
                    self.peer_count = 0
                    self.online_friends.clear()
                    self._update_friends_btn_label()
                    if self._friends_popup:
                        self._refresh_friends_rows()
                    if hasattr(self, "online_label"):
                        self.online_label.text = "OFFLINE"
                self.lcd_status.text = "Muted / Standby"
                self.led_label.text = "o OFF"

        def on_desktop_key_down(self, window, keycode, scancode, codepoint, modifiers):
            if keycode == 32 and not self.relay_input.focus and not self._friends_popup and not self._invite_popup and not self._chat_popup and not self._qr_popup:
                if not self._space_held:
                    self._space_held = True
                    self.toggle_ptt()
                return True
            return False

        def on_desktop_key_up(self, window, keycode, scancode):
            if keycode == 32:
                self._space_held = False
                return True
            return False

        def toggle_ptt(self):
            if not self.is_powered_on:
                return
            if self.is_transmitting:
                self.on_ptt_release()
            else:
                self.on_ptt_press()

        def on_ptt_press(self):
            if not self.is_powered_on or self.is_transmitting:
                return
            self.is_transmitting = True
            is_orange = bool(self.is_private_mode or self.active_invite_code)
            self.ptt_btn.background_color = (0.0, 0.7, 0.2, 1) if not is_orange else (0.85, 0.45, 0.0, 1)
            self.ptt_btn.text = ">> LIVE TX + RX ACTIVE <<\n[size=12sp]Talking & listening — Tap again to mute mic[/size]"

            wire_ch = self._wire_channel()
            self.lcd_status.text = f">> TX+RX LIVE: {self._current_room_label()} <<"
            if self.net_mode == "cloud":
                self.cloud_transmitter.start(wire_ch)
            else:
                self.lan_transmitter.start(wire_ch)

        def on_ptt_release(self):
            if not self.is_transmitting:
                return
            self.is_transmitting = False
            self.cloud_transmitter.stop()
            self.lan_transmitter.stop()
            self.ptt_btn.background_color = (0.14, 0.15, 0.18, 1)
            self.ptt_btn.text = "( )  TAP TO TALK & LISTEN  ( )\n[size=12sp](Tap Button or Vol-UP — Vol-DOWN controls Media)[/size]"
            self.reset_lcd_status(0)

        @mainthread
        def handle_speaker_detected(self, sender_id):
            who = self.friends_store.display_name(sender_id)
            prefix = "TX+RX" if self.is_transmitting else "RX"
            self.lcd_status.text = f"{prefix}: {who} talking!"
            if self.speaker_reset_event:
                self.speaker_reset_event.cancel()
            self.speaker_reset_event = Clock.schedule_once(self.reset_lcd_status, 1.8)

        def reset_lcd_status(self, dt):
            self.speaker_reset_event = None
            if not self.is_powered_on:
                self.lcd_status.text = "Muted / Standby"
            elif self.is_transmitting:
                self.lcd_status.text = f">> TX+RX LIVE: {self._current_room_label()} <<"
            elif self.net_mode == "cloud":
                cnt = str(self.peer_count) if self._room_count_synced else "..."
                self.lcd_status.text = f"CLOUD {self._current_room_label()} ({cnt} online)"
            elif self.is_connecting or (self.want_cloud and not self.lan_presence.is_running):
                self.lcd_status.text = "Reconnecting to cloud relay..."
            else:
                self.lcd_status.text = f"LAN {self._current_room_label()} ({self.peer_count} online)"

        def on_pause(self):
            # Release PTT and restore normal OS volume buttons while app is backgrounded
            self._app_in_foreground = False
            self._vol_pressed_keys.clear()
            self.on_ptt_release()
            self._stop_android_qr_scan()
            self._sync_bg_heartbeat(active=False)
            if self._walkie_activity_cls:
                try:
                    self._walkie_activity_cls.enableVolumeIntercept(False)
                except Exception:
                    pass
            return True

        def on_resume(self):
            self._app_in_foreground = True
            if platform == 'android':
                _configure_media_keys(intercept_vol_up=True)
                self._sync_android_media_vol_ui()
                self._start_bg_service()
            if self.net_mode == "cloud":
                self._sync_bg_heartbeat(active=True)
                self._request_presence()
            elif self.net_mode == "lan" and self.is_powered_on and self.lan_presence.is_running:
                self.lan_presence.probe_now()
                self._on_lan_presence_changed()

        def on_stop(self):
            self._stopping = True
            self._app_in_foreground = False
            self.want_cloud = False
            self._sync_bg_heartbeat(active=False)
            self._stop_android_qr_scan()
            if self._walkie_activity_cls:
                try:
                    self._walkie_activity_cls.enableVolumeIntercept(False)
                except Exception:
                    pass
            self.lan_transmitter.stop()
            self._stop_lan_services()
            self.cloud_transmitter.stop()
            self.cloud_receiver.stop()
            if self.ws_client:
                self.ws_client.close()


if __name__ == '__main__':
    if HAS_KIVY:
        try:
            WalkieTalkieApp().run()
        except Exception:
            import traceback
            err_text = traceback.format_exc()
            print(err_text)

            class CrashReportApp(App):
                def build(self):
                    return Label(text=err_text, font_size='12sp')

            CrashReportApp().run()
    else:
        from desktop_gui import run_desktop_app
        run_desktop_app()
