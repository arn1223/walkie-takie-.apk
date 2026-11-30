"""
Retro Walkie-Talkie Desktop GUI (Tkinter + sounddevice + numpy)
Used automatically when running main.py on Windows/Mac/Linux without Kivy,
or launched directly via `python desktop_gui.py`.
"""

import json
import time
import queue
import threading
import tkinter as tk
from tkinter import font as tkfont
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
    SimpleWebSocket,
    NoiseGate,
    AudioPlaybackQueue,
    normalize_relay_url,
    get_broadcast_targets,
    get_my_ip,
)
from walkie_friends import (
    FriendsStore,
    normalize_fixed_id,
    normalize_invite_code,
    generate_invite_code,
    compute_wire_channel,
)

import socket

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
        self.root.geometry("420x740")
        self.root.minsize(370, 660)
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
        self.peer_count = 0

        self.is_transmitting = False
        self._space_held = False
        self._presence_ticks = 0
        self._friends_win = None
        self._friends_rows_frame = None
        self._friends_status_lbl = None
        self._code_var = None
        self._invite_win = None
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
        self._ui_queue = queue.Queue()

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

    def _build_ui(self):
        pad = 16
        # Top Status Header
        top = tk.Frame(self.root, bg=COLOR_BG)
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
        self.lcd_frame = tk.Frame(self.root, bg=COLOR_LCD_GREEN, bd=0, padx=14, pady=12)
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
        net_bar = tk.Frame(self.root, bg=COLOR_BG)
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
        social_bar = tk.Frame(self.root, bg=COLOR_BG)
        social_bar.pack(fill=tk.X, padx=pad, pady=(0, 6))

        self.friends_btn = tk.Button(
            social_bar, text="FRIENDS & INVITE (0)", fg="#FFFFFF", bg="#263D5C",
            bd=0, padx=10, pady=6, font=("Consolas", 10, "bold"),
            cursor="hand2", command=self.open_friends_window
        )
        self.friends_btn.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 6))

        self.room_btn = tk.Button(
            social_bar, text="ROOM: PUBLIC CH", fg="#D9F5DC", bg="#2B2E38",
            bd=0, padx=10, pady=6, font=("Consolas", 10, "bold"),
            cursor="hand2", command=self._on_room_btn
        )
        self.room_btn.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self._update_friends_btn_label()

        # Four Hardware Control Buttons (+, UP, DOWN, PWR)
        btn_row = tk.Frame(self.root, bg=COLOR_BG)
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
            self.root,
            text="( )  TAP TO TALK & LISTEN  ( )\n[Tap Spacebar or Click — Stays Active Until Tapped]",
            fg="#EAEAEA", bg="#23252D",
            activebackground="#00B33C", activeforeground="#FFFFFF",
            bd=2, highlightbackground=COLOR_LCD_GREEN, pady=20,
            font=("Consolas", 12, "bold"), cursor="hand2"
        )
        self.ptt_btn.pack(fill=tk.X, padx=pad, pady=(6, 10))
        self.ptt_btn.bind("<ButtonPress-1>", lambda e: self.toggle_ptt())

        # Speaker Grille Canvas
        grille = tk.Canvas(self.root, height=36, bg=COLOR_BG, highlightthickness=0)
        grille.pack(fill=tk.X, padx=pad + 20, pady=(0, 10))
        for i in range(4):
            y = 4 + i * 8
            grille.create_rectangle(10, y, 350, y + 3, fill="#08080A", outline="")

    def _bind_keys(self):
        def on_space_press(event):
            if isinstance(self.root.focus_get(), tk.Entry):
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
        self._presence_ticks = (self._presence_ticks + 1) % 250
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
        self._speaker_reset_after = self.root.after(1800, self._reset_status_idle)

    def _reset_status_idle(self):
        if not self.is_powered_on:
            self.lcd_status.configure(text="Muted / Standby")
        elif self.is_transmitting:
            self.lcd_status.configure(text=f">> TX+RX LIVE: {self._current_room_label()} <<")
        elif self.net_mode == "cloud":
            self.lcd_status.configure(
                text=f"CLOUD {self._current_room_label()} ({self.peer_count} online)"
            )
        else:
            self.lcd_status.configure(text=f"LAN {self._current_room_label()} (Local Wi-Fi)")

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
        self.relay_url = normalize_relay_url(url)
        self.relay_var.set(self.relay_url)

        self.net_mode_btn.configure(text="Connecting...", bg="#8A6D00")
        self.signal_label.configure(text="LINK: WAKING...")
        self.lcd_status.configure(text="Connecting to cloud relay...")

        def worker():
            ws = SimpleWebSocket(
                self.relay_url,
                on_message=self._on_ws_message,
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
                self._request_presence()
                self._post_ui(self._on_cloud_connected)
            else:
                err = ws.last_error or "Timeout"
                self._post_ui(lambda e=err: self._on_cloud_failed(e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_cloud_connected(self):
        self.is_connecting = False
        self.net_mode = "cloud"
        self.net_mode_btn.configure(text="CLOUD", bg="#1A45A0")
        self.signal_label.configure(text="LINK: CLOUD OK")
        self._update_friends_btn_label()
        self._reset_status_idle()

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
        self.peer_count = 0
        self.online_friends.clear()
        self._update_friends_btn_label()
        self.net_badge.configure(text="LAN MODE")
        self.net_mode_btn.configure(text="LAN Mode", bg="#1A6628")
        self.signal_label.configure(text="LINK: LOCAL WIFI")
        self.lcd_status.configure(text=status_msg)
        if self.is_powered_on:
            self._start_lan_receiver()

    def _on_ws_message(self, data, opcode):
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
                    if (msg.get("channel") == self._wire_channel()
                            and msg.get("invite_code", "") == self.active_invite_code):
                        self.peer_count = msg.get("peers", msg.get("count", 1))
                        self._post_ui(self._update_peer_ui)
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
            except Exception:
                pass

    def _update_peer_ui(self):
        self.net_badge.configure(text=f"ONLINE: {self.peer_count}")
        self._reset_status_idle()

    # ─── LAN UDP Logic ───────────────────────────────────────────────────────
    def _start_lan_receiver(self):
        self._stop_lan_receiver()
        self._lan_running = True
        listen_ch = self._wire_channel()

        def recv_loop():
            port = BASE_PORT + listen_ch
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._lan_sock = sock
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(('', port))
            except Exception as e:
                print(f"[LAN] Bind error on {port}: {e}")
                return
            while self._lan_running:
                try:
                    packet, _ = sock.recvfrom(BUFFER_SIZE + 64)
                    if not packet or len(packet) < 9 or packet[:4] != MAGIC_HEADER:
                        continue
                    if packet[4:8] == self.device_id or packet[8] != listen_ch:
                        continue
                    self._play_pcm(packet[9:], packet[4:8].decode('ascii', errors='ignore'))
                except Exception:
                    break

        threading.Thread(target=recv_loop, daemon=True).start()

    def _stop_lan_receiver(self):
        self._lan_running = False
        if self._lan_sock:
            try:
                self._lan_sock.close()
            except Exception:
                pass
            self._lan_sock = None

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
        }
        if self.active_invite_code:
            payload["invite_code"] = self.active_invite_code
        return self._send_cloud_json(payload)

    def _request_presence(self):
        ids = self.friends_store.friend_ids()
        if ids and self.net_mode == "cloud":
            self._send_cloud_json({"type": "presence", "ids": ids})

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
        total = len(self.friends_store.list_friends())
        online = len(self.online_friends)
        if total and self.net_mode == "cloud":
            self.friends_btn.configure(text=f"FRIENDS ({online}/{total} ON)")
        else:
            self.friends_btn.configure(text=f"FRIENDS & INVITE ({total})")

    def _on_presence_update(self, online_ids):
        self.online_friends = online_ids
        self._update_friends_btn_label()
        if self._friends_win and self._friends_win.winfo_exists():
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
            self._send_cloud_join()
        elif self.is_powered_on:
            self._start_lan_receiver()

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
            self.room_btn.configure(text="ROOM: PUBLIC CH")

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
        win.geometry("390x480")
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
        ).pack(side=tk.RIGHT)

        code_row = tk.Frame(win, bg=COLOR_BG)
        code_row.pack(fill=tk.X, padx=pad, pady=4)
        self._code_var = tk.StringVar(value=self.active_invite_code)
        tk.Entry(
            code_row, textvariable=self._code_var, fg="#CCFFCC", bg="#1F2026",
            insertbackground="#00FF00", bd=0, font=("Consolas", 10), width=14
        ).pack(side=tk.LEFT, fill=tk.Y, ipady=4, padx=(0, 4))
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
        tk.Entry(
            add_row, textvariable=fid_var, fg="#FFFFFF", bg="#1F2026",
            insertbackground="#00FF00", bd=0, font=("Consolas", 10), width=8
        ).pack(side=tk.LEFT, ipady=4, padx=(0, 4))
        tk.Entry(
            add_row, textvariable=name_var, fg="#DDDDDD", bg="#1F2026",
            insertbackground="#00FF00", bd=0, font=("Consolas", 10), width=12
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4, padx=(0, 4))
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

    def _add_friend_from_entries(self, fid_var, name_var, invite=False):
        ok, msg = self.friends_store.add_friend(fid_var.get(), name_var.get())
        if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
            self._friends_status_lbl.configure(text=msg)
        fid = normalize_fixed_id(fid_var.get())
        if ok:
            self._update_friends_btn_label()
            self._refresh_friends_rows()
            self._request_presence()
        if invite and fid and fid != self.fixed_id:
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
        if self._code_var:
            self._code_var.set(code)
        sent = self._send_cloud_json({
            "type": "invite",
            "to": fid,
            "from": self.fixed_id,
            "invite_code": code,
            "channel": self._wire_channel(),
        })
        if not sent:
            note = f"LAN mode: share code {code} with {fid}"
            self.lcd_status.configure(text=note)
            if self._friends_status_lbl and self._friends_status_lbl.winfo_exists():
                self._friends_status_lbl.configure(text=note)

    def _show_incoming_invite_window(self, from_id, invite_code, channel):
        if not invite_code:
            return
        if self._invite_win and self._invite_win.winfo_exists():
            self._invite_win.destroy()
        who = self.friends_store.display_name(from_id)
        win = tk.Toplevel(self.root)
        win.title("Incoming Private Invite")
        win.geometry("330x190")
        win.configure(bg=COLOR_BG)
        win.transient(self.root)
        self._invite_win = win

        tk.Label(
            win,
            text=f"{who}\ninvites you to Private Room:\n{invite_code}",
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
            if self.net_mode == "lan":
                self._start_lan_receiver()
            self._reset_status_idle()
        else:
            self.on_ptt_release()
            self._rx_queue.clear()
            self.led_label.configure(text="o OFF", fg="#777777")
            if self.net_mode == "lan":
                self._stop_lan_receiver()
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
                    if not gate.allow_numpy(data):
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
