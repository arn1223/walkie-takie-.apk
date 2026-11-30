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
    HALF_DUPLEX_TAIL,
    SimpleWebSocket,
    NoiseGate,
    generate_device_id,
    normalize_relay_url,
    get_broadcast_targets,
    get_my_ip,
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
        self.root.geometry("410x700")
        self.root.minsize(360, 620)
        self.root.configure(bg=COLOR_BG)

        self.device_id = generate_device_id("PC")
        self.current_channel = 1
        self.total_channels = 6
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
        self.mute_rx_until = 0.0
        self._tx_lock = threading.Lock()
        self._out_stream = None
        self._out_lock = threading.Lock()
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

        id_txt = f"ID: {self.device_id.decode('ascii')} | {get_my_ip()}"
        tk.Label(
            top, text=id_txt, fg="#888890", bg=COLOR_BG,
            font=("Consolas", 10), anchor="e"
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

        # Large PTT Button
        self.ptt_btn = tk.Button(
            self.root,
            text="( )  HOLD TO TALK  ( )\n[Hold Spacebar or Mouse Button]",
            fg="#EAEAEA", bg="#23252D",
            activebackground="#00B33C", activeforeground="#FFFFFF",
            bd=2, highlightbackground=COLOR_LCD_GREEN, pady=24,
            font=("Consolas", 13, "bold"), cursor="hand2"
        )
        self.ptt_btn.pack(fill=tk.X, padx=pad, pady=(6, 12))
        self.ptt_btn.bind("<ButtonPress-1>", lambda e: self.on_ptt_press())
        self.ptt_btn.bind("<ButtonRelease-1>", lambda e: self.on_ptt_release())

        # Speaker Grille Canvas
        grille = tk.Canvas(self.root, height=44, bg=COLOR_BG, highlightthickness=0)
        grille.pack(fill=tk.X, padx=pad + 20, pady=(0, 10))
        for i in range(4):
            y = 6 + i * 9
            grille.create_rectangle(10, y, 340, y + 3, fill="#08080A", outline="")

    def _bind_keys(self):
        # Ignore Spacebar when typing in URL entry
        def on_space_press(event):
            if self.root.focus_get() == self.relay_entry:
                return
            self.on_ptt_press()

        def on_space_release(event):
            if self.root.focus_get() == self.relay_entry:
                return
            self.on_ptt_release()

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
                    samplerate=SAMPLE_RATE, channels=1, dtype='int16', blocksize=CHUNK_SIZE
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
        if not self._closing:
            self.root.after(40, self._poll_ui_queue)

    def _play_pcm(self, raw_audio, sender_id):
        if not self.is_powered_on or self.volume_factor <= 0.01:
            return
        if self.is_transmitting or time.time() < self.mute_rx_until:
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
        self.lcd_status.configure(text=f"RX: User-{sender_id} is talking!")
        if self._speaker_reset_after:
            self.root.after_cancel(self._speaker_reset_after)
        self._speaker_reset_after = self.root.after(1800, self._reset_status_idle)

    def _reset_status_idle(self):
        if not self.is_powered_on:
            self.lcd_status.configure(text="Muted / Standby")
        elif self.net_mode == "cloud":
            self.lcd_status.configure(
                text=f"CLOUD CH {self.current_channel} ({self.peer_count} online)"
            )
        else:
            self.lcd_status.configure(text=f"LAN CH {self.current_channel} (Local Wi-Fi)")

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
                ws.send_text(json.dumps({"type": "join", "channel": self.current_channel}))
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
        self.lcd_status.configure(text=f"Connected to Cloud (CH {self.current_channel})")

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
        if self.ws_client:
            self.ws_client.close()
            self.ws_client = None
        if to_lan:
            self._switch_to_lan(f"LAN Mode: Channel {self.current_channel}")

    def _switch_to_lan(self, status_msg):
        self._disconnect_cloud(to_lan=False)
        self.net_mode = "lan"
        self.peer_count = 0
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
            if data[4:8] == self.device_id or data[8] != self.current_channel:
                return
            self._play_pcm(data[9:], data[4:8].decode('ascii', errors='ignore'))
        elif opcode == 0x01:
            try:
                msg = json.loads(data.decode('utf-8'))
                mtype = msg.get("type")
                if mtype == "joined" and msg.get("channel") == self.current_channel:
                    self.peer_count = msg.get("peers", 1)
                    self._post_ui(self._update_peer_ui)
                elif mtype == "peers" and msg.get("channel") == self.current_channel:
                    self.peer_count = msg.get("count", 1)
                    self._post_ui(self._update_peer_ui)
            except Exception:
                pass

    def _update_peer_ui(self):
        self.net_badge.configure(text=f"ONLINE: {self.peer_count}")
        self._reset_status_idle()

    # ─── LAN UDP Logic ───────────────────────────────────────────────────────
    def _start_lan_receiver(self):
        self._stop_lan_receiver()
        self._lan_running = True

        def recv_loop():
            port = BASE_PORT + self.current_channel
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
                    if packet[4:8] == self.device_id or packet[8] != self.current_channel:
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

    # ─── Hardware & Audio Controls ───────────────────────────────────────────
    def toggle_mode(self):
        self.is_private_mode = not self.is_private_mode
        if self.is_private_mode:
            self._set_lcd_bg(COLOR_LCD_ORANGE)
            self.mode_btn.configure(text="Public  [PRIVATE]")
            self.hashtag_label.configure(text="#MyFamily")
            self.ptt_btn.configure(highlightbackground=COLOR_LCD_ORANGE)
        else:
            self._set_lcd_bg(COLOR_LCD_GREEN)
            self.mode_btn.configure(text="[PUBLIC]  Private")
            self.hashtag_label.configure(text="#MainSquad")
            self.ptt_btn.configure(highlightbackground=COLOR_LCD_GREEN)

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
        self.current_channel = new_ch
        self.channel_title.configure(text=f"CH {new_ch} / {self.total_channels}")
        if self.net_mode == "cloud" and self.ws_client and self.ws_client.connected:
            self.ws_client.send_text(json.dumps({"type": "join", "channel": new_ch}))
            self.lcd_status.configure(text=f"Switched to Cloud CH {new_ch}")
        elif self.is_powered_on and self.net_mode == "lan":
            self._start_lan_receiver()
            self.lcd_status.configure(text=f"LAN Channel {new_ch}")

    def toggle_power(self):
        self.is_powered_on = not self.is_powered_on
        if self.is_powered_on:
            self.led_label.configure(text="* ON AIR", fg=COLOR_LCD_GREEN)
            if self.net_mode == "lan":
                self._start_lan_receiver()
            self._reset_status_idle()
        else:
            self.on_ptt_release()
            self.led_label.configure(text="o OFF", fg="#777777")
            if self.net_mode == "lan":
                self._stop_lan_receiver()
            self.lcd_status.configure(text="Muted / Standby")

    def on_ptt_press(self):
        with self._tx_lock:
            if not self.is_powered_on or self.is_transmitting:
                return
            self.is_transmitting = True

        active_bg = "#00B33C" if not self.is_private_mode else "#D97200"
        self.ptt_btn.configure(
            bg=active_bg,
            text=">> TRANSMITTING <<\nVoice streaming to channel..."
        )
        self.lcd_status.configure(text=f">> TX: Speaking on CH {self.current_channel} <<")
        threading.Thread(target=self._record_loop, daemon=True).start()

    def on_ptt_release(self):
        with self._tx_lock:
            if not self.is_transmitting:
                return
            self.mute_rx_until = time.time() + HALF_DUPLEX_TAIL
            self.is_transmitting = False

        self.ptt_btn.configure(
            bg="#23252D",
            text="( )  HOLD TO TALK  ( )\n[Hold Spacebar or Mouse Button]"
        )
        self._reset_status_idle()

    def _record_loop(self):
        ch = self.current_channel
        header = MAGIC_HEADER + self.device_id + bytes([ch])
        lan_sock = None
        targets = []
        if self.net_mode != "cloud":
            lan_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            lan_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            targets = get_broadcast_targets(BASE_PORT + ch)

        gate = NoiseGate()
        try:
            with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype='int16', blocksize=CHUNK_SIZE) as stream:
                while self.is_transmitting and not self._closing:
                    data, _ = stream.read(CHUNK_SIZE)
                    if not gate.allow_numpy(data):
                        continue
                    boosted = np.clip(data.astype(np.float32) * TX_GAIN, -32768, 32767).astype(np.int16)
                    packet = header + boosted.tobytes()
                    if self.net_mode == "cloud":
                        ws = self.ws_client
                        if ws and ws.connected:
                            ws.send_binary(packet)
                    else:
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
