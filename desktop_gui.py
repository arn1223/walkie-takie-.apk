"""
Retro Walkie-Talkie Desktop GUI (Tkinter + sounddevice + numpy)
Used automatically when running main.py on Windows/Mac/Linux without Kivy,
or launched directly via `python desktop_gui.py`.
"""
import json
import os
import queue
import socket
import threading
import time
import sys
import tkinter as tk
from tkinter import filedialog, font as tkfont
import numpy as np
import sounddevice as sd
try:
    import winsound
except ImportError:
    winsound = None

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
from walkie_qr import (
    encode_qr_matrix,
    format_friend_qr,
    parse_friend_qr,
    save_qr_png,
    decode_qr_image_file,
)

COLOR_BG = "#121317"
COLOR_BTN_DARK = "#2B2E38"
COLOR_LCD_GREEN = "#14E647"
COLOR_LCD_ORANGE = "#FF940D"
COLOR_LCD_OFF = "#2D362E"
COLOR_LCD_TEXT = "#0D1F0D"


class DesktopWalkieGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Retro Walkie-Talkie (PC)")
        self.root.geometry("740x650")
        self.root.minsize(640, 560)
        self.root.configure(bg=COLOR_BG)

        self.friends_store = FriendsStore()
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
        self.volume_factor = 1.0

        self.net_mode = "lan"
        self.want_cloud = bool(DEFAULT_RELAY_URL)
        self.relay_url = DEFAULT_RELAY_URL
        self.ws_client = None
        self.is_connecting = False
        self._closing = False
        self._connect_gen = 0
        self.session_id = os.urandom(6).hex()
        self.peer_count = 0
        self._room_count_synced = False

        self.is_transmitting = False
        self._space_held = False
        self._presence_ticks = 0
        self._friends_win = None
        self._friends_rows_frame = None
        self._friends_status_lbl = None
        self._pending_friend_names = {}
        self._code_var = None
        self._invite_win = None
        self._qr_win = None
        self._qr_cam_cap = None
        self._qr_cam_after_id = None
        self.chat_history = []
        self.chat_unread = 0
        self.chat_target_id = ""
        self._tag_cycle_idx = 0
        self._tx_lock = threading.Lock()
        self._out_stream = None
        self._out_lock = threading.Lock()
        self._rx_queue = AudioPlaybackQueue(
            max_packets=6,
            on_packet=lambda pkt: self._play_pcm(pkt[9:], pkt[4:8].decode('ascii', errors='ignore')),
        )
        self._rx_queue.start()
        self._lan_sock = None
        self._lan_running = False
        self._speaker_reset_after = None
        self._last_rx_ts = 0.0
        self._ui_queue = queue.Queue()
        self.lan_presence = LanPresenceService(
            self.device_id,
            self.fixed_id,
            on_change=lambda: self._post_ui(self._on_lan_presence_changed),
        )

        self._build_ui()
        self._bind_keys()
        self._poll_ui_queue()

        # Open output audio stream safely
        self._init_output_stream()

        # Start network mode
        if self.want_cloud and self.relay_url:
            self.root.after(200, lambda: self._start_cloud_connect(self.relay_url))
        else:
            self._start_lan_receiver()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._tray_icon = None
        if sys.platform == "win32":
            self._start_tray()

    def _start_tray(self):
        """Keep the Windows radio connected after its window is hidden."""
        try:
            import pystray
            from PIL import Image, ImageDraw
        except ImportError as exc:
            print(f"[Tray] Background tray unavailable: {exc}")
            return

        image = Image.new("RGBA", (64, 64), (18, 19, 23, 255))
        draw = ImageDraw.Draw(image)
        draw.ellipse((9, 9, 55, 55), fill=(20, 230, 71, 255))
        draw.ellipse((19, 19, 45, 45), fill=(18, 19, 23, 255))
        menu = pystray.Menu(
            pystray.MenuItem(
                "Show Walkie-Talkie",
                lambda icon, item: self.root.after(0, self._show_window),
                default=True,
            ),
            pystray.MenuItem(
                "Start voice transmission",
                lambda icon, item: self.root.after(0, self.on_ptt_press),
                enabled=lambda item: not self.is_transmitting and self.is_powered_on,
            ),
            pystray.MenuItem(
                "Stop voice transmission",
                lambda icon, item: self.root.after(0, self.on_ptt_release),
                enabled=lambda item: self.is_transmitting,
            ),
            pystray.MenuItem(
                "Exit",
                lambda icon, item: self.root.after(0, self._on_close),
            ),
        )
        self._tray_icon = pystray.Icon("RetroWalkieTalkie", image, "Retro Walkie-Talkie", menu)
        self._tray_icon.run_detached()
        self.root.protocol("WM_DELETE_WINDOW", self._hide_to_tray)

    def _hide_to_tray(self):
        if self._tray_icon:
            self.root.withdraw()
        else:
            self._on_close()

    def _show_window(self):
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def _build_ui(self):
        main_wrap = tk.Frame(self.root, bg=COLOR_BG)
        main_wrap.pack(fill=tk.BOTH, expand=True)

        radio_pane = tk.Frame(main_wrap, bg=COLOR_BG, width=395)
        radio_pane.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        chat_pane = tk.Frame(main_wrap, bg="#171920", width=330)
        chat_pane.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True, padx=(0, 12), pady=12)

        pad = 14
        # Top Status Header
        top = tk.Frame(radio_pane, bg=COLOR_BG)
        top.pack(fill=tk.X, padx=pad, pady=(12, 6))

        self.led_label = tk.Label(
            top, text="* ON AIR", fg=COLOR_LCD_GREEN, bg=COLOR_BG,
            font=("Consolas", 11, "bold"), anchor="w"
        )
        self.led_label.pack(side=tk.LEFT)

        id_txt = f"ID: {self.fixed_id} [COPY] | {get_my_ip()}"
        tk.Button(
            top, text=id_txt, fg="#BEE6C4", bg="#1C1F26",
            activebackground="#2C313C", bd=0, padx=6, pady=2,
            font=("Consolas", 10, "bold"), cursor="hand2", command=self.copy_fixed_id
        ).pack(side=tk.RIGHT)

        # Backlit LCD Screen
        self.lcd_frame = tk.Frame(radio_pane, bg=COLOR_LCD_GREEN, bd=0, padx=14, pady=12)
        self.lcd_frame.pack(fill=tk.BOTH, expand=True, padx=pad, pady=6)

        lcd_top = tk.Frame(self.lcd_frame, bg=COLOR_LCD_GREEN)
        lcd_top.pack(fill=tk.X)

        self.mode_btn = tk.Button(
            lcd_top, text="[PUBLIC]  Private", fg=COLOR_LCD_TEXT, bg=COLOR_LCD_GREEN,
            activebackground=COLOR_LCD_GREEN, bd=0, relief=tk.FLAT,
            font=("Consolas", 11, "bold"), cursor="hand2", command=self.toggle_mode
        )
        self.mode_btn.pack(side=tk.LEFT)

        self.net_badge = tk.Label(
            lcd_top, text="ONLINE: --", fg=COLOR_LCD_TEXT, bg=COLOR_LCD_GREEN,
            font=("Consolas", 10, "bold")
        )
        self.net_badge.pack(side=tk.RIGHT)

        self.channel_title = tk.Label(
            self.lcd_frame, text="CH 1 / 6", fg=COLOR_LCD_TEXT, bg=COLOR_LCD_GREEN,
            font=("Consolas", 14, "bold"), anchor="w"
        )
        self.channel_title.pack(fill=tk.X, pady=(10, 2))

        self.hashtag_label = tk.Label(
            self.lcd_frame, text="#MainSquad", fg=COLOR_LCD_TEXT, bg=COLOR_LCD_GREEN,
            font=("Consolas", 22, "bold"), anchor="w"
        )
        self.hashtag_label.pack(fill=tk.X, pady=(0, 8))

        self.lcd_status = tk.Label(
            self.lcd_frame, text="Starting up...", fg=COLOR_LCD_TEXT, bg=COLOR_LCD_GREEN,
            font=("Consolas", 11), anchor="w", justify=tk.LEFT, wraplength=340
        )
        self.lcd_status.pack(fill=tk.X, pady=(4, 10))

        lcd_bottom = tk.Frame(self.lcd_frame, bg=COLOR_LCD_GREEN)
        lcd_bottom.pack(fill=tk.X, side=tk.BOTTOM)

        self.vol_btn = tk.Button(
            lcd_bottom, text="VOL: 100% (tap)", fg=COLOR_LCD_TEXT, bg="#10BE3B",
            activebackground="#0EA532", bd=0, padx=8, pady=3,
            font=("Consolas", 10, "bold"), cursor="hand2", command=self.cycle_volume
        )
        self.vol_btn.pack(side=tk.LEFT)

        self.signal_label = tk.Label(
            lcd_bottom, text="LINK: INIT", fg=COLOR_LCD_TEXT, bg=COLOR_LCD_GREEN,
            font=("Consolas", 10, "bold")
        )
        self.signal_label.pack(side=tk.RIGHT)

        # Network Mode Bar
        net_bar = tk.Frame(radio_pane, bg=COLOR_BG)
        net_bar.pack(fill=tk.X, padx=pad, pady=6)

        self.net_mode_btn = tk.Button(
            net_bar, text="LAN Mode", fg="#FFFFFF", bg="#1A6628",
            bd=0, padx=10, pady=6, font=("Consolas", 10, "bold"),
            cursor="hand2", width=13, command=self.toggle_net_mode
        )
        self.net_mode_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.relay_var = tk.StringVar(value=self.relay_url)
        self.relay_entry = tk.Entry(
            net_bar, textvariable=self.relay_var, fg="#CCFFCC", bg="#1F2026",
            insertbackground="#00FF00", bd=0, font=("Consolas", 9)
        )
        self.relay_entry.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, ipady=6)

        # Friends & Private Invite Room Bar
        social_bar = tk.Frame(radio_pane, bg=COLOR_BG)
        social_bar.pack(fill=tk.X, padx=pad, pady=(0, 6))

        self.friends_btn = tk.Button(
            social_bar, text="FRIENDS (0)", fg="#FFFFFF", bg="#263D5C",
            bd=0, padx=8, pady=6, font=("Consolas", 10, "bold"),
            cursor="hand2", command=self.open_friends_window
        )
        self.friends_btn.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 5))

        self.chat_badge_btn = tk.Button(
            social_bar, text="CHAT (0)", fg="#FFFFFF", bg="#214D4A",
            bd=0, padx=8, pady=6, font=("Consolas", 10, "bold"),
            cursor="hand2", command=self.focus_chat_box
        )
        self.chat_badge_btn.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 5))

        self.room_btn = tk.Button(
            social_bar, text="ROOM: PUBLIC", fg="#D9F5DC", bg="#2B2E38",
            bd=0, padx=8, pady=6, font=("Consolas", 10, "bold"),
            cursor="hand2", command=self._on_room_btn
        )
        self.room_btn.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self._update_friends_btn_label()

        # Four Hardware Control Buttons (+, UP, DOWN, PWR)
        btn_row = tk.Frame(radio_pane, bg=COLOR_BG)
        btn_row.pack(fill=tk.X, padx=pad, pady=8)

        for txt, cmd in [("+", self.toggle_mode), ("▲", self.channel_up),
                         ("▼", self.channel_down), ("PWR", self.toggle_power)]:
            b = tk.Button(
                btn_row, text=txt, fg="#FFFFFF", bg=COLOR_BTN_DARK,
                activebackground="#3E4252", activeforeground="#FFFFFF",
                bd=0, pady=12, font=("Consolas", 13, "bold"), cursor="hand2",
                command=cmd
            )
            b.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=5)

        # Large PTT Button (Tap-to-Toggle Full-Duplex)
        self.ptt_btn = tk.Button(
            radio_pane,
            text="( )  TAP TO TALK & LISTEN  ( )\n[Tap Spacebar or Click — Stays Active Until Tapped]",
            fg="#EAEAEA", bg="#23252D",
            activebackground="#00B33C", activeforeground="#FFFFFF",
            bd=2, highlightbackground=COLOR_LCD_GREEN, pady=14,
            font=("Consolas", 11, "bold"), cursor="hand2"
        )
        self.ptt_btn.pack(fill=tk.X, padx=pad, pady=(6, 10))
        self.ptt_btn.bind("<ButtonPress-1>", lambda e: self.toggle_ptt())

        # Speaker Grille Canvas
        grille = tk.Canvas(radio_pane, height=34, bg=COLOR_BG, highlightthickness=0)
        grille.pack(fill=tk.X, padx=pad + 20, pady=(0, 10))
        for i in range(4):
            y = 4 + i * 8
            grille.create_rectangle(10, y, 330, y + 3, fill="#08080A", outline="")

        # Right Pane: Live Chat & @Tag Messaging
        chat_hdr = tk.Frame(chat_pane, bg="#20232C", padx=8, pady=6)
        chat_hdr.pack(fill=tk.X)
        tk.Label(
            chat_hdr, text="CHAT & @TAG", fg="#7CF096", bg="#20232C",
            font=("Consolas", 10, "bold")
        ).pack(side=tk.LEFT)
        self.chat_target_btn = tk.Button(
            chat_hdr, text="To: PUB CH 1", fg="#FFFFFF", bg="#284A70",
            bd=0, padx=8, pady=3, font=("Consolas", 9, "bold"),
            cursor="hand2", command=self._cycle_chat_target
        )
        self.chat_target_btn.pack(side=tk.RIGHT)

        chat_body = tk.Frame(chat_pane, bg="#14161C")
        chat_body.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        chat_sb = tk.Scrollbar(chat_body)
        chat_sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.chat_text_widget = tk.Text(
            chat_body, bg="#14161C", fg="#EAEAEA", bd=0, wrap=tk.WORD,
            font=("Consolas", 9), state=tk.DISABLED, yscrollcommand=chat_sb.set,
            padx=6, pady=6
        )
        self.chat_text_widget.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        chat_sb.config(command=self.chat_text_widget.yview)
        self.chat_text_widget.configure(bg="#0B141A", padx=8, pady=6)
        self.chat_text_widget.tag_configure(
            "me_room", foreground="#E9EDEF", background="#005C4B",
            justify="right", lmargin1=70, lmargin2=70, rmargin=8, spacing1=4, spacing3=4
        )
        self.chat_text_widget.tag_configure(
            "me_dm", foreground="#D9FDD3", background="#005C4B",
            justify="right", lmargin1=70, lmargin2=70, rmargin=8, spacing1=4, spacing3=4
        )
        self.chat_text_widget.tag_configure(
            "peer_room", foreground="#E9EDEF", background="#202C33",
            justify="left", lmargin1=8, lmargin2=8, rmargin=70, spacing1=4, spacing3=4
        )
        self.chat_text_widget.tag_configure(
            "peer_dm", foreground="#A5D8FF", background="#202C33",
            justify="left", lmargin1=8, lmargin2=8, rmargin=70, spacing1=4, spacing3=4
        )
        self.chat_text_widget.tag_configure(
            "tag", foreground="#FFD166", background="#3B2A14",
            font=("Consolas", 9, "bold"), justify="left",
            lmargin1=8, lmargin2=8, rmargin=70, spacing1=4, spacing3=4
        )

        chat_foot = tk.Frame(chat_pane, bg="#171920")
        chat_foot.pack(fill=tk.X, padx=6, pady=(0, 8))
        self.chat_var = tk.StringVar()
        self.chat_entry = tk.Entry(
            chat_foot, textvariable=self.chat_var, fg="#FFFFFF", bg="#242731",
            insertbackground="#00FF00", bd=0, font=("Consolas", 10)
        )
        self.chat_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(0, 4))
        self.chat_entry.bind("<Return>", lambda e: self.send_chat_message())

        tk.Button(
            chat_foot, text="@Tag", fg="#FFFFFF", bg="#9E5B08",
            bd=0, padx=7, pady=6, font=("Consolas", 9, "bold"),
            cursor="hand2", command=self._insert_tag_into_chat
        ).pack(side=tk.LEFT, padx=(0, 4))
        tk.Button(
            chat_foot, text="Send", fg="#FFFFFF", bg="#19873E",
            bd=0, padx=10, pady=6, font=("Consolas", 9, "bold"),
            cursor="hand2", command=self.send_chat_message
        ).pack(side=tk.LEFT)

    def _bind_keys(self):
        def on_space_press(event):
            if isinstance(self.root.focus_get(), tk.Entry) or (self._qr_win and self._qr_win.winfo_exists()):
                return
            if not self._space_held:
                self._space_held = True
                self.toggle_ptt()

        def on_space_release(event):
            self._space_held = False

        self.root.bind("<KeyPress-space>", on_space_press)
        self.root.bind("<KeyRelease-space>", on_space_release)

    def _set_lcd_bg(self, color):
        for w in (self.lcd_frame, self.mode_btn, self.net_badge,
                  self.channel_title, self.hashtag_label, self.lcd_status,
                  self.signal_label):
            w.configure(bg=color)
        for child in self.lcd_frame.winfo_children():
            if isinstance(child, tk.Frame):
                child.configure(bg=color)
        vol_bg = "#D97B08" if color == COLOR_LCD_ORANGE else "#10BE3B"
        self.vol_btn.configure(bg=vol_bg)

    def _init_output_stream(self):
        try:
            with self._out_lock:
                if self._out_stream is not None:
                    try:
                        self._out_stream.stop()
                        self._out_stream.close()
                    except Exception:
                        pass
                self._out_stream = sd.OutputStream(
                    samplerate=SAMPLE_RATE, channels=1, dtype='int16', blocksize=0
                )
                self._out_stream.start()
        except Exception as e:
            print(f"[Audio] Output stream error: {e}")
            self._out_stream = None

    def _post_ui(self, fn):
        """Thread-safe queue post for Tkinter UI updates from background threads."""
        if not self._closing:
            self._ui_queue.put(fn)

    def _poll_ui_queue(self):
        """Drain queued UI updates on the Tkinter main thread."""
        if self._closing:
            return
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as e:
                print(f"[UI] Callback error: {e}")
        self._presence_ticks = (self._presence_ticks + 1) % 150
        if self._presence_ticks == 0 and self.net_mode == "cloud":
            self._request_presence()
        if not self._closing:
            self.root.after(40, self._poll_ui_queue)

    def _play_pcm(self, raw_audio, sender_id):
        if not self.is_powered_on or self.volume_factor <= 0.01:
            return
        usable = len(raw_audio) - (len(raw_audio) % 2)
        if usable <= 0:
            return
        self._last_rx_ts = time.monotonic()
        self._post_ui(lambda sid=sender_id: self._show_speaker(sid))
        audio_data = np.frombuffer(raw_audio[:usable], dtype=np.int16)
        gain = self.volume_factor * RX_GAIN
        boosted = np.clip(audio_data.astype(np.float32) * gain, -32768, 32767).astype(np.int16)
        with self._out_lock:
            if self._out_stream:
                try:
                    self._out_stream.write(boosted)
                except Exception as e:
                    print(f"[Audio] Playback error: {e}")

    def _show_speaker(self, sender_id):
        who = self.friends_store.display_name(sender_id)
        prefix = "TX+RX" if self.is_transmitting else "RX"
        self.lcd_status.configure(text=f"{prefix}: {who} talking!")
        if self._speaker_reset_after:
            self.root.after_cancel(self._speaker_reset_after)
        self._speaker_reset_after = self.root.after(1800, self._on_speaker_timeout)

    def _on_speaker_timeout(self):
        self._speaker_reset_after = None
        self._reset_status_idle()

    def _reset_status_idle(self):
        if not self.is_powered_on:
            self.lcd_status.configure(text="Muted / Standby")
        elif self.is_transmitting:
            self.lcd_status.configure(text=f">> TX+RX LIVE: {self._current_room_label()} <<")
        elif self.net_mode == "cloud":
            cnt = str(self.peer_count) if self._room_count_synced else "..."
            self.lcd_status.configure(
                text=f"CLOUD {self._current_room_label()} ({cnt} online)"
            )
        elif self.want_cloud:
            self.lcd_status.configure(text="Reconnecting to cloud relay...")
        else:
            self.lcd_status.configure(
                text=f"LAN {self._current_room_label()} ({self.peer_count} online)"
            )

    # ─── Cloud Relay Logic ───────────────────────────────────────────────────
    def toggle_net_mode(self):
        if self.is_connecting:
            # Cancel ongoing connect and drop to LAN
            self.want_cloud = False
            self._connect_gen += 1
            self.is_connecting = False
            self._switch_to_lan("Cancelled cloud connect -> LAN Mode")
            return

        if self.net_mode == "lan":
            url = normalize_relay_url(self.relay_var.get())
            if not url:
                self.lcd_status.configure(text="Enter relay URL first!")
                return
            self.want_cloud = True
            self._start_cloud_connect(url)
        else:
            self.want_cloud = False
            self._connect_gen += 1
            self._disconnect_cloud(to_lan=True)

    def _start_cloud_connect(self, url):
        if self.is_connecting:
            return
        self.is_connecting = True
        self._connect_gen += 1
        gen = self._connect_gen
        self.peer_count = 0
        self._room_count_synced = False
        self.relay_url = normalize_relay_url(url)
        self.relay_var.set(self.relay_url)

        self.net_badge.configure(text="ONLINE: --")
        self.net_mode_btn.configure(text="Connecting...", bg="#8A6D00")
        self.signal_label.configure(text="LINK: WAKING...")
        self.lcd_status.configure(text="Connecting to cloud relay...")

        def worker():
            ws = SimpleWebSocket(
                self.relay_url,
                on_message=lambda data, op: self._on_ws_message(data, op, gen),
                on_close=lambda: self._post_ui(lambda: self._on_ws_drop(gen)),
            )
            ok = ws.connect_with_retry(
                max_wait_seconds=65,
                stop_check=lambda: self._closing or gen != self._connect_gen or not self.want_cloud,
                on_status=lambda msg: self._post_ui(lambda m=msg: self.lcd_status.configure(text=m)),
            )
            if self._closing or gen != self._connect_gen or not self.want_cloud:
                ws.close()
                return
            if ok:
                self.ws_client = ws
                self._stop_lan_receiver()
                self._send_cloud_join()
                self._post_ui(lambda g=gen: self._on_cloud_connected(g))
            else:
                err = ws.last_error or "Timeout"
                self._post_ui(lambda e=err: self._on_cloud_failed(e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_cloud_connected(self, gen=None):
        if gen is not None and (gen != self._connect_gen or not self.want_cloud):
            return
        self.is_connecting = False
        self.net_mode = "cloud"
        self.net_mode_btn.configure(text="CLOUD", bg="#1A45A0")
        self.signal_label.configure(text="LINK: CLOUD OK")
        self._request_presence()
        self._update_friends_btn_label()
        self._update_peer_ui()

    def _on_cloud_failed(self, err):
        self.is_connecting = False
        self.want_cloud = False
        self._switch_to_lan(f"Relay error ({err[:28]}) -> LAN")

    def _on_ws_drop(self, gen):
        if self._closing or gen != self._connect_gen:
            return
        if not self.want_cloud:
            return
        self.net_mode = "lan"
        self.peer_count = 0
        self._room_count_synced = False
        self.online_friends.clear()
        self._update_friends_btn_label()
        self._refresh_friends_rows()
        self.net_badge.configure(text="ONLINE: --")
        self.net_mode_btn.configure(text="Reconnecting", bg="#8A6D00")
        self.signal_label.configure(text="LINK: RETRY...")
        self.lcd_status.configure(text="Relay dropped! Reconnecting in 3s...")
        self.root.after(3000, lambda: self._reconnect_if_wanted(gen))

    def _reconnect_if_wanted(self, gen):
        if not self._closing and self.want_cloud and gen == self._connect_gen and not self.is_connecting:
            self._start_cloud_connect(self.relay_url)

    def _disconnect_cloud(self, to_lan=False):
        self._rx_queue.clear()
        if self.ws_client:
            self.ws_client.close()
            self.ws_client = None
        if to_lan:
            self._switch_to_lan(f"LAN Mode: Channel {self.current_channel}")

    def _switch_to_lan(self, status_msg):
        self._disconnect_cloud(to_lan=False)
        self.net_mode = "lan"
        self.want_cloud = False
        self.peer_count = 1 if self.is_powered_on else 0
        self._room_count_synced = False
        self.online_friends.clear()
        self.net_mode_btn.configure(text="LAN Mode", bg="#1A6628")
        self.signal_label.configure(text="LINK: LOCAL WIFI")
        if self.is_powered_on:
            self._start_lan_receiver()
            self.peer_count = self.lan_presence.room_peer_count(self._wire_channel(), include_self=True)
            self.net_badge.configure(text=f"ONLINE: {self.peer_count}")
        else:
            self.net_badge.configure(text="OFFLINE")
        self._update_friends_btn_label()
        self._refresh_friends_rows()
        self.lcd_status.configure(text=status_msg)

    def _on_ws_message(self, data, opcode, gen=None):
        if opcode == 0x02:
            if not data or len(data) < 9 or data[:4] != MAGIC_HEADER:
                return
            if data[4:8] == self.device_id or data[8] != self._wire_channel():
                return
            if not self.is_powered_on:
                return
            self._rx_queue.push(data)
        elif opcode == 0x01:
            try:
                msg = json.loads(data.decode('utf-8'))
                mtype = msg.get("type")
                if mtype in ("joined", "peers"):
                    msg_ch = msg.get("channel")
                    msg_code = msg.get("invite_code", "")
                    count = msg.get("peers", msg.get("count", 1))
                    self._post_ui(
                        lambda g=gen, c=msg_ch, ic=msg_code, n=count: self._on_cloud_peer_count(g, c, ic, n)
                    )
                elif mtype == "presence":
                    online = set(msg.get("online") or [])
                    self._post_ui(lambda o=online: self._on_presence_update(o))
                elif mtype == "invite_incoming":
                    fid = msg.get("from", "")
                    code = msg.get("invite_code", "")
                    ch = msg.get("channel", 0)
                    self._post_ui(lambda f=fid, c=code, w=ch: self._show_incoming_invite_window(f, c, w))
                elif mtype in ("invite_status", "invite_reply"):
                    self._post_ui(lambda m=msg: self._on_invite_feedback(m))
                elif mtype == "friend_request":
                    fid = msg.get("from", "")
                    self._post_ui(lambda f=fid: self._show_friend_request_window(f))
                elif mtype in ("friend_status", "friend_reply"):
                    self._post_ui(lambda m=msg: self._on_friend_feedback(m))
                elif mtype == "chat":
                    is_dm = bool(msg.get("dm"))
                    if is_dm or (
                        msg.get("channel") == self._wire_channel()
                        and msg.get("invite_code", "") == self.active_invite_code
                    ):
                        self._post_ui(lambda m=msg: self._on_cloud_chat(m))
                elif mtype == "tag_alert":
                    self._post_ui(lambda m=msg: self._on_cloud_tag_alert(m))
                elif mtype == "chat_status":
                    self._post_ui(lambda m=msg: self._on_chat_status(m))
            except Exception:
                pass

    def _on_cloud_peer_count(self, gen, msg_ch, msg_code, count):
        if gen is not None and (gen != self._connect_gen or not self.want_cloud):
            return
        if msg_ch != self._wire_channel() or msg_code != self.active_invite_code:
            return
        self.peer_count = max(1, int(count))
        self._room_count_synced = True
        if self.net_mode == "cloud":
            self._update_peer_ui()

    def _update_peer_ui(self):
        if self.net_mode == "cloud":
            cnt = str(self.peer_count) if self._room_count_synced else "..."
            self.net_badge.configure(text=f"ONLINE: {cnt}")
        elif self.want_cloud:
            self.net_badge.configure(text="ONLINE: --")
        elif self.is_powered_on:
            self.net_badge.configure(text=f"ONLINE: {self.peer_count}")
        else:
            self.net_badge.configure(text="OFFLINE")
        if self._speaker_reset_after is None:
            self._reset_status_idle()

    # ─── LAN UDP Logic ───────────────────────────────────────────────────────
    def _on_lan_presence_changed(self):
        if self.net_mode != "lan" or self.want_cloud or not self.is_powered_on:
            return
        self.peer_count = self.lan_presence.room_peer_count(self._wire_channel(), include_self=True)
        self.online_friends = self.lan_presence.online_friend_ids(self.friends_store.friend_ids())
        self._update_friends_btn_label()
        if self._friends_win and self._friends_win.winfo_exists():
            self._refresh_friends_rows()
        self._update_peer_ui()

    def _stop_lan_audio_sock(self):
        self._lan_running = False
        if self._lan_sock:
            try:
                self._lan_sock.close()
            except Exception:
                pass
            self._lan_sock = None

    def _start_lan_receiver(self):
        self._stop_lan_audio_sock()
        self._lan_running = True
        listen_ch = self._wire_channel()
        self.lan_presence.start(listen_ch)

        def recv_loop():
            port = BASE_PORT + listen_ch
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._lan_sock = sock
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                if hasattr(socket, "SIO_UDP_CONNRESET"):
                    try:
                        sock.ioctl(socket.SIO_UDP_CONNRESET, False)
                    except Exception:
                        pass
                sock.bind(('', port))
            except Exception as e:
                print(f"[LAN] Bind error on {port}: {e}")
                return
            while self._lan_running:
                try:
                    packet, addr = sock.recvfrom(max(BUFFER_SIZE + 64, 2048))
                    if self.lan_presence.observe_packet(packet, listen_ch, addr=addr):
                        continue
                    if not packet or len(packet) < 9:
                        continue
                    if packet[:4] == TEXT_HEADER:
                        if packet[4:8] != self.device_id and packet[8] == listen_ch:
                            self._post_ui(lambda p=packet: self._on_lan_text_packet(p))
                        continue
                    if packet[:4] != MAGIC_HEADER:
                        continue
                    if packet[4:8] == self.device_id or packet[8] != listen_ch:
                        continue
                    self._play_pcm(packet[9:], packet[4:8].decode('ascii', errors='ignore'))
                except ConnectionResetError:
                    continue
                except Exception:
                    break

        threading.Thread(target=recv_loop, daemon=True).start()

    def _stop_lan_receiver(self):
        self._stop_lan_audio_sock()
        self.lan_presence.stop()

    # ─── Fixed ID, Friends, Invites, & Isolated Room Routing ──────────────────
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
        ws = self.ws_client
        if ws and ws.connected:
            ws.send_text(json.dumps(payload))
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
        elif self.net_mode == "lan" and not self.want_cloud and self.is_powered_on:
            self.online_friends = self.lan_presence.online_friend_ids(ids)
            self._update_friends_btn_label()
            if self._friends_win and self._friends_win.winfo_exists():
                self._refresh_friends_rows()
            self.lan_presence.probe_now()

    def _copy_text(self, text):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            return True
        except Exception:
            return False

    def copy_fixed_id(self):
        if self._copy_text(self.fixed_id):
            self.lcd_status.configure(text=f"Copied Fixed ID: {self.fixed_id}")
        else:
            self.lcd_status.configure(text=f"Fixed ID: {self.fixed_id}")

    def _update_friends_btn_label(self):
        friend_ids = set(self.friends_store.friend_ids())
        total = len(friend_ids)
        online = len(self.online_friends & friend_ids)
        if total and (self.net_mode == "cloud" or (self.net_mode == "lan" and not self.want_cloud and self.is_powered_on)):
            self.friends_btn.configure(text=f"FRIENDS ({online}/{total})")
        else:
            self.friends_btn.configure(text=f"FRIENDS ({total})")

    def _update_chat_btn_label(self):
        if not hasattr(self, "chat_badge_btn"):
            return
        if self.chat_unread > 0:
            self.chat_badge_btn.configure(text=f"CHAT ({self.chat_unread} NEW)", bg="#B86B0A")
        else:
            self.chat_badge_btn.configure(text=f"CHAT ({len(self.chat_history)})", bg="#214D4A")

    def focus_chat_box(self):
        self.chat_unread = 0
        self._update_chat_btn_label()
        if hasattr(self, "chat_entry"):
            self.chat_entry.focus_set()

    def _ring_pc_alert(self, title=None, body=None):
        if title:
            send_windows_notification(title, body or "")
        def _play_ring():
            try:
                if winsound:
                    for freq, dur in ((880, 140), (1046, 140), (880, 180)):
                        winsound.Beep(freq, dur)
                else:
                    self._post_ui(self.root.bell)
            except Exception:
                try:
                    if winsound:
                        winsound.MessageBeep(winsound.MB_ICONASTERISK)
                except Exception:
                    pass
        threading.Thread(target=_play_ring, daemon=True).start()

    def _append_chat_entry(self, entry, incoming=False):
        self.chat_history.append(entry)
        if len(self.chat_history) > 120:
            self.chat_history = self.chat_history[-120:]
        if incoming and self.root.focus_get() != getattr(self, "chat_entry", None):
            self.chat_unread += 1
        self._update_chat_btn_label()
        if hasattr(self, "chat_text_widget") and self._chat_item_matches_target(entry):
            self.chat_text_widget.configure(state=tk.NORMAL)
            self.chat_text_widget.insert(tk.END, entry["line"] + "\n", entry["kind"])
            self.chat_text_widget.see(tk.END)
            self.chat_text_widget.configure(state=tk.DISABLED)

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
            if not msg.get("from_invite"):
                title = f"@{who}" if entry["tagged_me"] else f"DM from {who}"
                self._ring_pc_alert(title, entry["text"])
            self.lcd_status.configure(text=f"@TAG {who}: {entry['text'][:26]}")
        elif not self.is_transmitting:
            self.lcd_status.configure(text=f"CHAT {who}: {entry['text'][:26]}")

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
        self._ring_pc_alert(f"@{who} tagged you ({room_tag})", entry["text"])
        self.lcd_status.configure(text=f"@TAG {who} ({room_tag}): {entry['text'][:20]}")

    def _on_chat_status(self, msg):
        who = self.friends_store.display_name(msg.get("to", ""))
        if msg.get("queued"):
            self.lcd_status.configure(text=f"Queued for {who} (delivers on open)")
        elif not msg.get("ok"):
            self.lcd_status.configure(text=f"{who} is offline")

    def _on_lan_text_packet(self, packet):
        try:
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
                self._show_incoming_invite_window(from_id, inv_code, packet[8])
                return
            self._append_chat_entry(entry, incoming=True)
            who = self.friends_store.display_name(from_id)
            if entry["dm"] or entry["tagged_me"]:
                self._ring_pc_alert(f"@{who}", entry["text"])
            self.lcd_status.configure(text=f"LAN Chat {who}: {entry['text'][:24]}")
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

    def _rerender_chat_widget(self):
        if not hasattr(self, "chat_text_widget"):
            return
        self.chat_text_widget.configure(state=tk.NORMAL)
        self.chat_text_widget.delete("1.0", tk.END)
        for item in self.chat_history:
            if self._chat_item_matches_target(item):
                self.chat_text_widget.insert(tk.END, item["line"] + "\n", item["kind"])
        self.chat_text_widget.see(tk.END)
        self.chat_text_widget.configure(state=tk.DISABLED)

    def _select_chat_target(self, target_id):
        self.chat_target_id = target_id or ""
        if hasattr(self, "chat_target_btn"):
            self.chat_target_btn.configure(text=self._chat_target_label())
        self._rerender_chat_widget()

    def _cycle_chat_target(self):
        menu = tk.Menu(self.root, tearoff=0, bg="#202C33", fg="#E9EDEF", activebackground="#005C4B", activeforeground="#FFFFFF")
        menu.add_command(
            label=f"Group: {self._current_room_label()}",
            command=lambda: self._select_chat_target("")
        )
        friends = self.friends_store.list_friends()
        if friends:
            menu.add_separator()
            online_ids = set(getattr(self, "online_friend_ids", []) or [])
            for fr in friends:
                fid = fr["id"]
                name = fr.get("name") or fid
                status = "Online" if fid in online_ids else "Offline"
                menu.add_command(
                    label=f"{name} ({fid}) • {status}",
                    command=lambda target=fid: self._select_chat_target(target)
                )
        try:
            btn = self.chat_target_btn
            menu.tk_popup(btn.winfo_rootx(), btn.winfo_rooty() + btn.winfo_height())
        finally:
            menu.grab_release()

    def _insert_tag_into_chat(self):
        friends = self.friends_store.list_friends()
        if not friends:
            self.lcd_status.configure(text="Add a friend first to @tag")
            return
        entry = friends[self._tag_cycle_idx % len(friends)]
        self._tag_cycle_idx += 1
        cur = self.chat_var.get()
        sep = "" if (not cur or cur.endswith(" ")) else " "
        self.chat_var.set(f"{cur}{sep}@{entry['id']} ")
        self.chat_entry.focus_set()

    def send_chat_message(self):
        text = (self.chat_var.get() or "").strip()[:400]
        if not text:
            return
        self.chat_unread = 0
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
        self.chat_var.set("")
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

    def _on_presence_update(self, online_ids):
        friend_ids = set(self.friends_store.friend_ids())
        self.online_friends = set(online_ids) & friend_ids
        self._update_friends_btn_label()
        if self._friends_win and self._friends_win.winfo_exists():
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
        self.lcd_status.configure(text=status)
        if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
            self._friends_status_lbl.configure(text=status)

    def _on_room_btn(self):
        if self.active_invite_code:
            self.leave_invite_room()
        else:
            self.open_friends_window()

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

    def _apply_room_change(self, status_msg=""):
        self._rx_queue.clear()
        if self.net_mode == "cloud":
            self._room_count_synced = False
            self.net_badge.configure(text="ONLINE: ...")
            self._send_cloud_join()
        elif self.is_powered_on and not self.want_cloud:
            self._start_lan_receiver()
            self.peer_count = self.lan_presence.room_peer_count(self._wire_channel(), include_self=True)
            self.net_badge.configure(text=f"ONLINE: {self.peer_count}")

        is_orange = bool(self.is_private_mode or self.active_invite_code)
        self._set_lcd_bg(COLOR_LCD_ORANGE if is_orange else COLOR_LCD_GREEN)
        self.ptt_btn.configure(highlightbackground=COLOR_LCD_ORANGE if is_orange else COLOR_LCD_GREEN)
        if self.active_invite_code:
            self.mode_btn.configure(text="Public  [INVITE]")
            self.channel_title.configure(text=f"INV CODE: {self.active_invite_code}")
            self.hashtag_label.configure(text="#InviteRoom")
            self.room_btn.configure(text=f"EXIT INV: {self.active_invite_code}")
        elif self.is_private_mode:
            self.mode_btn.configure(text="Public  [PRIVATE]")
            self.channel_title.configure(text=f"PVT CH {self.current_channel} / {self.total_channels}")
            self.hashtag_label.configure(text="#MyFamily (Isolated)")
            self.room_btn.configure(text="ROOM: PRIVATE")
        else:
            self.mode_btn.configure(text="[PUBLIC]  Private")
            self.channel_title.configure(text=f"CH {self.current_channel} / {self.total_channels}")
            self.hashtag_label.configure(text="#MainSquad")
            self.room_btn.configure(text="ROOM: PUBLIC")
        if hasattr(self, "chat_target_btn"):
            self.chat_target_btn.configure(text=self._chat_target_label())

        if status_msg:
            self.lcd_status.configure(text=status_msg)
        else:
            self._reset_status_idle()

    def open_friends_window(self):
        if self._friends_win and self._friends_win.winfo_exists():
            self._friends_win.lift()
            self._request_presence()
            self._refresh_friends_rows()
            return

        win = tk.Toplevel(self.root)
        win.title("Friends & Private Invites")
        win.geometry("410x540")
        win.configure(bg=COLOR_BG)
        win.transient(self.root)
        self._friends_win = win

        pad = 12
        id_row = tk.Frame(win, bg=COLOR_BG)
        id_row.pack(fill=tk.X, padx=pad, pady=(10, 6))
        tk.Label(
            id_row, text=f"My Fixed ID: {self.fixed_id}", fg="#BEE6C4", bg=COLOR_BG,
            font=("Consolas", 11, "bold")
        ).pack(side=tk.LEFT)
        tk.Button(
            id_row, text="Copy ID", bg="#265A8A", fg="#FFFFFF", bd=0, padx=10, pady=4,
            font=("Consolas", 9, "bold"), command=self.copy_fixed_id
        ).pack(side=tk.RIGHT, padx=(4, 0))
        tk.Button(
            id_row, text="My QR", bg="#1E6B47", fg="#FFFFFF", bd=0, padx=10, pady=4,
            font=("Consolas", 9, "bold"), command=self.open_my_qr_window
        ).pack(side=tk.RIGHT)

        qr_row = tk.Frame(win, bg=COLOR_BG)
        qr_row.pack(fill=tk.X, padx=pad, pady=(0, 6))
        tk.Button(
            qr_row, text="Scan / Add Friend QR Code", bg="#176B55", fg="#FFFFFF", bd=0,
            padx=10, pady=5, font=("Consolas", 9, "bold"), command=self.open_qr_scan_window
        ).pack(fill=tk.X)

        def _attach_placeholder(entry, var, placeholder, normal_fg):
            if not var.get():
                var.set(placeholder)
                entry.configure(fg="#7A8290")
            def _on_in(_e):
                if var.get() == placeholder:
                    var.set("")
                    entry.configure(fg=normal_fg)
            def _on_out(_e):
                if not var.get().strip():
                    var.set(placeholder)
                    entry.configure(fg="#7A8290")
            entry.bind("<FocusIn>", _on_in)
            entry.bind("<FocusOut>", _on_out)

        code_row = tk.Frame(win, bg=COLOR_BG)
        code_row.pack(fill=tk.X, padx=pad, pady=4)
        self._code_var = tk.StringVar(value=self.active_invite_code)
        code_entry = tk.Entry(
            code_row, textvariable=self._code_var, fg="#CCFFCC", bg="#1F2026",
            insertbackground="#00FF00", bd=0, font=("Consolas", 10), width=14
        )
        code_entry.pack(side=tk.LEFT, fill=tk.Y, ipady=4, padx=(0, 4))
        _attach_placeholder(code_entry, self._code_var, "Room Code", "#CCFFCC")
        tk.Button(
            code_row, text="New", bg="#9E5B08", fg="#FFFFFF", bd=0, padx=8, pady=4,
            font=("Consolas", 9, "bold"), command=self._create_new_invite_code
        ).pack(side=tk.LEFT, padx=2)
        tk.Button(
            code_row, text="Join", bg="#1B7A36", fg="#FFFFFF", bd=0, padx=8, pady=4,
            font=("Consolas", 9, "bold"), command=self._join_typed_invite_code
        ).pack(side=tk.LEFT, padx=2)
        tk.Button(
            code_row, text="Public", bg="#3D414F", fg="#FFFFFF", bd=0, padx=8, pady=4,
            font=("Consolas", 9, "bold"), command=self._leave_from_friends_win
        ).pack(side=tk.LEFT, padx=2)

        add_row = tk.Frame(win, bg=COLOR_BG)
        add_row.pack(fill=tk.X, padx=pad, pady=(4, 8))
        fid_var = tk.StringVar()
        name_var = tk.StringVar()
        fid_entry = tk.Entry(
            add_row, textvariable=fid_var, fg="#FFFFFF", bg="#1F2026",
            insertbackground="#00FF00", bd=0, font=("Consolas", 10), width=8
        )
        fid_entry.pack(side=tk.LEFT, ipady=4, padx=(0, 4))
        _attach_placeholder(fid_entry, fid_var, "ID (4)", "#FFFFFF")
        name_entry = tk.Entry(
            add_row, textvariable=name_var, fg="#DDDDDD", bg="#1F2026",
            insertbackground="#00FF00", bd=0, font=("Consolas", 10), width=12
        )
        name_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4, padx=(0, 4))
        _attach_placeholder(name_entry, name_var, "Name (optional)", "#DDDDDD")
        tk.Button(
            add_row, text="+Add", bg="#267340", fg="#FFFFFF", bd=0, padx=8, pady=4,
            font=("Consolas", 9, "bold"),
            command=lambda: self._add_friend_from_entries(fid_var, name_var, invite=False)
        ).pack(side=tk.LEFT, padx=2)
        tk.Button(
            add_row, text="Invite", bg="#1A5AB0", fg="#FFFFFF", bd=0, padx=8, pady=4,
            font=("Consolas", 9, "bold"),
            command=lambda: self._add_friend_from_entries(fid_var, name_var, invite=True)
        ).pack(side=tk.LEFT, padx=2)

        tk.Label(
            win, text="Format: Friend ID (4 chars) | Name (optional)",
            fg="#7F838F", bg=COLOR_BG, font=("Consolas", 8)
        ).pack(anchor="w", padx=pad)

        list_wrap = tk.Frame(win, bg="#181A20")
        list_wrap.pack(fill=tk.BOTH, expand=True, padx=pad, pady=6)
        canvas = tk.Canvas(list_wrap, bg="#181A20", highlightthickness=0)
        sb = tk.Scrollbar(list_wrap, orient="vertical", command=canvas.yview)
        rows = tk.Frame(canvas, bg="#181A20")
        rows.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=rows, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self._friends_rows_frame = rows

        status_lbl = tk.Label(
            win, text="Click Invite on any friend to open a private room",
            fg="#B0E8B8", bg=COLOR_BG, font=("Consolas", 9), wraplength=360
        )
        status_lbl.pack(fill=tk.X, padx=pad, pady=(2, 6))
        self._friends_status_lbl = status_lbl

        tk.Button(
            win, text="Close", bg="#3B3E4A", fg="#FFFFFF", bd=0, pady=6,
            font=("Consolas", 10, "bold"), command=win.destroy
        ).pack(fill=tk.X, padx=pad, pady=(0, 10))

        self._refresh_friends_rows()
        self._request_presence()

    def _set_qr_status(self, msg):
        if not self.is_private_mode:
            self.lcd_status.configure(text=msg)
        if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
            self._friends_status_lbl.configure(text=msg)

    def _stop_qr_camera(self):
        if self._qr_cam_after_id is not None:
            try:
                self.root.after_cancel(self._qr_cam_after_id)
            except Exception:
                pass
            self._qr_cam_after_id = None
        if self._qr_cam_cap is not None:
            try:
                self._qr_cam_cap.release()
            except Exception:
                pass
            self._qr_cam_cap = None

    def _close_qr_win(self):
        self._stop_qr_camera()
        win = self._qr_win
        self._qr_win = None
        if win and win.winfo_exists():
            try:
                win.destroy()
            except Exception:
                pass

    def open_my_qr_window(self):
        self._close_qr_win()
        payload = format_friend_qr(self.fixed_id)
        matrix = encode_qr_matrix(payload)

        win = tk.Toplevel(self.root)
        win.title("My Walkie QR Code")
        win.geometry("320x380")
        win.configure(bg=COLOR_BG)
        win.transient(self.root)
        self._qr_win = win
        win.bind("<Destroy>", lambda e, w=win: self._on_qr_win_destroy(e, w))

        tk.Label(
            win, text=f"Scan to add me ({self.fixed_id})", fg="#BEE6C4", bg=COLOR_BG,
            font=("Consolas", 11, "bold")
        ).pack(pady=(12, 6))

        n = len(matrix)
        quiet = 3
        scale = 8
        size = (n + quiet * 2) * scale
        canvas = tk.Canvas(win, width=size, height=size, bg="#FFFFFF", highlightthickness=0)
        canvas.pack(pady=6)
        self._my_qr_canvas = canvas
        for r, row in enumerate(matrix):
            y0 = (r + quiet) * scale
            y1 = y0 + scale
            for c, val in enumerate(row):
                if val:
                    x0 = (c + quiet) * scale
                    canvas.create_rectangle(x0, y0, x0 + scale, y1, fill="#000000", outline="")

        tk.Label(
            win, text=f"Payload: {payload}", fg="#96A2B3", bg=COLOR_BG, font=("Consolas", 9)
        ).pack(pady=(4, 8))

        btn_row = tk.Frame(win, bg=COLOR_BG)
        btn_row.pack(fill=tk.X, padx=16, pady=(2, 12))

        def _save_png():
            out = filedialog.asksaveasfilename(
                parent=win,
                title="Save Walkie QR Image",
                defaultextension=".png",
                initialfile=f"walkie_{self.fixed_id}.png",
                filetypes=[("PNG image", "*.png")],
            )
            if not out:
                return
            try:
                save_qr_png(payload, out)
                self._set_qr_status(f"Saved My QR -> {os.path.basename(out)}")
            except Exception as exc:
                self._set_qr_status(f"Save QR failed: {exc}")

        tk.Button(
            btn_row, text="Save PNG", bg="#1E6B47", fg="#FFFFFF", bd=0, padx=12, pady=6,
            font=("Consolas", 9, "bold"), command=_save_png
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        tk.Button(
            btn_row, text="Close", bg="#3B3E4A", fg="#FFFFFF", bd=0, padx=12, pady=6,
            font=("Consolas", 9, "bold"), command=self._close_qr_win
        ).pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=(6, 0))

    def _on_qr_win_destroy(self, event, target_win):
        if event.widget is target_win:
            self._stop_qr_camera()
            if self._qr_win is target_win:
                self._qr_win = None

    def open_qr_scan_window(self):
        self._close_qr_win()
        win = tk.Toplevel(self.root)
        win.title("Scan Friend's QR Code")
        win.geometry("380x440")
        win.configure(bg=COLOR_BG)
        win.transient(self.root)
        self._qr_win = win
        win.bind("<Destroy>", lambda e, w=win: self._on_qr_win_destroy(e, w))

        pad = 14
        tk.Label(
            win, text="Scan Friend's QR In-App", fg="#BEE6C4", bg=COLOR_BG,
            font=("Consolas", 11, "bold")
        ).pack(pady=(12, 4))

        cam_lbl = tk.Label(
            win,
            text="Checking camera...\nYou can also select a QR image file or paste QR text below.",
            fg="#96A2B3", bg="#181A20", font=("Consolas", 9),
            wraplength=330, width=44, height=9
        )
        cam_lbl.pack(fill=tk.BOTH, expand=True, padx=pad, pady=6)

        scan_status_lbl = tk.Label(
            win, text="Ready to scan friend QR", fg="#B0E8B8", bg=COLOR_BG,
            font=("Consolas", 9), wraplength=340
        )
        scan_status_lbl.pack(fill=tk.X, padx=pad, pady=(2, 6))

        def _try_payload(raw_val):
            raw_val = (raw_val or "").strip()
            if raw_val and os.path.isfile(raw_val):
                try:
                    raw_val = decode_qr_image_file(raw_val)
                except Exception as exc:
                    scan_status_lbl.configure(text=f"Image decode error: {exc}", fg="#FF8888")
                    return False
            fid, _ = parse_friend_qr(raw_val)
            if not fid:
                scan_status_lbl.configure(text="Invalid Walkie QR code (expected WALKIE:XXXX)", fg="#FF8888")
                self._set_qr_status("Invalid Walkie QR code")
                return False
            if fid == self.fixed_id:
                scan_status_lbl.configure(text="Cannot add your own Fixed ID!", fg="#FFB86C")
                self._set_qr_status("Cannot add your own Fixed ID")
                return False
            return self._handle_scanned_qr(raw_val)

        def _pick_image():
            path = filedialog.askopenfilename(
                parent=win,
                title="Select Friend QR Image",
                filetypes=[("Image files", "*.png *.jpg *.jpeg *.bmp *.webp"), ("All files", "*.*")],
            )
            if not path:
                return
            _try_payload(path)

        tk.Button(
            win, text="Choose QR Image File...", bg="#1E6B47", fg="#FFFFFF", bd=0,
            pady=6, font=("Consolas", 9, "bold"), command=_pick_image
        ).pack(fill=tk.X, padx=pad, pady=(0, 6))

        paste_row = tk.Frame(win, bg=COLOR_BG)
        paste_row.pack(fill=tk.X, padx=pad, pady=(0, 8))
        qr_var = tk.StringVar()
        qr_entry = tk.Entry(
            paste_row, textvariable=qr_var, fg="#FFFFFF", bg="#1F2026",
            insertbackground="#00FF00", bd=0, font=("Consolas", 10)
        )
        qr_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=5, padx=(0, 6))
        qr_entry.bind("<Return>", lambda e: _try_payload(qr_var.get()))
        tk.Button(
            paste_row, text="Scan / Use", bg="#1A5AB0", fg="#FFFFFF", bd=0,
            padx=10, pady=5, font=("Consolas", 9, "bold"),
            command=lambda: _try_payload(qr_var.get())
        ).pack(side=tk.RIGHT)

        tk.Button(
            win, text="Cancel", bg="#3B3E4A", fg="#FFFFFF", bd=0, pady=6,
            font=("Consolas", 9, "bold"), command=self._close_qr_win
        ).pack(fill=tk.X, padx=pad, pady=(0, 12))

        self._start_desktop_cam_qr(win, cam_lbl, _try_payload)

    def _start_desktop_cam_qr(self, win, cam_lbl, on_payload):
        try:
            import cv2  # Optional on PC; falls back cleanly to QR image / paste in-app
            cap = cv2.VideoCapture(0)
            if not cap or not cap.isOpened():
                if cap:
                    cap.release()
                cam_lbl.configure(text="No camera detected.\nUse 'Choose QR Image File...' or paste QR text below.")
                return
            self._qr_cam_cap = cap
            detector = cv2.QRCodeDetector()
            cam_lbl.configure(text="", width=0, height=0)

            def _tick():
                if self._closing or self._qr_win is not win or not win.winfo_exists() or self._qr_cam_cap is not cap:
                    return
                ok, frame = cap.read()
                if ok and frame is not None:
                    data, _, _ = detector.detectAndDecode(frame)
                    if data and on_payload(data):
                        return
                    h, w = frame.shape[:2]
                    tw = 320
                    th = max(120, int(h * (tw / max(w, 1))))
                    small = cv2.resize(frame, (tw, th))
                    rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
                    ppm = f"P6\n{tw} {th}\n255\n".encode("ascii") + rgb.tobytes()
                    photo = tk.PhotoImage(data=ppm, format="PPM")
                    cam_lbl.configure(image=photo)
                    cam_lbl._qr_photo = photo
                self._qr_cam_after_id = self.root.after(70, _tick)

            self._qr_cam_after_id = self.root.after(40, _tick)
        except Exception:
            cam_lbl.configure(
                text="Live webcam preview unavailable here (opencv-python not installed).\n"
                     "Use 'Choose QR Image File...' or paste WALKIE:XXXX below."
            )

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
        self._close_qr_win()
        existing = self.friends_store.get_name(fid)
        prefill = suggested_name or (existing if existing and existing != f"Friend-{fid}" else "")
        status_word = "Already in Friends list — update name?" if self.friends_store.is_friend(fid) else "New Friend Scanned!"

        win = tk.Toplevel(self.root)
        win.title("Name Scanned Friend")
        win.geometry("350x220")
        win.configure(bg=COLOR_BG)
        win.transient(self.root)
        win.grab_set()
        self._qr_win = win
        win.bind("<Destroy>", lambda e, w=win: self._on_qr_win_destroy(e, w))

        pad = 16
        tk.Label(
            win, text=f"{status_word}  ID: {fid}", fg="#8FF2A6", bg=COLOR_BG,
            font=("Consolas", 11, "bold")
        ).pack(pady=(14, 6))
        tk.Label(
            win, text="Enter name for this friend:", fg="#D0D6E0", bg=COLOR_BG,
            font=("Consolas", 9)
        ).pack(anchor="w", padx=pad)

        name_var = tk.StringVar(value=prefill)
        name_entry = tk.Entry(
            win, textvariable=name_var, fg="#FFFFFF", bg="#1F2026",
            insertbackground="#00FF00", bd=0, font=("Consolas", 11)
        )
        name_entry.pack(fill=tk.X, padx=pad, pady=(4, 12), ipady=6)

        def _commit(send_invite=False):
            fname = name_var.get().strip()
            ok, msg = self.friends_store.add_friend(fid, fname)
            self._close_qr_win()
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

        def _cancel():
            self._close_qr_win()
            self._set_qr_status("Cancelled adding scanned friend")

        row_actions = tk.Frame(win, bg=COLOR_BG)
        row_actions.pack(fill=tk.X, padx=pad, pady=(0, 8))
        tk.Button(
            row_actions, text="Save Friend", bg="#1F7A3E", fg="#FFFFFF", bd=0,
            pady=6, font=("Consolas", 9, "bold"), command=lambda: _commit(False)
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 5))
        tk.Button(
            row_actions, text="Save & Invite", bg="#C26A12", fg="#FFFFFF", bd=0,
            pady=6, font=("Consolas", 9, "bold"), command=lambda: _commit(True)
        ).pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=(5, 0))

        tk.Button(
            win, text="Cancel", bg="#3B3E4A", fg="#FFFFFF", bd=0,
            pady=5, font=("Consolas", 9, "bold"), command=_cancel
        ).pack(fill=tk.X, padx=pad, pady=(0, 12))

        name_entry.bind("<Return>", lambda e: _commit(False))
        win.bind("<Escape>", lambda e: _cancel())
        name_entry.focus_set()
        name_entry.icursor(tk.END)
        self._request_presence()

    def _refresh_friends_rows(self):
        parent = self._friends_rows_frame
        if not parent or not parent.winfo_exists():
            return
        for child in parent.winfo_children():
            child.destroy()
        friends = self.friends_store.list_friends()
        if not friends:
            tk.Label(
                parent, text="No friends saved yet.\nEnter a friend's 4-char Fixed ID above.",
                fg="#888890", bg="#181A20", font=("Consolas", 9), pady=20
            ).pack(fill=tk.X, padx=10)
            return
        for entry in friends:
            fid = entry["id"]
            is_on = fid in self.online_friends
            tag = "[ON]" if is_on else "[OFF]"
            row = tk.Frame(parent, bg="#22252E", pady=4, padx=6)
            row.pack(fill=tk.X, pady=3, padx=4)
            tk.Label(
                row, text=f"{tag} {entry['name']} ({fid})",
                fg="#5CE677" if is_on else "#A4A7B0", bg="#22252E",
                font=("Consolas", 9, "bold"), anchor="w"
            ).pack(side=tk.LEFT, fill=tk.X, expand=True)
            tk.Button(
                row, text="Del", bg="#992E2E", fg="#FFFFFF", bd=0, padx=6, pady=2,
                font=("Consolas", 8, "bold"), command=lambda target=fid: self._remove_friend(target)
            ).pack(side=tk.RIGHT, padx=(4, 0))
            tk.Button(
                row, text="Invite", bg="#1A5AB0", fg="#FFFFFF", bd=0, padx=8, pady=2,
                font=("Consolas", 8, "bold"), command=lambda target=fid: self._send_friend_invite(target)
            ).pack(side=tk.RIGHT)

    def _create_new_invite_code(self):
        code = generate_invite_code()
        if self._code_var:
            self._code_var.set(code)
        self.enter_invite_room(code, f"Created Private Room: {code}")
        self._copy_text(code)
        if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
            self._friends_status_lbl.configure(text=f"Created & copied code: {code}")

    def _join_typed_invite_code(self):
        code = normalize_invite_code(self._code_var.get() if self._code_var else "")
        if not code:
            if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
                self._friends_status_lbl.configure(text="Enter a valid 4-12 char invite code")
            return
        if self._code_var:
            self._code_var.set(code)
        self.enter_invite_room(code, f"Joined Private Room: {code}")
        if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
            self._friends_status_lbl.configure(text=f"Joined Private Room: {code}")

    def _leave_from_friends_win(self):
        if self._code_var:
            self._code_var.set("")
        self.leave_invite_room()
        if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
            self._friends_status_lbl.configure(text=f"Switched back to Public CH {self.current_channel}")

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
        self.lcd_status.configure(text=status)
        if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
            self._friends_status_lbl.configure(text=status)

    def _show_friend_request_window(self, from_id):
        fid = normalize_fixed_id(from_id)
        if not fid or fid == self.fixed_id:
            return
        self._ring_pc_alert("Friend Request", f"User {fid}: Will you be my friend?")
        win = tk.Toplevel(self.root)
        win.title("Friend Request")
        win.geometry("320x170")
        win.configure(bg=COLOR_BG)
        win.transient(self.root)
        win.lift()
        tk.Label(
            win, text=f"User {fid}\nWill you be my friend?",
            fg="#FFFFFF", bg=COLOR_BG, font=("Consolas", 11, "bold"), pady=18
        ).pack(fill=tk.X, padx=14)
        btns = tk.Frame(win, bg=COLOR_BG)
        btns.pack(fill=tk.X, padx=16, pady=10)

        def _reply(accepted):
            if accepted:
                self.friends_store.add_friend(fid, "")
                self._update_friends_btn_label()
                self._refresh_friends_rows()
                self._request_presence()
                self.lcd_status.configure(text=f"Added friend {fid}!")
            self._send_cloud_json({
                "type": "friend_reply",
                "to": fid,
                "from": self.fixed_id,
                "accepted": accepted,
            })
            win.destroy()

        tk.Button(
            btns, text="YES", bg="#199E3D", fg="#FFFFFF", bd=0, pady=10,
            font=("Consolas", 10, "bold"), command=lambda: _reply(True)
        ).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 6))
        tk.Button(
            btns, text="NO", bg="#A32C2C", fg="#FFFFFF", bd=0, pady=10,
            font=("Consolas", 10, "bold"), command=lambda: _reply(False)
        ).pack(side=tk.LEFT, expand=True, fill=tk.X)

    def _add_friend_from_entries(self, fid_var, name_var, invite=False):
        fid = normalize_fixed_id(fid_var.get())
        if not fid:
            msg = "Enter a valid 4-char ID (e.g. K7M2)"
            if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
                self._friends_status_lbl.configure(text=msg)
            return
        if fid == self.fixed_id:
            msg = "Cannot add your own Fixed ID"
            if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
                self._friends_status_lbl.configure(text=msg)
            return
        if self.net_mode == "cloud" and not self.friends_store.is_friend(fid) and not invite:
            nick = name_var.get().strip()
            if nick:
                self._pending_friend_names[fid] = nick
            self._send_cloud_json({"type": "friend_request", "to": fid, "from": self.fixed_id})
            if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
                self._friends_status_lbl.configure(text=f"Sending friend request to {fid}...")
            return
        ok, msg = self.friends_store.add_friend(fid_var.get(), name_var.get())
        if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
            self._friends_status_lbl.configure(text=msg)
        if ok:
            self._update_friends_btn_label()
            self._refresh_friends_rows()
            self._request_presence()
        if invite and fid and fid != self.fixed_id:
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
        if self._code_var:
            self._code_var.set(code)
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
            self.lcd_status.configure(text=note)
            if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
                self._friends_status_lbl.configure(text=note)

    def _show_incoming_invite_window(self, from_id, invite_code, channel):
        if not invite_code:
            return
        if self._invite_win and self._invite_win.winfo_exists():
            self._invite_win.destroy()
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
        self._ring_pc_alert(
            f"Invite from @{who}",
            f"Private Room Code: {invite_code} — Open Walkie-Talkie to accept & join!",
        )
        self.lcd_status.configure(text=f"@TAG {who} -> Room {invite_code}")
        win = tk.Toplevel(self.root)
        win.title("Incoming Private Invite")
        win.geometry("330x190")
        win.configure(bg=COLOR_BG)
        win.transient(self.root)
        win.lift()
        self._invite_win = win

        tk.Label(
            win,
            text=f"@{who}\ntagged you to join Private Room:\n{invite_code}",
            fg="#FFFFFF", bg=COLOR_BG, font=("Consolas", 11, "bold"), pady=18
        ).pack(fill=tk.X, padx=14)

        btns = tk.Frame(win, bg=COLOR_BG)
        btns.pack(fill=tk.X, padx=16, pady=10)

        def reply(accepted):
            self._send_cloud_json({
                "type": "invite_reply",
                "to": from_id,
                "from": self.fixed_id,
                "accepted": accepted,
                "invite_code": invite_code,
            })
            win.destroy()
            if accepted:
                self.enter_invite_room(invite_code, f"Joined {who}: {invite_code}")

        tk.Button(
            btns, text="ACCEPT & JOIN", bg="#199E3D", fg="#FFFFFF", bd=0, pady=10,
            font=("Consolas", 10, "bold"), command=lambda: reply(True)
        ).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 6))
        tk.Button(
            btns, text="DECLINE", bg="#A32C2C", fg="#FFFFFF", bd=0, pady=10,
            font=("Consolas", 10, "bold"), command=lambda: reply(False)
        ).pack(side=tk.LEFT, expand=True, fill=tk.X)

    # ─── Hardware & Audio Controls ───────────────────────────────────────────
    def toggle_mode(self):
        self.active_invite_code = ""
        self.is_private_mode = not self.is_private_mode
        self._apply_room_change()

    def cycle_volume(self):
        self.vol_index = (self.vol_index + 1) % len(self.volume_steps)
        vol = self.volume_steps[self.vol_index]
        self.volume_factor = vol / 100.0
        if vol > 0:
            self.vol_btn.configure(text=f"VOL: {vol}% (tap)")
            self.lcd_status.configure(text=f"Volume set to {vol}%")
        else:
            self.vol_btn.configure(text="VOL: MUTE (tap)")
            self.lcd_status.configure(text="Audio Muted")

    def channel_up(self):
        nxt = self.current_channel + 1 if self.current_channel < self.total_channels else 1
        self.switch_channel(nxt)

    def channel_down(self):
        nxt = self.current_channel - 1 if self.current_channel > 1 else self.total_channels
        self.switch_channel(nxt)

    def switch_channel(self, new_ch):
        self.active_invite_code = ""
        self.current_channel = new_ch
        self._apply_room_change(f"Connected to {'Private' if self.is_private_mode else 'Public'} CH {new_ch}")

    def toggle_power(self):
        self.is_powered_on = not self.is_powered_on
        if self.is_powered_on:
            self.led_label.configure(text="* ON AIR", fg=COLOR_LCD_GREEN)
            if self.net_mode == "lan" and not self.want_cloud:
                self._start_lan_receiver()
                self._on_lan_presence_changed()
            self._reset_status_idle()
        else:
            self.on_ptt_release()
            self._rx_queue.clear()
            self.led_label.configure(text="o OFF", fg="#777777")
            if self.net_mode == "lan":
                self._stop_lan_receiver()
                self.peer_count = 0
                self.online_friends.clear()
                self._update_friends_btn_label()
                self._refresh_friends_rows()
                self.net_badge.configure(text="OFFLINE")
            self.lcd_status.configure(text="Muted / Standby")

    def toggle_ptt(self):
        if not self.is_powered_on:
            return
        if self.is_transmitting:
            self.on_ptt_release()
        else:
            self.on_ptt_press()

    def on_ptt_press(self):
        with self._tx_lock:
            if not self.is_powered_on or self.is_transmitting:
                return
            self.is_transmitting = True

        is_orange = bool(self.is_private_mode or self.active_invite_code)
        active_bg = "#00B33C" if not is_orange else "#D97200"
        self.ptt_btn.configure(
            bg=active_bg,
            text=">> LIVE TX + RX ACTIVE <<\n[Talking & listening — Tap again to mute mic]"
        )
        self.lcd_status.configure(text=f">> TX+RX LIVE: {self._current_room_label()} <<")
        threading.Thread(target=self._record_loop, daemon=True).start()

    def on_ptt_release(self):
        with self._tx_lock:
            if not self.is_transmitting:
                return
            self.is_transmitting = False

        self.ptt_btn.configure(
            bg="#23252D",
            text="( )  TAP TO TALK & LISTEN  ( )\n[Tap Spacebar or Click — Stays Active Until Tapped]"
        )
        self._reset_status_idle()

    def _record_loop(self):
        lan_sock = None
        bound_ch = None
        targets = []
        gate = NoiseGate()
        try:
            with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype='int16', blocksize=CHUNK_SIZE) as stream:
                while self.is_transmitting and not self._closing:
                    data, _ = stream.read(CHUNK_SIZE)
                    rx_active = (time.monotonic() - self._last_rx_ts) < 0.25
                    if not gate.allow_numpy(data, rx_active=rx_active):
                        continue
                    wire_ch = self._wire_channel()
                    header = MAGIC_HEADER + self.device_id + bytes([wire_ch])
                    boosted = np.clip(data.astype(np.float32) * TX_GAIN, -32768, 32767).astype(np.int16)
                    packet = header + boosted.tobytes()
                    if self.net_mode == "cloud":
                        ws = self.ws_client
                        if ws and ws.connected:
                            ws.send_binary(packet)
                    else:
                        if lan_sock is None:
                            lan_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                            lan_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                        if bound_ch != wire_ch:
                            bound_ch = wire_ch
                            targets = get_broadcast_targets(BASE_PORT + wire_ch)
                        for addr, p in targets:
                            try:
                                lan_sock.sendto(packet, (addr, p))
                            except Exception:
                                pass
        except Exception as e:
            print(f"[Audio] Mic record error: {e}")
            self._post_ui(lambda err=str(e): self.lcd_status.configure(text=f"Mic error: {err[:28]}"))
        finally:
            if lan_sock:
                try:
                    lan_sock.close()
                except Exception:
                    pass

    def _on_close(self):
        self._closing = True
        self.is_transmitting = False
        if self._tray_icon:
            self._tray_icon.stop()
            self._tray_icon = None
        self._close_qr_win()
        self._rx_queue.stop()
        self._stop_lan_receiver()
        if self.ws_client:
            self.ws_client.close()
        with self._out_lock:
            if self._out_stream:
                try:
                    self._out_stream.stop()
                    self._out_stream.close()
                except Exception:
                    pass
                self._out_stream = None
        self.root.destroy()


def run_desktop_app():
    root = tk.Tk()
    DesktopWalkieGUI(root)
    root.mainloop()


if __name__ == "__main__":
    run_desktop_app()
