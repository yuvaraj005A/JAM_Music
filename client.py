"""
MusicJam Client v3 — Tkinter GUI with GROUP CHAT ROOMS
New in v3:
  • Jam modes UI — host can pick mode when creating a room; mode badge shown
  • Real file transfer — songs are uploaded as base64 and saved to all clients
  • Chat fix — sender now always sees their own messages (same-machine bug fixed)
  • Token scheduler UI — "Request Turn" / "Release Turn" for free-for-all mode
  • Host can remove any queue item in host-authority / host-only modes
"""

import socket
import threading
import json
import time
import os
import base64
import sqlite3
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog
import logging

try:
    import pygame
    pygame.mixer.init(frequency=44100, size=-16, channels=2, buffer=2048)
    AUDIO_AVAILABLE = True
except ImportError:
    AUDIO_AVAILABLE = False

log = logging.getLogger("MusicJamClient")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080

# Jam mode constants (must match server)
MODE_HOST_ONLY      = 1
MODE_FREE_FOR_ALL   = 2
MODE_HOST_AUTHORITY = 3
MODE_NAMES = {
    MODE_HOST_ONLY:      "Host-Only",
    MODE_FREE_FOR_ALL:   "Free-For-All",
    MODE_HOST_AUTHORITY: "Host-Authority",
}

# Directory where received songs are saved
RECEIVED_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "received_songs")
os.makedirs(RECEIVED_DIR, exist_ok=True)


def get_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


# ─────────────────────────────────────────────────────────────────────────────
#  DATABASE
# ─────────────────────────────────────────────────────────────────────────────

DB_PATH = "musicjam.db"


def get_db():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with get_db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS songs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL, artist TEXT DEFAULT '',
            path TEXT NOT NULL UNIQUE, added TEXT DEFAULT (datetime('now')))""")
        c.execute("""CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL, age INTEGER, email TEXT UNIQUE)""")
        c.commit()


def db_insert_song(name, artist, path):
    try:
        with get_db() as c:
            c.execute("BEGIN")
            c.execute("INSERT OR IGNORE INTO songs (name,artist,path) VALUES (?,?,?)",
                      (name, artist, path))
            c.commit()
        return True
    except Exception as e:
        log.error("Insert song: %s", e)
        return False


def db_get_all_songs():
    with get_db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM songs ORDER BY name")]


def db_update_song(sid, name, artist):
    try:
        with get_db() as c:
            c.execute("BEGIN")
            c.execute("UPDATE songs SET name=?,artist=? WHERE id=?", (name, artist, sid))
            c.commit()
        return True
    except Exception as e:
        log.error("Update song: %s", e)
        return False


def db_delete_song(sid):
    try:
        with get_db() as c:
            c.execute("BEGIN")
            c.execute("DELETE FROM songs WHERE id=?", (sid,))
            c.commit()
        return True
    except Exception as e:
        log.error("Delete song: %s", e)
        return False


def db_insert_user(name, age, email):
    try:
        with get_db() as c:
            c.execute("BEGIN")
            c.execute("INSERT INTO users (name,age,email) VALUES (?,?,?)", (name, age, email))
            c.commit()
        return True
    except Exception as e:
        log.error("Insert user: %s", e)
        return False


def db_get_all_users():
    with get_db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM users ORDER BY name")]


def db_update_user(uid, name, age, email):
    try:
        with get_db() as c:
            c.execute("BEGIN")
            c.execute("UPDATE users SET name=?,age=?,email=? WHERE id=?", (name, age, email, uid))
            c.commit()
        return True
    except Exception as e:
        log.error("Update user: %s", e)
        return False


def db_delete_user(uid):
    try:
        with get_db() as c:
            c.execute("BEGIN")
            c.execute("DELETE FROM users WHERE id=?", (uid,))
            c.commit()
        return True
    except Exception as e:
        log.error("Delete user: %s", e)
        return False


# ─────────────────────────────────────────────────────────────────────────────
#  SOCKET CLIENT
# ─────────────────────────────────────────────────────────────────────────────

class SocketClient:
    def __init__(self, on_message):
        self.sock = None
        self.connected = False
        self.on_message = on_message
        self._buf = ""
        self.current_room = None

    def connect(self, host, port, username):
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.settimeout(3)
            self.sock.connect((host, port))
            self.sock.settimeout(None)
            self.connected = True
            threading.Thread(target=self._recv_loop, daemon=True).start()
            return True
        except OSError as e:
            log.error("Connect failed: %s", e)
            return False

    def send(self, obj: dict):
        if not self.connected:
            return
        try:
            self.sock.sendall((json.dumps(obj) + "\n").encode())
        except OSError:
            self.connected = False

    def disconnect(self):
        self.send({"type": "exit"})
        self.connected = False
        try:
            self.sock.close()
        except Exception:
            pass

    def _recv_loop(self):
        while self.connected:
            try:
                chunk = self.sock.recv(65536).decode(errors="replace")
                if not chunk:
                    break
                self._buf += chunk
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    line = line.strip()
                    if line:
                        try:
                            self.on_message(json.loads(line))
                        except json.JSONDecodeError:
                            pass
            except OSError:
                break
        self.connected = False
        self.on_message({"type": "disconnected"})


# ─────────────────────────────────────────────────────────────────────────────
#  AUDIO PLAYER
# ─────────────────────────────────────────────────────────────────────────────

class AudioPlayer:
    def __init__(self):
        self._path = None
        self._offset = 0.0
        self._play_wall = None
        self._playing = False
        self._duration = 0.0
        self._loaded = False

    def load(self, path: str):
        self._path = path
        self._offset = 0.0
        self._play_wall = None
        self._playing = False
        self._loaded = False
        if AUDIO_AVAILABLE and path and os.path.exists(path):
            try:
                pygame.mixer.music.load(path)
                snd = pygame.mixer.Sound(path)
                self._duration = snd.get_length()
                del snd
                self._loaded = True
            except Exception as e:
                log.warning("Load audio: %s", e)

    def play(self, position: float | None = None):
        if not self._path:
            return
        if position is not None:
            self._offset = max(0.0, position)
        if AUDIO_AVAILABLE and self._loaded:
            try:
                if self._offset > 0.001:
                    pygame.mixer.music.play(start=self._offset)
                else:
                    pygame.mixer.music.play()
            except Exception as e:
                log.warning("pygame play: %s", e)
        self._play_wall = time.perf_counter()
        self._playing = True

    def pause(self):
        if not self._playing:
            return
        self._offset = self.position
        self._play_wall = None
        self._playing = False
        if AUDIO_AVAILABLE and self._loaded:
            try:
                pygame.mixer.music.pause()
            except Exception:
                pass

    def resume(self):
        if self._playing or not self._path:
            return
        if AUDIO_AVAILABLE and self._loaded:
            try:
                pygame.mixer.music.unpause()
            except Exception:
                pass
        self._play_wall = time.perf_counter()
        self._playing = True

    def seek(self, position: float):
        self._offset = max(0.0, position)
        if self._playing:
            if AUDIO_AVAILABLE and self._loaded:
                try:
                    pygame.mixer.music.play(start=self._offset)
                except Exception:
                    pass
            self._play_wall = time.perf_counter()

    def stop(self):
        self._playing = False
        self._offset = 0.0
        self._play_wall = None
        if AUDIO_AVAILABLE and self._loaded:
            try:
                pygame.mixer.music.stop()
            except Exception:
                pass

    @property
    def position(self) -> float:
        if self._playing and self._play_wall is not None:
            return self._offset + (time.perf_counter() - self._play_wall)
        return self._offset

    @property
    def duration(self) -> float:
        return self._duration

    @property
    def playing(self) -> bool:
        return self._playing


# ─────────────────────────────────────────────────────────────────────────────
#  THEME
# ─────────────────────────────────────────────────────────────────────────────

C = {
    "bg":      "#0b0d12",
    "panel":   "#13161f",
    "card":    "#1a1e2a",
    "border":  "#252b3b",
    "accent":  "#1db954",
    "accent2": "#158f3e",
    "text":    "#e2e6f0",
    "muted":   "#7a8499",
    "danger":  "#d94f4f",
    "gold":    "#e8a838",
    "blue":    "#4a9eff",
    "warning": "#e8a838",
}

ROOM_COLORS = ["#1db954", "#4a9eff", "#e8a838", "#e05599", "#a855f7",
               "#f97316", "#06b6d4", "#84cc16"]

MODE_COLORS = {
    MODE_HOST_ONLY:      "#d94f4f",
    MODE_FREE_FOR_ALL:   "#1db954",
    MODE_HOST_AUTHORITY: "#e8a838",
}


# ─────────────────────────────────────────────────────────────────────────────
#  MAIN APP
# ─────────────────────────────────────────────────────────────────────────────

class MusicJamApp(tk.Tk):
    def __init__(self):
        super().__init__()
        init_db()
        self.title("🎵 MusicJam")
        self.geometry("1200x760")
        self.minsize(960, 620)
        self.configure(bg=C["bg"])
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.client = SocketClient(self._on_server_message)
        self.player = AudioPlayer()

        # Room state
        self.rooms: dict[str, dict] = {}
        self.current_room: str | None = None
        self.room_colors: dict[str, str] = {}

        # Per-room mode/host info
        self.room_host: dict[str, str] = {}
        self.room_mode: dict[str, int] = {}

        # Playlist per room
        self.playlists: dict[str, list] = {}
        self.current_idx: dict[str, int] = {}
        self.current_song_by_room: dict[str, dict] = {}
        self.queue_song_paths: dict[str, str] = {}
        self.connected_name: str = ""
        self._server_host: str = ""   # track what host we connected to

        self._ignore_sync = False
        self._progress_after = None
        self._db_songs_data = []
        self._db_users_data = []

        self._build_ui()
        self._refresh_library()
        self._refresh_users_db()
        self._tick()

    # ─────────────────────────────────────────────────────────────────────
    #  UI CONSTRUCTION
    # ─────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        self._style_ttk()
        self._build_menu()
        self._build_topbar()

        pane = tk.PanedWindow(self, orient="horizontal", bg=C["bg"],
                              sashwidth=5, sashrelief="flat")
        pane.pack(fill="both", expand=True, padx=6, pady=(0, 6))

        left = tk.Frame(pane, bg=C["bg"], width=220)
        pane.add(left, minsize=200)
        self._build_rooms_panel(left)
        self._build_members_panel(left)

        center = tk.Frame(pane, bg=C["bg"])
        pane.add(center, minsize=440)
        self._build_player(center)
        self._build_chat_area(center)

        right = tk.Frame(pane, bg=C["bg"], width=260)
        pane.add(right, minsize=220)
        self._build_library_panel(right)
        self._build_queue_panel(right)

    def _style_ttk(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TScale", background=C["bg"], troughcolor=C["card"],
                        sliderlength=14, sliderrelief="flat")
        style.configure("TNotebook", background=C["bg"], borderwidth=0)
        style.configure("TNotebook.Tab", background=C["card"], foreground=C["muted"],
                        padding=[10, 4], font=("Courier New", 9))
        style.map("TNotebook.Tab",
                  background=[("selected", C["accent2"])],
                  foreground=[("selected", "#000")])

    def _build_menu(self):
        bar = tk.Menu(self, bg=C["panel"], fg=C["text"],
                      activebackground=C["accent"], activeforeground="#000", relief="flat")
        fm = tk.Menu(bar, tearoff=0, bg=C["panel"], fg=C["text"],
                     activebackground=C["accent"], activeforeground="#000")
        fm.add_command(label="Open Music Folder…", command=self._menu_open_folder)
        fm.add_command(label="Add Songs…",         command=self._menu_add_songs)
        fm.add_separator()
        fm.add_command(label="Save Playlist…",     command=self._menu_save_playlist)
        fm.add_separator()
        fm.add_command(label="Exit",               command=self._on_close)
        bar.add_cascade(label="File", menu=fm)

        rm = tk.Menu(bar, tearoff=0, bg=C["panel"], fg=C["text"],
                     activebackground=C["accent"], activeforeground="#000")
        rm.add_command(label="Create Room…", command=self._create_room_dialog)
        rm.add_command(label="Join Room…",   command=self._join_room_dialog)
        rm.add_command(label="Leave Room",   command=self._leave_current_room)
        rm.add_separator()
        rm.add_command(label="Set Jam Mode (host only)…", command=self._set_mode_dialog)
        bar.add_cascade(label="Rooms", menu=rm)

        pm = tk.Menu(bar, tearoff=0, bg=C["panel"], fg=C["text"],
                     activebackground=C["accent"], activeforeground="#000")
        pm.add_command(label="Play / Pause", command=self._toggle_play)
        pm.add_command(label="Next Song",    command=self._next_song)
        pm.add_command(label="Prev Song",    command=self._prev_song)
        bar.add_cascade(label="Playback", menu=pm)

        dm = tk.Menu(bar, tearoff=0, bg=C["panel"], fg=C["text"],
                     activebackground=C["accent"], activeforeground="#000")
        dm.add_command(label="Song Database", command=self._open_db_window)
        dm.add_command(label="User Database", command=lambda: self._open_db_window(tab=1))
        bar.add_cascade(label="Database", menu=dm)

        bar.add_command(label="About", command=self._show_about)
        self.configure(menu=bar)

    def _build_topbar(self):
        top = tk.Frame(self, bg=C["panel"], height=52)
        top.pack(fill="x", side="top")
        top.pack_propagate(False)

        tk.Label(top, text="🎵 MusicJam", font=("Courier New", 17, "bold"),
                 bg=C["panel"], fg=C["accent"]).pack(side="left", padx=18, pady=8)

        self.room_badge = tk.Label(top, text="No room", font=("Courier New", 11),
                                   bg=C["panel"], fg=C["muted"])
        self.room_badge.pack(side="left", padx=4)

        # Mode badge
        self.mode_badge = tk.Label(top, text="", font=("Courier New", 9, "bold"),
                                   bg=C["panel"], fg=C["muted"])
        self.mode_badge.pack(side="left", padx=4)

        cf = tk.Frame(top, bg=C["panel"])
        cf.pack(side="right", padx=8)

        tk.Button(cf, text="🌐 Network Help", command=self._show_network_help,
                  bg=C["card"], fg=C["muted"], relief="flat",
                  font=("Courier New", 9), cursor="hand2",
                  padx=6, pady=3).pack(side="left", padx=4)

        self.conn_dot = tk.Label(cf, text="● Offline", fg=C["danger"],
                                 bg=C["panel"], font=("Courier New", 10))
        self.conn_dot.pack(side="left", padx=4)

        self.conn_btn = tk.Button(cf, text="Connect", command=self._toggle_connect,
                                  bg=C["accent"], fg="#000", relief="flat",
                                  font=("Courier New", 10, "bold"), cursor="hand2",
                                  padx=10, pady=3)
        self.conn_btn.pack(side="left", padx=4)

        tk.Label(cf, text="Name:", bg=C["panel"], fg=C["muted"],
                 font=("Courier New", 9)).pack(side="left", padx=(8, 1))
        self.name_var = tk.StringVar(value="You")
        tk.Entry(cf, textvariable=self.name_var, width=9, bg=C["card"], fg=C["text"],
                 insertbackground=C["accent"], relief="flat",
                 font=("Courier New", 10)).pack(side="left")

        tk.Label(cf, text="Port:", bg=C["panel"], fg=C["muted"],
                 font=("Courier New", 9)).pack(side="left", padx=(6, 1))
        self.port_var = tk.StringVar(value=str(DEFAULT_PORT))
        tk.Entry(cf, textvariable=self.port_var, width=5, bg=C["card"], fg=C["text"],
                 insertbackground=C["accent"], relief="flat",
                 font=("Courier New", 10)).pack(side="left")

        tk.Label(cf, text="Server IP:", bg=C["panel"], fg=C["muted"],
                 font=("Courier New", 9)).pack(side="left", padx=(6, 1))
        self.host_var = tk.StringVar(value=DEFAULT_HOST)
        host_entry = tk.Entry(cf, textvariable=self.host_var, width=14,
                              bg=C["card"], fg=C["text"],
                              insertbackground=C["accent"], relief="flat",
                              font=("Courier New", 10))
        host_entry.pack(side="left")

        my_ip = get_lan_ip()
        self._my_ip = my_ip
        ip_frame = tk.Frame(top, bg=C["panel"])
        ip_frame.pack(side="left", padx=6)
        tk.Label(ip_frame, text="Your IP:", bg=C["panel"], fg=C["muted"],
                 font=("Courier New", 8)).pack()
        ip_lbl = tk.Label(ip_frame, text=my_ip, bg=C["panel"], fg=C["gold"],
                          font=("Courier New", 10, "bold"), cursor="hand2")
        ip_lbl.pack()
        ip_lbl.bind("<Button-1>", lambda _: self._copy_ip(my_ip))

    def _section(self, parent, title, expand=False):
        f = tk.LabelFrame(parent, text=f"  {title}  ",
                          bg=C["bg"], fg=C["muted"],
                          font=("Courier New", 9, "bold"),
                          relief="groove", bd=1, labelanchor="n")
        f.pack(fill="both", expand=expand, pady=3, padx=2)
        return f

    def _btn(self, parent, text, cmd, side="left", accent=False, danger=False,
             large=False, padx=6):
        bg = C["accent"] if accent else (C["danger"] if danger else C["card"])
        fg = "#000" if accent else C["text"]
        sz = 13 if large else 9
        b = tk.Button(parent, text=text, command=cmd,
                      bg=bg, fg=fg, relief="flat",
                      font=("Courier New", sz, "bold" if large else "normal"),
                      cursor="hand2", padx=padx, pady=3)
        b.pack(side=side, padx=2, pady=1)
        return b

    # ── Rooms panel ───────────────────────────────────────────────────────

    def _build_rooms_panel(self, parent):
        sec = self._section(parent, "💬 Rooms")
        sec.pack(fill="both", expand=True)

        btn_row = tk.Frame(sec, bg=C["bg"])
        btn_row.pack(fill="x", padx=4, pady=3)
        self._btn(btn_row, "＋ New",  self._create_room_dialog)
        self._btn(btn_row, "⤷ Join",  self._join_room_dialog)
        self._btn(btn_row, "← Leave", self._leave_current_room, danger=True)

        frame = tk.Frame(sec, bg=C["bg"])
        frame.pack(fill="both", expand=True, padx=4, pady=(0, 4))
        sb = tk.Scrollbar(frame, bg=C["panel"])
        self.rooms_list = tk.Listbox(
            frame, bg=C["card"], fg=C["text"],
            selectbackground=C["accent"], selectforeground="#000",
            activestyle="none", relief="flat", font=("Courier New", 10),
            yscrollcommand=sb.set, selectmode="browse"
        )
        sb.config(command=self.rooms_list.yview)
        sb.pack(side="right", fill="y")
        self.rooms_list.pack(side="left", fill="both", expand=True)
        self.rooms_list.bind("<Double-Button-1>", self._on_room_list_click)

    def _on_room_list_click(self, _event=None):
        """Double-click a room in the list to join it."""
        sel = self.rooms_list.curselection()
        if not sel:
            return
        label = self.rooms_list.get(sel[0])
        # Strip leading color/mode prefix characters to get the room name
        room_name = label.strip().lstrip("●◆ ").split("  ")[0].strip()
        if room_name and self.client.connected:
            self.client.send({"type": "join_room", "room": room_name})

    def _build_members_panel(self, parent):
        sec = self._section(parent, "👥 Members")
        frame = tk.Frame(sec, bg=C["bg"])
        frame.pack(fill="both", expand=True, padx=4, pady=4)
        sb = tk.Scrollbar(frame, bg=C["panel"])
        self.members_list = tk.Listbox(
            frame, bg=C["card"], fg=C["accent"],
            selectbackground=C["accent2"], relief="flat",
            font=("Courier New", 10), height=7, activestyle="none",
            yscrollcommand=sb.set
        )
        sb.config(command=self.members_list.yview)
        sb.pack(side="right", fill="y")
        self.members_list.pack(side="left", fill="both", expand=True)

    # ── Player ────────────────────────────────────────────────────────────

    def _build_player(self, parent):
        sec = self._section(parent, "🎧 Now Playing")
        sec.pack(fill="x")

        self.now_playing_lbl = tk.Label(sec, text="No song loaded",
                                        bg=C["bg"], fg=C["text"],
                                        font=("Courier New", 14, "bold"))
        self.now_playing_lbl.pack(pady=(8, 1))
        self.artist_lbl = tk.Label(sec, text="", bg=C["bg"], fg=C["muted"],
                                   font=("Courier New", 10))
        self.artist_lbl.pack()

        prog_f = tk.Frame(sec, bg=C["bg"])
        prog_f.pack(fill="x", padx=20, pady=6)
        self.time_lbl = tk.Label(prog_f, text="0:00", bg=C["bg"], fg=C["muted"],
                                 font=("Courier New", 9), width=5)
        self.time_lbl.pack(side="left")

        self._scrub_canvas = tk.Canvas(prog_f, height=18, bg=C["bg"],
                                       highlightthickness=0, cursor="hand2")
        self._scrub_canvas.pack(side="left", fill="x", expand=True, padx=6)
        self._scrub_val = 0.0
        self._scrub_max = 1.0
        self._scrub_dragging = False

        self._scrub_canvas.bind("<Configure>",       self._scrub_draw)
        self._scrub_canvas.bind("<ButtonPress-1>",   self._scrub_press)
        self._scrub_canvas.bind("<B1-Motion>",       self._scrub_drag)
        self._scrub_canvas.bind("<ButtonRelease-1>", self._scrub_release)

        self.dur_lbl = tk.Label(prog_f, text="0:00", bg=C["bg"], fg=C["muted"],
                                font=("Courier New", 9), width=5)
        self.dur_lbl.pack(side="left")

        ctrl = tk.Frame(sec, bg=C["bg"])
        ctrl.pack(pady=(0, 6))
        self._btn(ctrl, "⏮", self._prev_song, large=True, padx=12)
        self.play_btn = self._btn(ctrl, "▶", self._toggle_play,
                                  large=True, accent=True, padx=16)
        self._btn(ctrl, "⏭", self._next_song, large=True, padx=12)

        vol_f = tk.Frame(sec, bg=C["bg"])
        vol_f.pack(pady=(0, 8))
        tk.Label(vol_f, text="🔊", bg=C["bg"], fg=C["muted"],
                 font=("Courier New", 11)).pack(side="left")
        self.vol_slider = ttk.Scale(vol_f, from_=0, to=1, orient="horizontal",
                                    command=self._on_volume)
        self.vol_slider.set(0.8)
        self.vol_slider.pack(side="left", padx=6)
        if AUDIO_AVAILABLE:
            pygame.mixer.music.set_volume(0.8)

    # ── Chat area ─────────────────────────────────────────────────────────

    def _build_chat_area(self, parent):
        sec = self._section(parent, "💬 Chat", expand=True)
        sec.pack(fill="both", expand=True)

        tab_frame = tk.Frame(sec, bg=C["panel"])
        tab_frame.pack(fill="x")
        self._room_tab_frame = tab_frame

        self._chat_nb = ttk.Notebook(sec)
        self._chat_nb.pack(fill="both", expand=True, padx=4)
        self._chat_nb.bind("<<NotebookTabChanged>>", self._on_chat_tab_changed)

        self._chat_widgets: dict[str, dict] = {}

        inp_f = tk.Frame(sec, bg=C["bg"])
        inp_f.pack(fill="x", padx=6, pady=(2, 6))
        self.chat_entry = tk.Entry(inp_f, bg=C["card"], fg=C["text"],
                                   insertbackground=C["accent"], relief="flat",
                                   font=("Courier New", 10))
        self.chat_entry.pack(side="left", fill="x", expand=True)
        self.chat_entry.bind("<Return>", lambda _: self._send_chat())
        self._btn(inp_f, "Send", self._send_chat, "right")

    def _ensure_chat_tab(self, room_name: str):
        if room_name in self._chat_widgets:
            return
        color = self._room_color(room_name)
        frame = tk.Frame(self._chat_nb, bg=C["bg"])
        self._chat_nb.add(frame, text=f"  {room_name}  ")

        txt_f = tk.Frame(frame, bg=C["bg"])
        txt_f.pack(fill="both", expand=True, padx=4, pady=4)
        sb = tk.Scrollbar(txt_f)
        txt = tk.Text(txt_f, bg=C["card"], fg=C["text"], relief="flat",
                      font=("Courier New", 10), state="disabled",
                      yscrollcommand=sb.set, wrap="word")
        txt.tag_configure("name", foreground=color, font=("Courier New", 10, "bold"))
        txt.tag_configure("sys",  foreground=C["muted"], font=("Courier New", 9, "italic"))
        txt.tag_configure("ts",   foreground=C["border"])
        sb.config(command=txt.yview)
        sb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)

        self._chat_widgets[room_name] = {"frame": frame, "text": txt}

    def _remove_chat_tab(self, room_name: str):
        if room_name not in self._chat_widgets:
            return
        frame = self._chat_widgets[room_name]["frame"]
        self._chat_nb.forget(frame)
        del self._chat_widgets[room_name]

    def _switch_to_room_tab(self, room_name: str):
        if room_name not in self._chat_widgets:
            return
        self._switching_tab = True
        self._chat_nb.select(self._chat_widgets[room_name]["frame"])
        self._switching_tab = False

    def _on_chat_tab_changed(self, _):
        if getattr(self, "_switching_tab", False):
            return
        try:
            tab_id = self._chat_nb.select()
            for rn, w in self._chat_widgets.items():
                if str(w["frame"]) == tab_id:
                    if self.current_room != rn and self.client.connected:
                        self.client.send({"type": "join_room", "room": rn})
                    break
        except Exception:
            pass

    def _append_chat(self, room_name: str, who: str, text: str, ts: str = "",
                     is_sys: bool = False):
        if room_name not in self._chat_widgets:
            return
        txt = self._chat_widgets[room_name]["text"]
        txt.config(state="normal")
        if ts:
            txt.insert("end", f"[{ts}] ", "ts")
        if is_sys:
            txt.insert("end", f"  ◆ {text}\n", "sys")
        else:
            txt.insert("end", f"{who}: ", "name")
            txt.insert("end", f"{text}\n")
        txt.see("end")
        txt.config(state="disabled")

    # ── Library panel ─────────────────────────────────────────────────────

    def _build_library_panel(self, parent):
        sec = self._section(parent, "📂 Library")
        sec.pack(fill="both", expand=True)

        btn_row = tk.Frame(sec, bg=C["bg"])
        btn_row.pack(fill="x", padx=4, pady=3)
        self._btn(btn_row, "＋ Add",    self._menu_add_songs)
        self._btn(btn_row, "▶ Queue",   self._add_to_playlist)
        self._btn(btn_row, "✕",         self._remove_from_library, danger=True)
        self._btn(btn_row, "🗄 DB",     self._open_db_window)

        frame = tk.Frame(sec, bg=C["bg"])
        frame.pack(fill="both", expand=True, padx=4, pady=(0, 4))
        sb = tk.Scrollbar(frame, bg=C["panel"])
        self.lib_list = tk.Listbox(
            frame, bg=C["card"], fg=C["text"],
            selectbackground=C["accent"], selectforeground="#000",
            activestyle="none", relief="flat", font=("Courier New", 9),
            yscrollcommand=sb.set, selectmode="extended"
        )
        sb.config(command=self.lib_list.yview)
        sb.pack(side="right", fill="y")
        self.lib_list.pack(side="left", fill="both", expand=True)
        self.lib_list.bind("<Double-Button-1>", lambda _: self._add_to_playlist())

    def _build_queue_panel(self, parent):
        sec = self._section(parent, "📋 Queue")
        sec.pack(fill="both", expand=True)

        btn_row = tk.Frame(sec, bg=C["bg"])
        btn_row.pack(fill="x", padx=4, pady=3)
        self._btn(btn_row, "▶ Play",   self._play_selected)
        self._btn(btn_row, "✕ Remove", self._remove_from_queue, danger=True)
        self._btn(btn_row, "🗑 Clear",  self._clear_queue,       danger=True)

        frame = tk.Frame(sec, bg=C["bg"])
        frame.pack(fill="both", expand=True, padx=4, pady=(0, 4))
        sb = tk.Scrollbar(frame, bg=C["panel"])
        self.queue_list = tk.Listbox(
            frame, bg=C["card"], fg=C["text"],
            selectbackground=C["accent"], selectforeground="#000",
            activestyle="none", relief="flat", font=("Courier New", 9),
            yscrollcommand=sb.set
        )
        sb.config(command=self.queue_list.yview)
        sb.pack(side="right", fill="y")
        self.queue_list.pack(side="left", fill="both", expand=True)
        self.queue_list.bind("<Double-Button-1>", lambda _: self._play_selected())

    # ─────────────────────────────────────────────────────────────────────
    #  NETWORK HELP
    # ─────────────────────────────────────────────────────────────────────

    def _copy_ip(self, ip: str):
        self.clipboard_clear()
        self.clipboard_append(ip)
        messagebox.showinfo("Copied!", f"Your IP  {ip}  copied to clipboard.\n\nShare this with friends so they can connect.")

    def _show_network_help(self):
        my_ip = self._my_ip
        port  = self.port_var.get().strip()
        win = tk.Toplevel(self)
        win.title("🌐 Network Help — How to Connect")
        win.geometry("520x480")
        win.configure(bg=C["bg"])
        win.resizable(False, False)

        def section(text, color=C["accent"]):
            tk.Label(win, text=text, bg=C["bg"], fg=color,
                     font=("Courier New", 11, "bold"),
                     anchor="w").pack(fill="x", padx=20, pady=(14, 2))

        def line(text, color=C["text"]):
            tk.Label(win, text=text, bg=C["bg"], fg=color,
                     font=("Courier New", 10), anchor="w",
                     justify="left", wraplength=480).pack(fill="x", padx=28, pady=1)

        tk.Label(win, text="🌐  How to connect over your local network",
                 bg=C["bg"], fg=C["text"],
                 font=("Courier New", 13, "bold")).pack(pady=(18, 4))

        section("Step 1 — On the HOST machine")
        line("Run:  python server.py")

        section("Step 2 — Your LAN IP (this machine)")
        ip_row = tk.Frame(win, bg=C["bg"])
        ip_row.pack(fill="x", padx=28, pady=4)
        tk.Label(ip_row, text=f"  {my_ip}:{port}  ", bg=C["card"], fg=C["gold"],
                 font=("Courier New", 14, "bold"), padx=8, pady=4).pack(side="left")
        tk.Button(ip_row, text="Copy", command=lambda: self._copy_ip(my_ip),
                  bg=C["accent"], fg="#000", relief="flat",
                  font=("Courier New", 10, "bold"), cursor="hand2",
                  padx=8, pady=4).pack(side="left", padx=8)

        section("Step 3 — On EACH other machine")
        line("1. Run:  python client.py")
        line(f"2. Paste the host's IP into the  Server IP  field.")
        line(f"3. Make sure Port is  {port}.")
        line("4. Enter your name and click  Connect.")

        section("✓  All devices must be on the same Wi-Fi / LAN", C["accent"])
        line("Use ZeroTier or Tailscale for cross-network play.", C["muted"])

        tk.Button(win, text="Close", command=win.destroy,
                  bg=C["card"], fg=C["text"], relief="flat",
                  font=("Courier New", 10), cursor="hand2",
                  padx=16, pady=6).pack(pady=16)

    # ─────────────────────────────────────────────────────────────────────
    #  CONNECTION
    # ─────────────────────────────────────────────────────────────────────

    def _my_name(self) -> str:
        return self.connected_name or self.name_var.get().strip() or "Guest"

    def _is_host(self, room: str = None) -> bool:
        """Check if we are the host of the given (or current) room."""
        room = room or self.current_room
        if not room:
            return False
        host = self.room_host.get(room, "")
        return bool(host) and host == self._my_name()

    def _make_queue_id(self, path: str) -> str:
        stamp = time.time_ns()
        base = os.path.basename(path).replace(" ", "_")
        return f"{self._my_name()}_{stamp}_{base}"

    def _resolve_song_path(self, song: dict) -> str | None:
        """Find the best local path for a song dict.

        Priority:
        1. queue_song_paths map (covers both: sender's original path and
           receiver's saved received path — whichever was stored first).
        2. song['path'] if it exists on disk (legacy / local-only mode).
        3. received_songs/<filename>
        4. Library DB scan by filename.
        """
        queue_id = song.get("queue_id", "")
        if queue_id:
            mapped = self.queue_song_paths.get(queue_id, "")
            if mapped and os.path.exists(mapped):
                return mapped

        # Don't blindly use song['path'] from server — it's the *sender's*
        # absolute path and won't exist on other machines. Only use it when
        # we're the sender (i.e. the file actually exists at that path).
        candidate = song.get("path", "")
        if candidate and os.path.exists(candidate):
            return candidate

        filename = song.get("filename", "")
        if filename:
            received = os.path.join(RECEIVED_DIR, filename)
            if os.path.exists(received):
                return received
            target_name = filename.lower()
            for item in db_get_all_songs():
                local_path = item.get("path", "")
                if os.path.exists(local_path) and os.path.basename(local_path).lower() == target_name:
                    return local_path
        return None

    def _toggle_connect(self):
        if self.client.connected:
            self.client.disconnect()
            self.connected_name = ""
            self._server_host = ""
            self.conn_dot.config(text="● Offline", fg=C["danger"])
            self.conn_btn.config(text="Connect")
        else:
            host     = self.host_var.get().strip()
            port_str = self.port_var.get().strip()
            name     = self.name_var.get().strip() or "Guest"

            if not host:
                messagebox.showwarning("No Host",
                    "Enter the server's IP address in the  Server IP  field.")
                return
            try:
                port = int(port_str)
            except ValueError:
                messagebox.showwarning("Bad Port", f"Port must be a number, got: {port_str!r}")
                return

            self.conn_btn.config(text="Connecting…", state="disabled", bg=C["muted"])
            self.conn_dot.config(text="● Connecting…", fg=C["gold"])

            def _do_connect():
                ok = self.client.connect(host, port, name)
                self.after(0, _on_result, ok)

            def _on_result(ok: bool):
                self.conn_btn.config(state="normal", bg=C["accent"])
                if ok:
                    self.connected_name = name
                    self._server_host = host
                    self.conn_dot.config(text="● Online", fg=C["accent"])
                    self.conn_btn.config(text="Disconnect")
                    self.client.send({"type": "set_name", "name": name})
                else:
                    self.connected_name = ""
                    self._server_host = ""
                    self.conn_dot.config(text="● Offline", fg=C["danger"])
                    self.conn_btn.config(text="Connect")
                    messagebox.showerror("Connection Failed",
                        f"Could not connect to  {host}:{port}\n\n"
                        "Things to check:\n"
                        "  • Is server.py running on the host machine?\n"
                        f"  • Is  {host}  the correct IP?\n"
                        "  • Are both devices on the same Wi-Fi / LAN?\n"
                        f"  • Is port {port} allowed through the firewall?")

            threading.Thread(target=_do_connect, daemon=True).start()

    # ─────────────────────────────────────────────────────────────────────
    #  SERVER MESSAGE HANDLER
    # ─────────────────────────────────────────────────────────────────────

    def _create_room_dialog(self):
        if not self.client.connected:
            messagebox.showwarning("Not Connected", "Connect to server first.")
            return
        win = tk.Toplevel(self)
        win.title("Create Room")
        win.geometry("340x200")
        win.configure(bg=C["bg"])
        win.resizable(False, False)
        tk.Label(win, text="Room Name:", bg=C["bg"], fg=C["text"],
                 font=("Courier New", 10)).pack(pady=(16, 2))
        name_var = tk.StringVar()
        tk.Entry(win, textvariable=name_var, bg=C["card"], fg=C["text"],
                 insertbackground=C["accent"], relief="flat",
                 font=("Courier New", 10), width=24).pack()
        tk.Label(win, text="Jam Mode:", bg=C["bg"], fg=C["text"],
                 font=("Courier New", 10)).pack(pady=(12, 2))
        mode_var = tk.IntVar(value=MODE_FREE_FOR_ALL)
        for val, label, desc in [
            (MODE_HOST_ONLY, "Host-Only", "Only host adds songs"),
            (MODE_FREE_FOR_ALL, "Free-For-All", "Everyone adds songs"),
            (MODE_HOST_AUTHORITY, "Host-Authority", "Everyone adds, host removes"),
        ]:
            tk.Radiobutton(win, text=f"{label} ({desc})",
                           variable=mode_var, value=val,
                           bg=C["bg"], fg=C["text"], selectcolor=C["card"],
                           activebackground=C["bg"],
                           font=("Courier New", 9)).pack(anchor="w", padx=16)
        def _create():
            room_name = name_var.get().strip()
            if not room_name:
                messagebox.showwarning("Empty Name", "Enter a room name.", parent=win)
                return
            self.client.send({"type": "create_room", "room": room_name, "mode": mode_var.get()})
            win.destroy()
        tk.Button(win, text="Create", command=_create,
                  bg=C["accent"], fg="#000", relief="flat",
                  font=("Courier New", 10, "bold"), cursor="hand2",
                  padx=12, pady=4).pack(pady=10)

    def _join_room_dialog(self):
        if not self.client.connected:
            messagebox.showwarning("Not Connected", "Connect to server first.")
            return
        room_name = simpledialog.askstring("Join Room", "Room name:", parent=self)
        if room_name and room_name.strip():
            self.client.send({"type": "join_room", "room": room_name.strip()})

    def _leave_current_room(self):
        if not self.current_room or not self.client.connected:
            return
        if self.current_room == "General":
            messagebox.showinfo("Cannot Leave", "You cannot leave the General room.")
            return
        if messagebox.askyesno("Leave Room", f"Leave #{self.current_room}?"):
            self.client.send({"type": "leave_room", "room": self.current_room})
            self._remove_chat_tab(self.current_room)
            self.current_room = "General"

    def _set_mode_dialog(self):
        if not self.current_room or not self.client.connected:
            return
        room = self.current_room
        if not self._is_host(room):
            messagebox.showwarning("Not Host", "Only the room host can change the jam mode.")
            return
        win = tk.Toplevel(self)
        win.title("Set Jam Mode")
        win.geometry("320x180")
        win.configure(bg=C["bg"])
        win.resizable(False, False)
        tk.Label(win, text=f"Jam mode for #{room}:", bg=C["bg"], fg=C["text"],
                 font=("Courier New", 10)).pack(pady=(14, 8))
        mode_var = tk.IntVar(value=self.room_mode.get(room, MODE_FREE_FOR_ALL))
        for val, label, desc in [
            (MODE_HOST_ONLY, "Host-Only", "Only host adds songs"),
            (MODE_FREE_FOR_ALL, "Free-For-All", "Everyone adds songs"),
            (MODE_HOST_AUTHORITY, "Host-Authority", "Everyone adds, host removes"),
        ]:
            tk.Radiobutton(win, text=f"{label} ({desc})",
                           variable=mode_var, value=val,
                           bg=C["bg"], fg=C["text"], selectcolor=C["card"],
                           activebackground=C["bg"],
                           font=("Courier New", 9)).pack(anchor="w", padx=16)
        def _apply():
            self.client.send({"type": "set_mode", "room": room, "mode": mode_var.get()})
            win.destroy()
        tk.Button(win, text="Apply", command=_apply,
                  bg=C["accent"], fg="#000", relief="flat",
                  font=("Courier New", 10, "bold"), cursor="hand2",
                  padx=12, pady=4).pack(pady=10)

    def _on_server_message(self, msg: dict):
        self.after(0, self._handle_msg, msg)

    def _handle_msg(self, msg: dict):
        t = msg.get("type", "")

        if t == "welcome":
            pass

        elif t == "message":
            text = msg.get("text", "")
            if text and "message received" not in text.lower() and self.current_room:
                self._append_chat(self.current_room, "Server", text, is_sys=True)

        elif t == "error":
            messagebox.showerror("Server Error", msg.get("text", ""))

        elif t == "room_list":
            self._update_rooms_list(msg.get("rooms", []))

        elif t == "room_joined":
            room = msg["room"]
            self.current_room = room
            self.client.current_room = room
            self.room_host[room] = msg.get("host", "")
            self.room_mode[room] = msg.get("mode", MODE_FREE_FOR_ALL)
            self._ensure_chat_tab(room)
            self._switch_to_room_tab(room)
            self._update_members(room, msg.get("members", []))
            self._update_room_badge(room)
            self._update_mode_badge(room)
            for entry in msg.get("history", []):
                self._append_chat(room, entry["username"], entry["text"],
                                  ts=entry.get("ts", ""))
            self._append_chat(room, "", f"You joined #{room}", is_sys=True)
            sess = msg.get("session", {})
            self._sync_playlist(room, sess.get("playlist", []))
            self.current_song_by_room[room] = sess.get("current_song")
            if sess.get("current_song"):
                self._sync_load(sess["current_song"])
            if sess.get("playing"):
                self._sync_play(sess.get("position", 0))
            else:
                self._sync_pause(sess.get("position", 0))

        elif t == "room_user_joined":
            room = msg["room"]
            self._update_members(room, msg.get("members", []))
            self._append_chat(room, "", f"{msg['username']} joined", is_sys=True)

        elif t == "room_user_left":
            room = msg["room"]
            self._update_members(room, msg.get("members", []))
            self._append_chat(room, "", f"{msg['username']} left", is_sys=True)

        elif t == "chat":
            room = msg.get("room", self.current_room)
            username = msg.get("username", "")
            # Suppress server echo of our own messages — we already inserted them locally.
            if room and username and username != self._my_name():
                self._ensure_chat_tab(room)
                self._append_chat(room, username, msg["text"],
                                  ts=msg.get("ts", ""))

        elif t == "mode_changed":
            room     = msg.get("room", self.current_room)
            new_mode = msg.get("mode", MODE_FREE_FOR_ALL)
            by       = msg.get("by", "?")
            if room:
                self.room_mode[room] = new_mode
                self._update_mode_badge(room)
                self._append_chat(room, "",
                    f"{by} changed jam mode to: {MODE_NAMES.get(new_mode, new_mode)}",
                    is_sys=True)
        elif t == "room_host_changed":
            room = msg.get("room", self.current_room)
            if room:
                self.room_host[room] = msg.get("host", "")
                self._update_mode_badge(room)
                self._update_members(room, msg.get("members", []))

        elif t == "song_file":
            self._receive_song_file(msg)

        elif t == "play":
            if not self._ignore_sync:
                self._sync_play(msg.get("position", 0))

        elif t == "pause":
            if not self._ignore_sync:
                self._sync_pause(msg.get("position", 0))

        elif t == "seek":
            if not self._ignore_sync:
                self.player.seek(msg.get("position", 0))

        elif t == "load_song":
            song = msg.get("song", {})
            room = msg.get("room", self.current_room)
            if room:
                self.current_song_by_room[room] = song
            self._sync_load(song)
            if room:
                self._append_chat(room, "",
                    f"{msg.get('by')} loaded: {song.get('name', song.get('filename', 'song'))}",
                    is_sys=True)

        elif t == "update_playlist":
            room = msg.get("room", self.current_room)
            if room:
                self._sync_playlist(room, msg.get("playlist", []))

        elif t == "next_song":
            self._next_song(broadcast=False)

        elif t == "prev_song":
            self._prev_song(broadcast=False)

        elif t == "disconnected":
            self.connected_name = ""
            self._server_host = ""
            self.conn_dot.config(text="● Offline", fg=C["danger"])
            self.conn_btn.config(text="Connect")
            if self.current_room:
                self._append_chat(self.current_room, "", "Lost connection.", is_sys=True)

    # ─────────────────────────────────────────────────────────────────────
    #  FILE TRANSFER — SEND
    # ─────────────────────────────────────────────────────────────────────

    def _queue_song_to_jam(self, path: str, name: str, artist: str):
        """Send a queued song file to the server so the whole room receives it."""
        if not self.client.connected or not self.current_room:
            return None
        if not os.path.exists(path):
            messagebox.showerror("File Not Found", f"Cannot find:\n{path}")
            return None
        file_size = os.path.getsize(path)
        if file_size > 20 * 1024 * 1024:
            if not messagebox.askyesno(
                "Large File",
                f"'{name}' is {file_size // (1024*1024)} MB.\nUploading large files may be slow. Continue?",
            ):
                return None

        queue_id = self._make_queue_id(path)
        # Store our OWN original path immediately. This means _resolve_song_path
        # will always find it for us without ever looking at received_songs.
        self.queue_song_paths[queue_id] = path

        def _do_upload():
            try:
                with open(path, "rb") as f:
                    raw = f.read()
                b64 = base64.b64encode(raw).decode("ascii")
                self.after(0, lambda: self._append_chat(
                    self.current_room or "", "", f"Sending '{name}' to the room queue...", is_sys=True
                ))
                self.client.send({
                    "type": "queue_song",
                    "room": self.current_room,
                    "queue_id": queue_id,
                    "name": name or os.path.splitext(os.path.basename(path))[0],
                    "filename": os.path.basename(path),
                    "artist": artist,
                    "data": b64,
                })
            except Exception as e:
                self.after(0, lambda: messagebox.showerror("Upload Error", str(e)))

        threading.Thread(target=_do_upload, daemon=True).start()
        return queue_id

    def _receive_song_file(self, msg: dict):
        """Save a received song to disk, add to DB and library.
        If we are the one who sent this song, we already have it locally —
        just make sure queue_song_paths is set and refresh."""
        queue_id = msg.get("queue_id", "")
        filename = msg.get("filename", "received.mp3")
        artist = msg.get("artist", "")
        b64data = msg.get("data", "")
        by = msg.get("by", "?")
        room = msg.get("room", self.current_room)

        # If we already have this queue_id mapped to a local path, we're the sender.
        # Just refresh the library and notify — no re-save needed.
        if queue_id and queue_id in self.queue_song_paths:
            existing_path = self.queue_song_paths[queue_id]
            if os.path.exists(existing_path):
                self.after(0, self._on_song_received, room, by, filename,
                           existing_path, queue_id)
                return

        if not b64data:
            return

        def _do_save():
            try:
                raw = base64.b64decode(b64data)
                save_path = os.path.join(RECEIVED_DIR, filename)
                base, ext = os.path.splitext(filename)
                counter = 1
                while os.path.exists(save_path):
                    with open(save_path, "rb") as existing_file:
                        existing = existing_file.read(64)
                    if existing == raw[:64]:
                        break
                    save_path = os.path.join(RECEIVED_DIR, f"{base}_{counter}{ext}")
                    counter += 1
                with open(save_path, "wb") as f:
                    f.write(raw)
                if queue_id:
                    self.queue_song_paths[queue_id] = save_path
                db_insert_song(os.path.splitext(filename)[0], artist, save_path)
                self.after(0, self._on_song_received, room, by, filename, save_path, queue_id)
            except Exception as e:
                self.after(0, lambda: log.error("Save received song: %s", e))

        threading.Thread(target=_do_save, daemon=True).start()

    def _on_song_received(self, room, by, filename, save_path, queue_id=""):
        """Called on main thread after a received file is saved."""
        self._refresh_library()
        if room:
            self._append_chat(room, "", f"{by} shared '{filename}' - added to your library!", is_sys=True)
            current_song = self.current_song_by_room.get(room)
            if current_song and current_song.get("queue_id") == queue_id:
                self._sync_load(current_song)

    def _sync_load(self, song: dict):
        """Load a synced queue item using its local received path."""
        if not song:
            return
        local_path = self._resolve_song_path(song)
        if not local_path:
            display_name = song.get("name") or os.path.splitext(song.get("filename", "song"))[0]
            self.now_playing_lbl.config(text=f"Syncing: {display_name}")
            self.artist_lbl.config(text="Waiting for file transfer...")
            self._scrub_set(0)
            return
        self.player.load(local_path)
        if song.get("queue_id"):
            self.queue_song_paths[song["queue_id"]] = local_path
        self.now_playing_lbl.config(text=song.get("name", os.path.splitext(os.path.basename(local_path))[0]))
        self.artist_lbl.config(text=song.get("artist", ""))
        if self.player.duration:
            self._scrub_set_max(self.player.duration)
        self._scrub_set(0)

    def _sync_play(self, position: float):
        self.player.play(position)
        self.play_btn.config(text="Pause")

    def _sync_pause(self, position: float):
        self.player.pause()
        self.player._offset = position
        self.player._play_wall = None
        self.play_btn.config(text="Play")

    def _sync_playlist(self, room: str, pl: list):
        self.playlists[room] = pl
        if room == self.current_room:
            self._refresh_queue_ui()

    def _toggle_play(self):
        if self.player.playing:
            self.player.pause()
            self.play_btn.config(text="▶")
            if self.client.connected:
                self._ignore_sync = True
                self.client.send({"type": "pause", "position": self.player.position})
                self.after(300, lambda: setattr(self, "_ignore_sync", False))
        else:
            self.player.resume()
            self.play_btn.config(text="⏸")
            if self.client.connected:
                self._ignore_sync = True
                self.client.send({"type": "play", "position": self.player.position})
                self.after(300, lambda: setattr(self, "_ignore_sync", False))

    # ── Canvas Scrubber ───────────────────────────────────────────────────

    def _scrub_draw(self, _=None):
        c = self._scrub_canvas
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 2:
            return
        c.delete("all")
        cy = h // 2
        c.create_rectangle(0, cy - 2, w, cy + 2, fill=C["border"], outline="")
        ratio  = self._scrub_val / max(self._scrub_max, 0.001)
        fill_x = int(ratio * w)
        if fill_x > 0:
            c.create_rectangle(0, cy - 2, fill_x, cy + 2, fill=C["accent"], outline="")
        tx = max(6, min(fill_x, w - 6))
        c.create_oval(tx - 6, cy - 6, tx + 6, cy + 6, fill=C["accent"], outline="")

    def _scrub_x_to_pos(self, x: int) -> float:
        w = self._scrub_canvas.winfo_width()
        return max(0.0, min(1.0, x / max(w, 1))) * self._scrub_max

    def _scrub_press(self, ev):
        self._scrub_dragging = True
        self._scrub_val = self._scrub_x_to_pos(ev.x)
        self._scrub_draw()

    def _scrub_drag(self, ev):
        if not self._scrub_dragging:
            return
        self._scrub_val = self._scrub_x_to_pos(ev.x)
        self.time_lbl.config(text=self._fmt(self._scrub_val))
        self._scrub_draw()

    def _scrub_release(self, ev):
        if not self._scrub_dragging:
            return
        self._scrub_dragging = False
        pos = self._scrub_x_to_pos(ev.x)
        self._scrub_val = pos
        self._on_seek(pos)
        self._scrub_draw()

    def _scrub_set(self, pos: float):
        if not self._scrub_dragging:
            self._scrub_val = pos
            self._scrub_draw()

    def _scrub_set_max(self, dur: float):
        self._scrub_max = max(dur, 0.001)
        self._scrub_draw()

    def _on_seek(self, pos: float):
        self.player.seek(pos)
        if self.client.connected:
            self.client.send({"type": "seek", "position": pos})

    def _on_volume(self, val):
        if AUDIO_AVAILABLE:
            pygame.mixer.music.set_volume(float(val))

    # ─────────────────────────────────────────────────────────────────────
    #  PLAYLIST / QUEUE
    # ─────────────────────────────────────────────────────────────────────

    def _play_song_at(self, idx: int):
        pl = self._current_playlist()
        if idx < 0 or idx >= len(pl):
            return
        if self.current_room:
            self.current_idx[self.current_room] = idx
        song = pl[idx]
        path = self._resolve_song_path(song)
        if not path:
            messagebox.showwarning("Song Not Ready",
                "This song is still syncing. Try again in a moment.")
            return
        self.player.load(path)
        self.player.play(0)
        self.current_song_by_room[self.current_room] = song
        self.now_playing_lbl.config(text=song.get("name", os.path.basename(path)))
        self.artist_lbl.config(text=song.get("artist", ""))
        self.play_btn.config(text="⏸")
        if self.player.duration:
            self._scrub_set_max(self.player.duration)
        self._scrub_set(0)
        if self.client.connected:
                self.client.send({"type": "load_song",
                                  "queue_id": song.get("queue_id", ""),
                                  "name": song.get("name", ""),
                                  "artist": song.get("artist", ""),
                                  "filename": song.get("filename", ""),
                                  "room": self.current_room})
                self.client.send({"type": "play", "position": 0})

    def _play_selected(self):
        sel = self.queue_list.curselection()
        if sel:
            self._play_song_at(sel[0])

    def _next_song(self, broadcast=True):
        nxt = self._current_idx() + 1
        if nxt < len(self._current_playlist()):
            self._play_song_at(nxt)
        if broadcast and self.client.connected:
            self.client.send({"type": "next_song"})

    def _prev_song(self, broadcast=True):
        prv = self._current_idx() - 1
        if prv >= 0:
            self._play_song_at(prv)
        if broadcast and self.client.connected:
            self.client.send({"type": "prev_song"})

    # ─────────────────────────────────────────────────────────────────────
    #  LIBRARY
    # ─────────────────────────────────────────────────────────────────────

    def _menu_open_folder(self):
        folder = filedialog.askdirectory(title="Select Music Folder")
        if not folder:
            return
        exts  = (".mp3", ".wav", ".ogg", ".flac", ".m4a")
        count = 0
        for fname in os.listdir(folder):
            if fname.lower().endswith(exts):
                name = os.path.splitext(fname)[0]
                db_insert_song(name, "", os.path.join(folder, fname))
                count += 1
        self._refresh_library()
        messagebox.showinfo("Folder Loaded", f"Added {count} songs.")

    def _menu_add_songs(self):
        paths = filedialog.askopenfilenames(
            title="Select Songs",
            filetypes=[("Audio Files", "*.mp3 *.wav *.ogg *.flac *.m4a"), ("All", "*.*")]
        )
        for p in paths:
            name = os.path.splitext(os.path.basename(p))[0]
            db_insert_song(name, "", p)
        self._refresh_library()

    def _menu_save_playlist(self):
        path = filedialog.asksaveasfilename(defaultextension=".txt")
        if path:
            with open(path, "w") as f:
                for s in self._current_playlist():
                    f.write(s.get("path", "") + "\n")
            messagebox.showinfo("Saved", "Playlist saved.")

    def _add_to_playlist(self):
        if not self.current_room:
            return
        # Check permissions
        room = self.current_room
        mode = self.room_mode.get(room, MODE_FREE_FOR_ALL)
        if mode == MODE_HOST_ONLY and not self._is_host(room):
            messagebox.showwarning("Not Allowed",
                "Only the host can add songs in this room (Host-Only mode).")
            return
        sels = self.lib_list.curselection()
        songs = db_get_all_songs()
        for i in sels:
            if i < len(songs):
                s = songs[i]
                if self.client.connected:
                    self._queue_song_to_jam(s["path"], s["name"], s["artist"])
                else:
                    queue_id = self._make_queue_id(s["path"])
                    self.queue_song_paths[queue_id] = s["path"]
                    pl = self.playlists.setdefault(room, [])
                    pl.append({
                        "queue_id": queue_id,
                        "filename": os.path.basename(s["path"]),
                        "name": s["name"],
                        "artist": s["artist"],
                        "added_by": my_name,
                    })
        self._refresh_queue_ui()

    def _remove_from_library(self):
        sels = self.lib_list.curselection()
        songs = db_get_all_songs()
        for i in reversed(sels):
            if i < len(songs):
                db_delete_song(songs[i]["id"])
        self._refresh_library()

    def _remove_from_queue(self):
        if not self.current_room:
            return
        sel = self.queue_list.curselection()
        if not sel:
            return
        idx     = sel[0]
        room    = self.current_room
        mode    = self.room_mode.get(room, MODE_FREE_FOR_ALL)
        my_name = self._my_name()
        host    = self.room_host.get(room, "")

        # Permission check
        if mode in (MODE_HOST_ONLY, MODE_HOST_AUTHORITY) and not self._is_host(room):
            messagebox.showwarning("Not Allowed",
                "Only the host can remove songs in this mode.")
            return

        if self.client.connected:
            # Let server handle it (authority-aware)
            self.client.send({"type": "remove_queue_item",
                               "index": idx, "room": room})
        else:
            pl = self.playlists.get(room, [])
            if 0 <= idx < len(pl):
                pl.pop(idx)
            self._refresh_queue_ui()

    def _clear_queue(self):
        if not self.current_room:
            return
        room    = self.current_room
        mode    = self.room_mode.get(room, MODE_FREE_FOR_ALL)
        my_name = self._my_name()
        host    = self.room_host.get(room, "")
        if mode in (MODE_HOST_ONLY, MODE_HOST_AUTHORITY) and not self._is_host(room):
            messagebox.showwarning("Not Allowed",
                "Only the host can clear the queue in this mode.")
            return
        if messagebox.askyesno("Clear Queue", "Remove all songs?"):
            self.playlists[room] = []
            self.current_idx[room] = -1
            self._refresh_queue_ui()
            if self.client.connected:
                self.client.send({"type": "clear_queue", "room": room})

    def _refresh_library(self):
        self.lib_list.delete(0, "end")
        self._db_songs_data = db_get_all_songs()
        for s in self._db_songs_data:
            self.lib_list.insert("end",
                f"🎵 {s['name']}  {('— '+s['artist']) if s['artist'] else ''}")

    def _refresh_queue_ui(self):
        self.queue_list.delete(0, "end")
        pl  = self._current_playlist()
        idx = self._current_idx()
        for i, s in enumerate(pl):
            mark = "▶" if i == idx else " "
            self.queue_list.insert("end", f"{mark} {s['name']}")

    # ─────────────────────────────────────────────────────────────────────
    #  DATABASE WINDOW
    # ─────────────────────────────────────────────────────────────────────

    def _open_db_window(self, tab=0):
        win = tk.Toplevel(self)
        win.title("MusicJam — Database Manager")
        win.geometry("600x500")
        win.configure(bg=C["bg"])

        nb = ttk.Notebook(win)
        nb.pack(fill="both", expand=True, padx=8, pady=8)

        st = tk.Frame(nb, bg=C["bg"])
        nb.add(st, text="  Songs  ")
        self._build_songs_db_tab_in(st)

        ut = tk.Frame(nb, bg=C["bg"])
        nb.add(ut, text="  Users  ")
        self._build_users_db_tab_in(ut)

        nb.select(tab)

    def _build_songs_db_tab_in(self, parent):
        fields = [("Name", "_db_song_name"), ("Artist", "_db_song_artist"),
                  ("Path", "_db_song_path")]
        for lbl, vn in fields:
            row = tk.Frame(parent, bg=C["bg"])
            row.pack(fill="x", padx=8, pady=2)
            tk.Label(row, text=lbl+":", bg=C["bg"], fg=C["muted"],
                     font=("Courier New", 9), width=7, anchor="w").pack(side="left")
            v = tk.StringVar()
            setattr(self, vn, v)
            tk.Entry(row, textvariable=v, bg=C["card"], fg=C["text"],
                     insertbackground=C["accent"], relief="flat",
                     font=("Courier New", 9)).pack(side="left", fill="x", expand=True)

        btn_row = tk.Frame(parent, bg=C["bg"])
        btn_row.pack(fill="x", padx=8, pady=4)
        self._btn(btn_row, "Insert",  self._db_insert_song)
        self._btn(btn_row, "Update",  self._db_update_song)
        self._btn(btn_row, "Delete",  self._db_delete_song, danger=True)
        self._btn(btn_row, "Refresh", self._refresh_library)

        frame = tk.Frame(parent, bg=C["bg"])
        frame.pack(fill="both", expand=True, padx=8, pady=4)
        sb = tk.Scrollbar(frame)
        self.db_songs_list = tk.Listbox(
            frame, bg=C["card"], fg=C["text"],
            selectbackground=C["accent"], selectforeground="#000",
            activestyle="none", relief="flat", font=("Courier New", 9),
            yscrollcommand=sb.set
        )
        sb.config(command=self.db_songs_list.yview)
        sb.pack(side="right", fill="y")
        self.db_songs_list.pack(side="left", fill="both", expand=True)
        self.db_songs_list.bind("<<ListboxSelect>>", self._db_song_selected)
        self._refresh_db_songs_list()

    def _build_users_db_tab_in(self, parent):
        fields = [("Name", "_db_user_name"), ("Age", "_db_user_age"),
                  ("Email", "_db_user_email")]
        for lbl, vn in fields:
            row = tk.Frame(parent, bg=C["bg"])
            row.pack(fill="x", padx=8, pady=2)
            tk.Label(row, text=lbl+":", bg=C["bg"], fg=C["muted"],
                     font=("Courier New", 9), width=7, anchor="w").pack(side="left")
            v = tk.StringVar()
            setattr(self, vn, v)
            tk.Entry(row, textvariable=v, bg=C["card"], fg=C["text"],
                     insertbackground=C["accent"], relief="flat",
                     font=("Courier New", 9)).pack(side="left", fill="x", expand=True)

        btn_row = tk.Frame(parent, bg=C["bg"])
        btn_row.pack(fill="x", padx=8, pady=4)
        self._btn(btn_row, "Insert",  self._db_insert_user)
        self._btn(btn_row, "Update",  self._db_update_user)
        self._btn(btn_row, "Delete",  self._db_delete_user, danger=True)
        self._btn(btn_row, "Refresh", self._refresh_users_db)

        frame = tk.Frame(parent, bg=C["bg"])
        frame.pack(fill="both", expand=True, padx=8, pady=4)
        sb = tk.Scrollbar(frame)
        self.db_users_list = tk.Listbox(
            frame, bg=C["card"], fg=C["text"],
            selectbackground=C["accent"], selectforeground="#000",
            activestyle="none", relief="flat", font=("Courier New", 9),
            yscrollcommand=sb.set
        )
        sb.config(command=self.db_users_list.yview)
        sb.pack(side="right", fill="y")
        self.db_users_list.pack(side="left", fill="both", expand=True)
        self.db_users_list.bind("<<ListboxSelect>>", self._db_user_selected)
        self._refresh_users_db()

    def _refresh_db_songs_list(self):
        self._db_songs_data = db_get_all_songs()
        try:
            self.db_songs_list.delete(0, "end")
            for s in self._db_songs_data:
                self.db_songs_list.insert("end", f"[{s['id']}] {s['name']} | {s['artist']}")
        except Exception:
            pass

    def _refresh_users_db(self):
        self._db_users_data = db_get_all_users()
        try:
            self.db_users_list.delete(0, "end")
            for u in self._db_users_data:
                self.db_users_list.insert("end", f"[{u['id']}] {u['name']} | {u['email']}")
        except Exception:
            pass

    def _db_insert_song(self):
        n = getattr(self, "_db_song_name",   tk.StringVar()).get().strip()
        a = getattr(self, "_db_song_artist", tk.StringVar()).get().strip()
        p = getattr(self, "_db_song_path",   tk.StringVar()).get().strip()
        if not n or not p:
            messagebox.showwarning("Input Error", "Name and Path required.")
            return
        if db_insert_song(n, a, p):
            messagebox.showinfo("Inserted", f"'{n}' added.")
            self._refresh_library()
            self._refresh_db_songs_list()
        else:
            messagebox.showerror("Error", "Insert failed.")

    def _db_update_song(self):
        sel = getattr(self, "db_songs_list", None)
        if sel is None:
            return
        sels = sel.curselection()
        if not sels:
            messagebox.showwarning("No Selection", "Select a song.")
            return
        s = self._db_songs_data[sels[0]]
        n = getattr(self, "_db_song_name",   tk.StringVar()).get().strip() or s["name"]
        a = getattr(self, "_db_song_artist", tk.StringVar()).get().strip() or s["artist"]
        if db_update_song(s["id"], n, a):
            messagebox.showinfo("Updated", "Song updated.")
            self._refresh_library()
            self._refresh_db_songs_list()
        else:
            messagebox.showerror("Error", "Update failed.")

    def _db_delete_song(self):
        sel = getattr(self, "db_songs_list", None)
        if sel is None:
            return
        sels = sel.curselection()
        if not sels:
            messagebox.showwarning("No Selection", "Select a song.")
            return
        s = self._db_songs_data[sels[0]]
        if messagebox.askyesno("Delete", f"Delete '{s['name']}'?"):
            if db_delete_song(s["id"]):
                messagebox.showinfo("Deleted", "Song deleted.")
                self._refresh_library()
                self._refresh_db_songs_list()
            else:
                messagebox.showerror("Error", "Delete failed.")

    def _db_song_selected(self, _):
        sel = getattr(self, "db_songs_list", None)
        if sel is None:
            return
        sels = sel.curselection()
        if sels and sels[0] < len(self._db_songs_data):
            s = self._db_songs_data[sels[0]]
            getattr(self, "_db_song_name",   tk.StringVar()).set(s["name"])
            getattr(self, "_db_song_artist", tk.StringVar()).set(s["artist"])
            getattr(self, "_db_song_path",   tk.StringVar()).set(s["path"])

    def _db_insert_user(self):
        n = getattr(self, "_db_user_name",  tk.StringVar()).get().strip()
        a = getattr(self, "_db_user_age",   tk.StringVar()).get().strip()
        e = getattr(self, "_db_user_email", tk.StringVar()).get().strip()
        if not n or not e:
            messagebox.showwarning("Input Error", "Name and Email required.")
            return
        try:
            age = int(a) if a else 0
        except ValueError:
            messagebox.showwarning("Input Error", "Age must be a number.")
            return
        if db_insert_user(n, age, e):
            messagebox.showinfo("Inserted", f"User '{n}' added.")
            self._refresh_users_db()
        else:
            messagebox.showerror("Error", "Insert failed (email may exist).")

    def _db_update_user(self):
        sel = getattr(self, "db_users_list", None)
        if sel is None:
            return
        sels = sel.curselection()
        if not sels:
            messagebox.showwarning("No Selection", "Select a user.")
            return
        u = self._db_users_data[sels[0]]
        n = getattr(self, "_db_user_name",  tk.StringVar()).get().strip() or u["name"]
        e = getattr(self, "_db_user_email", tk.StringVar()).get().strip() or u["email"]
        a = getattr(self, "_db_user_age",   tk.StringVar()).get().strip()
        age = int(a) if a else (u["age"] or 0)
        if db_update_user(u["id"], n, age, e):
            messagebox.showinfo("Updated", "User updated.")
            self._refresh_users_db()
        else:
            messagebox.showerror("Error", "Update failed.")

    def _db_delete_user(self):
        sel = getattr(self, "db_users_list", None)
        if sel is None:
            return
        sels = sel.curselection()
        if not sels:
            messagebox.showwarning("No Selection", "Select a user.")
            return
        u = self._db_users_data[sels[0]]
        if messagebox.askyesno("Delete", f"Delete '{u['name']}'?"):
            if db_delete_user(u["id"]):
                messagebox.showinfo("Deleted", "User deleted.")
                self._refresh_users_db()
            else:
                messagebox.showerror("Error", "Delete failed.")

    def _db_user_selected(self, _):
        sel = getattr(self, "db_users_list", None)
        if sel is None:
            return
        sels = sel.curselection()
        if sels and sels[0] < len(self._db_users_data):
            u = self._db_users_data[sels[0]]
            getattr(self, "_db_user_name",  tk.StringVar()).set(u["name"])
            getattr(self, "_db_user_age",   tk.StringVar()).set(str(u["age"] or ""))
            getattr(self, "_db_user_email", tk.StringVar()).set(u["email"] or "")

    # ─────────────────────────────────────────────────────────────────────
    #  MISSING HELPERS
    # ─────────────────────────────────────────────────────────────────────

    def _room_color(self, room_name: str) -> str:
        if room_name not in self.room_colors:
            idx = len(self.room_colors) % len(ROOM_COLORS)
            self.room_colors[room_name] = ROOM_COLORS[idx]
        return self.room_colors[room_name]

    def _current_playlist(self) -> list:
        return self.playlists.get(self.current_room, []) if self.current_room else []

    def _current_idx(self) -> int:
        return self.current_idx.get(self.current_room, -1) if self.current_room else -1

    def _update_rooms_list(self, rooms: list):
        self.rooms_list.delete(0, "end")
        for r in rooms:
            name = r.get("name", r) if isinstance(r, dict) else r
            mode = r.get("mode", 0) if isinstance(r, dict) else 0
            host = r.get("host", "") if isinstance(r, dict) else ""
            members = r.get("members", []) if isinstance(r, dict) else []
            # Server may send members as a count (int) or as a list
            member_count = members if isinstance(members, int) else len(members)
            mode_sym = {MODE_HOST_ONLY: "🔒", MODE_FREE_FOR_ALL: "🎵",
                        MODE_HOST_AUTHORITY: "⚡"}.get(mode, "")
            self.rooms_list.insert("end", f"{mode_sym} {name}  [{member_count}]")

    def _update_members(self, room: str, members):
        if room != self.current_room:
            return
        self.members_list.delete(0, "end")
        if isinstance(members, int):
            # Server sent a count only — just show placeholder
            self.members_list.insert("end", f"  ({members} members)")
            return
        host = self.room_host.get(room, "")
        for m in members:
            prefix = "★ " if m == host else "  "
            self.members_list.insert("end", f"{prefix}{m}")

    def _update_room_badge(self, room: str):
        color = self._room_color(room)
        self.room_badge.config(text=f"#{room}", fg=color)

    def _update_mode_badge(self, room: str):
        mode = self.room_mode.get(room, 0)
        host = self.room_host.get(room, "")
        mode_name = MODE_NAMES.get(mode, "")
        color = MODE_COLORS.get(mode, C["muted"])
        is_host = self._is_host(room)
        host_tag = " [HOST]" if is_host else f" (host: {host})"
        self.mode_badge.config(text=f"[{mode_name}{host_tag}]", fg=color)

    def _send_chat(self):
        if not self.current_room or not self.client.connected:
            return
        text = self.chat_entry.get().strip()
        if not text:
            return
        self.chat_entry.delete(0, "end")
        # Optimistically insert locally so same-machine host sees it immediately
        self._append_chat(self.current_room, self._my_name(), text)
        self.client.send({
            "type": "chat",
            "room": self.current_room,
            "text": text,
        })

    # ─────────────────────────────────────────────────────────────────────
    #  TICK + MISC
    # ─────────────────────────────────────────────────────────────────────

    def _tick(self):
        if self.player.playing:
            pos = self.player.position
            dur = self.player.duration or 1.0
            self._scrub_set(min(pos, dur))
            self.time_lbl.config(text=self._fmt(pos))
            self.dur_lbl.config(text=self._fmt(dur))
            if dur > 0 and pos >= dur:
                self._next_song()
        self._progress_after = self.after(33, self._tick)

    @staticmethod
    def _fmt(s: float) -> str:
        s = int(s)
        return f"{s//60}:{s%60:02d}"

    def _show_about(self):
        messagebox.showinfo("About MusicJam",
            "MusicJam v3 — Offline Spotify Jam with Group Chats\n\n"
            "New in v3:\n"
            "  • Jam modes: Host-Only / Free-For-All / Host-Authority\n"
            "  • Real song file transfer — songs are shared to all\n"
            "  • Chat fix — same-machine clients see their messages\n\n"
            "Built with Python · Tkinter · Sockets · SQLite")

    def _on_close(self):
        if messagebox.askyesno("Exit", "Exit MusicJam?"):
            if self.client.connected:
                self.client.disconnect()
            self.player.stop()
            if self._progress_after:
                self.after_cancel(self._progress_after)
            self.destroy()


# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    MusicJamApp().mainloop()
