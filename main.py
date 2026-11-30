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
    FriendsStore,
    normalize_fixed_id,
    normalize_invite_code,
    generate_invite_code,
    invite_code_to_channel,
    compute_wire_channel,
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
                    if keyCode in [25, 24]:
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
                                if not gate.allow_bytes(raw):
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
                            if not gate.allow_numpy(data):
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
        """Listens for LAN UDP broadcast audio packets and plays them."""
        def __init__(self, device_id, on_speaker_detected, is_rx_muted=None):
            super().__init__(device_id, on_speaker_detected, is_rx_muted=is_rx_muted)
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
                self.sock.bind(('', port))
            except Exception as e:
                print(f"Bind error on port {port}: {e}")
                return

            self._start_player()
            try:
                while self.running:
                    try:
                        packet, _ = self.sock.recvfrom(BUFFER_SIZE + 64)
                    except Exception:
                        break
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

    class WalkieTalkieApp(App):
        def build(self):
            self.title = "Retro Walkie-Talkie"
            self.friends_store = FriendsStore(app_data_dir=self.user_data_dir)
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
            self._invite_code_input = None
            self._invite_popup = None

            # Network state
            self.net_mode = "lan"
            self.relay_url = DEFAULT_RELAY_URL
            self.want_cloud = bool(self.relay_url)
            self.is_connecting = False
            self._connect_gen = 0
            self._stopping = False
            self.peer_count = 0
            self.ws_client = None

            # Full-duplex Transmitters / Receivers (always listens even while transmitting)
            self.lan_transmitter = GroupTransmitter(self.device_id, on_error=self._handle_tx_error)
            self.lan_receiver = GroupReceiver(self.device_id, self.handle_speaker_detected)
            self.lan_receiver.set_volume(self.volume_steps[self.vol_index])

            self.cloud_transmitter = CloudTransmitter(
                self.device_id, lambda: self.ws_client, on_error=self._handle_tx_error
            )
            self.cloud_receiver = CloudReceiver(self.device_id, self.handle_speaker_detected)
            self.cloud_receiver.set_volume(self.volume_steps[self.vol_index])

            # Android Runtime Permissions and Hardware Interceptions
            self._walkie_activity_cls = None
            self._vol_pressed_keys = set()
            if platform == 'android':
                try:
                    from android.permissions import request_permissions, Permission
                    request_permissions([
                        Permission.RECORD_AUDIO,
                        Permission.INTERNET,
                        Permission.ACCESS_NETWORK_STATE,
                        'android.permission.CHANGE_WIFI_MULTICAST_STATE',
                        'android.permission.ACCESS_WIFI_STATE'
                    ])
                except Exception as e:
                    print(f"Permissions request error: {e}")
                try:
                    PythonActivity = autoclass('org.kivy.android.PythonActivity')
                    Context = autoclass('android.content.Context')
                    wifi = PythonActivity.mActivity.getSystemService(Context.WIFI_SERVICE)
                    self.multicast_lock = wifi.createMulticastLock("walkie_lock")
                    self.multicast_lock.setReferenceCounted(True)
                    self.multicast_lock.acquire()
                except Exception as e:
                    print(f"MulticastLock error: {e}")

                Clock.schedule_once(lambda dt: self.attach_android_volume_listener(), 0.5)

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

            # LCD Top: Mode & REAL Battery Level
            lcd_top = BoxLayout(orientation='horizontal', size_hint_y=0.2)
            self.mode_btn = Button(
                text="[b]PUBLIC[/b]  Private", markup=True,
                font_size='13sp', color=COLOR_LCD_TEXT,
                background_color=(0, 0, 0, 0), halign='left', size_hint_x=0.6
            )
            self.mode_btn.bind(size=self.mode_btn.setter('text_size'))
            self.mode_btn.bind(on_release=self.toggle_mode)
            lcd_top.add_widget(self.mode_btn)

            self.battery_label = Label(
                text=f"BAT {get_actual_battery()}%", font_size='13sp', bold=True,
                color=COLOR_LCD_TEXT, halign='right', size_hint_x=0.4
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

            # 3b. Friends & Private Invite Room Bar
            social_bar = BoxLayout(orientation='horizontal', spacing=8, size_hint_y=0.065)
            self.friends_btn = Button(
                text="FRIENDS & INVITE (0)", font_size='12sp', bold=True,
                background_color=(0.16, 0.24, 0.36, 1), color=(1, 1, 1, 1),
                size_hint_x=0.54
            )
            self.friends_btn.bind(on_release=lambda *a: self.open_friends_popup())
            social_bar.add_widget(self.friends_btn)

            self.room_btn = Button(
                text="ROOM: PUBLIC CH", font_size='12sp', bold=True,
                background_color=(0.18, 0.20, 0.25, 1), color=(0.85, 0.95, 0.85, 1),
                size_hint_x=0.46
            )
            self.room_btn.bind(on_release=lambda *a: self._on_room_btn())
            social_bar.add_widget(self.room_btn)
            root.add_widget(social_bar)
            self._update_friends_btn_label()

            # 4. Four Round Hardware Controls (+, ▲, ▼, PWR)
            btn_row = BoxLayout(orientation='horizontal', spacing=15, size_hint_y=0.095)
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
                text="( )  TAP TO TALK & LISTEN  ( )\n[size=12sp](Tap Button or Volume Key — Stays Active Until Tapped)[/size]",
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
            Clock.schedule_interval(self.refresh_telemetry, 4.0)

            # Auto-connect to Cloud relay if configured, otherwise start LAN
            if self.want_cloud and self.relay_url:
                Clock.schedule_once(lambda dt: self._connect_cloud(self.relay_url), 0.5)
            else:
                self.lan_receiver.start(self.current_channel)
                self.lcd_status.text = f"LAN CH {self.current_channel} (Local Wi-Fi)"

            return root

        def attach_android_volume_listener(self):
            """Enable native WalkieActivity volume-key interception (zero cross-thread JNI callbacks)."""
            if platform != 'android':
                return
            try:
                WalkieActivity = autoclass('org.walkietalkie.pttwalkietalkie.WalkieActivity')
                WalkieActivity.enableVolumeIntercept(True)
                self._walkie_activity_cls = WalkieActivity
                Clock.schedule_interval(self._poll_walkie_volume_keys, 0.04)
                print("[+] WalkieActivity volume-button polling enabled!")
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
                    if action == 0 and key_code in (25, 24):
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

        def refresh_telemetry(self, dt):
            self.battery_label.text = f"BAT {get_actual_battery()}%"
            self.wifi_label.text = get_actual_wifi_bars()
            self._presence_tick = (self._presence_tick + 1) % 3
            if self._presence_tick == 0:
                self._request_presence()

        def cycle_volume(self, *args):
            self.vol_index = (self.vol_index + 1) % len(self.volume_steps)
            vol = self.volume_steps[self.vol_index]
            self.lan_receiver.set_volume(vol)
            self.cloud_receiver.set_volume(vol)
            if vol > 0:
                self.vol_btn.text = f"[b]VOL {vol}%[/b] (tap)"
                self.lcd_status.text = f"Volume set to {vol}%"
            else:
                self.vol_btn.text = "[b]MUTE[/b] (tap)"
                self.lcd_status.text = "Audio Muted"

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

            self.lcd_status.text = "Connecting to cloud relay..."
            self.net_mode_btn.text = "Connecting..."
            self.net_mode_btn.background_color = (0.55, 0.42, 0.0, 1)

            def _do_connect():
                ws = SimpleWebSocket(
                    url,
                    on_message=self._on_ws_message,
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
                    self.lan_receiver.stop()
                    wire_ch = self._wire_channel()
                    if self.is_powered_on:
                        self.cloud_receiver.start(wire_ch)
                    self._send_cloud_join()
                    self._request_presence()
                    Clock.schedule_once(lambda dt: self._update_cloud_ui(True, ""), 0)
                else:
                    err = ws.last_error or "Timed out"
                    Clock.schedule_once(lambda dt, e=err: self._update_cloud_ui(False, e), 0)

            threading.Thread(target=_do_connect, daemon=True).start()

        @mainthread
        def _update_cloud_ui(self, success, err=""):
            self.is_connecting = False
            if success:
                self.net_mode = "cloud"
                self.net_mode_btn.text = "CLOUD ON"
                self.net_mode_btn.background_color = (0.1, 0.28, 0.65, 1)
                self.reset_lcd_status(0)
            else:
                self.net_mode = "lan"
                self.peer_count = 0
                self.online_friends.clear()
                self._update_friends_btn_label()
                self.net_mode_btn.text = "LAN Mode"
                self.net_mode_btn.background_color = (0.1, 0.4, 0.15, 1)
                short_err = err[:26] if err else "No internet"
                self.lcd_status.text = f"Cloud err: {short_err}"
                if self.is_powered_on:
                    self.lan_receiver.start(self._wire_channel())
                # Keep retrying silently every 10s if cloud mode was desired (e.g. phone just got signal)
                if self.want_cloud and not self._stopping:
                    gen = self._connect_gen
                    Clock.schedule_once(lambda dt: self._retry_cloud_if_wanted(gen), 10.0)

        def _retry_cloud_if_wanted(self, gen):
            if not self._stopping and self.want_cloud and gen == self._connect_gen and self.net_mode != "cloud":
                self._connect_cloud(self.relay_url)

        def _disconnect_cloud(self, to_lan=True, status_msg=None):
            """Disconnect from cloud relay cleanly."""
            self.cloud_receiver.stop()
            if self.ws_client:
                self.ws_client.close()
                self.ws_client = None
            if to_lan:
                self.net_mode = "lan"
                self.peer_count = 0
                self.online_friends.clear()
                Clock.schedule_once(lambda dt: self._update_friends_btn_label(), 0)
                self.net_mode_btn.text = "LAN Mode"
                self.net_mode_btn.background_color = (0.1, 0.4, 0.15, 1)
                if self.is_powered_on:
                    self.lan_receiver.start(self._wire_channel())
                self.lcd_status.text = status_msg or f"LAN: {self._current_room_label()}"

        def _on_ws_message(self, data, opcode):
            """Handle incoming WebSocket messages from the relay."""
            if opcode == 0x02:
                self.cloud_receiver.handle_audio_packet(data)
            elif opcode == 0x01:
                try:
                    msg = json.loads(data.decode('utf-8'))
                    mtype = msg.get("type")
                    if mtype in ("joined", "peers"):
                        if (msg.get("channel") == self._wire_channel()
                                and msg.get("invite_code", "") == self.active_invite_code):
                            count = msg.get("peers", msg.get("count", 1))
                            Clock.schedule_once(lambda dt, c=count: self._set_peer_count(c), 0)
                    elif mtype == "presence":
                        online = set(msg.get("online") or [])
                        Clock.schedule_once(lambda dt, o=online: self._on_presence_update(o), 0)
                    elif mtype == "invite_incoming":
                        fid = msg.get("from", "")
                        code = msg.get("invite_code", "")
                        ch = msg.get("channel", 0)
                        Clock.schedule_once(
                            lambda dt, f=fid, c=code, w=ch: self._show_incoming_invite_popup(f, c, w), 0
                        )
                    elif mtype in ("invite_status", "invite_reply"):
                        Clock.schedule_once(lambda dt, m=msg: self._on_invite_feedback(m), 0)
                    elif mtype == "info":
                        txt = msg.get("message", "")
                        Clock.schedule_once(lambda dt, t=txt: setattr(self.lcd_status, 'text', t), 0)
                except Exception:
                    pass

        @mainthread
        def _set_peer_count(self, count):
            self.peer_count = count
            if self.net_mode == "cloud" and not self.is_transmitting:
                self.reset_lcd_status(0)

        @mainthread
        def _on_ws_close(self, gen):
            if self._stopping or gen != self._connect_gen:
                return
            if not self.want_cloud:
                return
            self.net_mode = "lan"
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
            }
            if self.active_invite_code:
                payload["invite_code"] = self.active_invite_code
            return self._send_cloud_json(payload)

        def _request_presence(self):
            ids = self.friends_store.friend_ids()
            if ids and self.net_mode == "cloud":
                self._send_cloud_json({"type": "presence", "ids": ids})

        def _update_friends_btn_label(self):
            total = len(self.friends_store.list_friends())
            online = len(self.online_friends)
            if total and self.net_mode == "cloud":
                self.friends_btn.text = f"FRIENDS ({online}/{total} ON)"
            else:
                self.friends_btn.text = f"FRIENDS & INVITE ({total})"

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
            self.online_friends = online_ids
            self._update_friends_btn_label()
            if self._friends_popup:
                self._refresh_friends_rows()

        def _on_invite_feedback(self, msg):
            mtype = msg.get("type")
            if mtype == "invite_status":
                who = self.friends_store.display_name(msg.get("to", ""))
                code = msg.get("invite_code", "")
                if msg.get("ok"):
                    status = f"Invited {who} -> Room {code}"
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
                    self.lan_receiver.start(wire_ch)
            elif self.net_mode == "cloud":
                self.cloud_receiver.channel = wire_ch
                self.cloud_receiver.flush()
                if self.is_powered_on and not self.cloud_receiver.running:
                    self.cloud_receiver.start(wire_ch)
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
                self.room_btn.text = f"EXIT INV: {self.active_invite_code}"
            elif self.is_private_mode:
                self.mode_btn.text = "Public  [b]PRIVATE[/b]"
                self.channel_title.text = f"PVT CH {self.current_channel} / {self.total_channels}"
                self.hashtag_label.text = "#MyFamily (Isolated)"
                self.room_btn.text = "ROOM: PRIVATE"
            else:
                self.mode_btn.text = "[b]PUBLIC[/b]  Private"
                self.channel_title.text = f"CH {self.current_channel} / {self.total_channels}"
                self.hashtag_label.text = "#MainSquad"
                self.room_btn.text = "ROOM: PUBLIC CH"
            if status_msg:
                self.lcd_status.text = status_msg
            else:
                self.reset_lcd_status(0)

        def open_friends_popup(self):
            if self._friends_popup:
                self._request_presence()
                self._refresh_friends_rows()
                return
            box = BoxLayout(orientation='vertical', spacing=8, padding=8)

            id_row = BoxLayout(size_hint_y=None, height=40, spacing=6)
            id_row.add_widget(Label(text=f"My Fixed ID: [b]{self.fixed_id}[/b]", markup=True, font_size='14sp'))
            btn_copy = Button(text="Copy ID", size_hint_x=0.35, background_color=(0.15, 0.35, 0.55, 1))
            btn_copy.bind(on_release=lambda *a: self.copy_fixed_id())
            id_row.add_widget(btn_copy)
            box.add_widget(id_row)

            code_row = BoxLayout(size_hint_y=None, height=42, spacing=6)
            self._invite_code_input = TextInput(
                text=self.active_invite_code, hint_text="Invite Code", multiline=False, font_size='13sp'
            )
            code_row.add_widget(self._invite_code_input)
            btn_new = Button(text="New", size_hint_x=0.22, background_color=(0.65, 0.38, 0.05, 1))
            btn_join = Button(text="Join", size_hint_x=0.22, background_color=(0.1, 0.5, 0.2, 1))
            btn_pub = Button(text="Public", size_hint_x=0.22, background_color=(0.25, 0.28, 0.35, 1))
            btn_new.bind(on_release=lambda *a: self._create_new_invite_code())
            btn_join.bind(on_release=lambda *a: self._join_typed_invite_code())
            btn_pub.bind(on_release=lambda *a: self._leave_from_popup())
            code_row.add_widget(btn_new)
            code_row.add_widget(btn_join)
            code_row.add_widget(btn_pub)
            box.add_widget(code_row)

            add_row = BoxLayout(size_hint_y=None, height=42, spacing=6)
            fid_in = TextInput(hint_text="Friend ID (4ch)", multiline=False, size_hint_x=0.36, font_size='13sp')
            fname_in = TextInput(hint_text="Name (opt)", multiline=False, size_hint_x=0.34, font_size='13sp')
            btn_save = Button(text="+Add", size_hint_x=0.15, background_color=(0.15, 0.45, 0.25, 1))
            btn_inv = Button(text="Invite", size_hint_x=0.15, background_color=(0.1, 0.35, 0.7, 1))
            btn_save.bind(on_release=lambda *a: self._add_friend_from_inputs(fid_in, fname_in, invite=False))
            btn_inv.bind(on_release=lambda *a: self._add_friend_from_inputs(fid_in, fname_in, invite=True))
            add_row.add_widget(fid_in)
            add_row.add_widget(fname_in)
            add_row.add_widget(btn_save)
            add_row.add_widget(btn_inv)
            box.add_widget(add_row)

            scroll = ScrollView(size_hint_y=1.0)
            self._friends_list_box = BoxLayout(orientation='vertical', spacing=6, size_hint_y=None)
            self._friends_list_box.bind(minimum_height=self._friends_list_box.setter('height'))
            scroll.add_widget(self._friends_list_box)
            box.add_widget(scroll)

            self._friends_popup_status = Label(
                text="Invite a friend ID to talk privately", size_hint_y=None, height=28, font_size='12sp'
            )
            box.add_widget(self._friends_popup_status)

            btn_close = Button(text="Close", size_hint_y=None, height=42, background_color=(0.3, 0.32, 0.38, 1))
            box.add_widget(btn_close)

            popup = Popup(title="Friends & Private Invites", content=box, size_hint=(0.94, 0.88))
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
            self._invite_code_input = None

        def _refresh_friends_rows(self):
            if not self._friends_list_box:
                return
            self._friends_list_box.clear_widgets()
            friends = self.friends_store.list_friends()
            if not friends:
                self._friends_list_box.add_widget(
                    Label(text="No saved friends yet. Add a 4-char ID above!", size_hint_y=None, height=40)
                )
                return
            for entry in friends:
                fid = entry["id"]
                is_on = fid in self.online_friends
                tag = "[ON]" if is_on else "[OFF]"
                row = BoxLayout(size_hint_y=None, height=42, spacing=6)
                lbl = Label(
                    text=f"{tag} {entry['name']} ({fid})",
                    color=(0.35, 1.0, 0.45, 1) if is_on else (0.7, 0.72, 0.76, 1),
                    halign='left', font_size='13sp', size_hint_x=0.58
                )
                lbl.bind(size=lbl.setter('text_size'))
                b_inv = Button(text="Invite", size_hint_x=0.24, background_color=(0.12, 0.38, 0.72, 1))
                b_del = Button(text="Del", size_hint_x=0.18, background_color=(0.6, 0.18, 0.18, 1))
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

        def _add_friend_from_inputs(self, fid_in, fname_in, invite=False):
            ok, msg = self.friends_store.add_friend(fid_in.text, fname_in.text)
            if self._friends_popup_status:
                self._friends_popup_status.text = msg
            if ok:
                fid = normalize_fixed_id(fid_in.text)
                self._update_friends_btn_label()
                self._refresh_friends_rows()
                self._request_presence()
                if invite and fid:
                    self._send_friend_invite(fid)
            elif invite:
                fid = normalize_fixed_id(fid_in.text)
                if fid and fid != self.fixed_id:
                    self._send_friend_invite(fid)

        def _remove_friend(self, fid):
            self.friends_store.remove_friend(fid)
            self._update_friends_btn_label()
            self._refresh_friends_rows()

        def _send_friend_invite(self, target_id):
            fid = normalize_fixed_id(target_id)
            if not fid or fid == self.fixed_id:
                return
            code = self.active_invite_code or generate_invite_code()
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
            if not sent:
                note = f"LAN mode: share code {code} with {fid}"
                self.lcd_status.text = note
                if self._friends_popup_status:
                    self._friends_popup_status.text = note

        def _show_incoming_invite_popup(self, from_id, invite_code, channel):
            if not invite_code:
                return
            if self._invite_popup:
                self._invite_popup.dismiss()
            who = self.friends_store.display_name(from_id)
            box = BoxLayout(orientation='vertical', spacing=10, padding=10)
            box.add_widget(Label(
                text=f"{who}\ninvites you to Private Room:\n[b]{invite_code}[/b]",
                markup=True, halign='center', font_size='15sp'
            ))
            btns = BoxLayout(size_hint_y=None, height=46, spacing=10)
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
                    self.lan_receiver.start(wire_ch)
                elif self.net_mode == "cloud":
                    self.cloud_receiver.start(wire_ch)
                self.reset_lcd_status(0)
                self.led_label.text = "* ON AIR"
            else:
                self.on_ptt_release()
                self.lan_receiver.stop()
                self.cloud_receiver.stop()
                self.lcd_status.text = "Muted / Standby"
                self.led_label.text = "o OFF"

        def on_desktop_key_down(self, window, keycode, scancode, codepoint, modifiers):
            if keycode == 32 and not self.relay_input.focus and not self._friends_popup and not self._invite_popup:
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
            self.ptt_btn.text = "( )  TAP TO TALK & LISTEN  ( )\n[size=12sp](Tap Button or Volume Key — Stays Active Until Tapped)[/size]"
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
            if not self.is_powered_on:
                self.lcd_status.text = "Muted / Standby"
            elif self.is_transmitting:
                self.lcd_status.text = f">> TX+RX LIVE: {self._current_room_label()} <<"
            elif self.net_mode == "cloud":
                self.lcd_status.text = f"CLOUD {self._current_room_label()} ({self.peer_count} online)"
            else:
                self.lcd_status.text = f"LAN {self._current_room_label()} (Local Wi-Fi)"

        def on_pause(self):
            # Release PTT and restore normal OS volume buttons while app is backgrounded
            self._vol_pressed_keys.clear()
            self.on_ptt_release()
            if self._walkie_activity_cls:
                try:
                    self._walkie_activity_cls.enableVolumeIntercept(False)
                except Exception:
                    pass
            return True

        def on_resume(self):
            if self._walkie_activity_cls:
                try:
                    self._walkie_activity_cls.enableVolumeIntercept(True)
                except Exception:
                    pass

        def on_stop(self):
            self._stopping = True
            self.want_cloud = False
            if self._walkie_activity_cls:
                try:
                    self._walkie_activity_cls.enableVolumeIntercept(False)
                except Exception:
                    pass
            self.lan_transmitter.stop()
            self.lan_receiver.stop()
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
