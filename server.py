"""
MusicJam Server v3 - multi-client socket server with room-based chat and sync.
"""

import json
import logging
import socket
import threading
import time

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("MusicJamServer")

HOST = "0.0.0.0"
PORT = 8080

MODE_HOST_ONLY = 1
MODE_FREE_FOR_ALL = 2
MODE_HOST_AUTHORITY = 3

MODE_NAMES = {
    MODE_HOST_ONLY: "Host-Only",
    MODE_FREE_FOR_ALL: "Free-For-All",
    MODE_HOST_AUTHORITY: "Host-Authority",
}

DEFAULT_ROOM = "General"
master_lock = threading.Lock()

# sock -> {"username": str, "room": str | None}
clients: dict[socket.socket, dict] = {}

# room_name -> room dict
rooms: dict[str, dict] = {}


def _make_room(host: str = "") -> dict:
    return {
        "members": set(),
        "history": [],
        "host": host,
        "mode": MODE_FREE_FOR_ALL,
        "queued_files": {},
        "session": {
            "current_song": None,
            "position": 0.0,
            "playing": False,
            "started_at": None,
            "playlist": [],
        },
    }


def _ensure_room(name: str, host: str = ""):
    if name not in rooms:
        rooms[name] = _make_room(host)
        log.info("Room created: '%s'  host=%r", name, host)


def send_json(sock: socket.socket, obj: dict):
    try:
        sock.sendall((json.dumps(obj) + "\n").encode())
    except OSError:
        pass


def room_broadcast(room_name: str, obj: dict, exclude: socket.socket | None = None):
    with master_lock:
        room = rooms.get(room_name)
        if room is None:
            return
        targets = list(room["members"])
    for sock in targets:
        if sock is not exclude:
            send_json(sock, obj)


def room_broadcast_all(room_name: str, obj: dict):
    room_broadcast(room_name, obj, exclude=None)


def room_members_names(room_name: str) -> list[str]:
    with master_lock:
        room = rooms.get(room_name)
        if room is None:
            return []
        return [clients[s]["username"] for s in room["members"] if s in clients]


def room_session_position(room_name: str) -> float:
    sess = rooms[room_name]["session"]
    if sess["playing"] and sess["started_at"]:
        return sess["position"] + (time.time() - sess["started_at"])
    return sess["position"]


def _room_list_payload() -> list[dict]:
    with master_lock:
        return [
            {
                "name": name,
                "members": len(room["members"]),
                "host": room.get("host", ""),
                "mode": room.get("mode", MODE_FREE_FOR_ALL),
                "mode_name": MODE_NAMES.get(room.get("mode", MODE_FREE_FOR_ALL), ""),
            }
            for name, room in rooms.items()
        ]


def _broadcast_room_list_to_all():
    payload = {"type": "room_list", "rooms": _room_list_payload()}
    with master_lock:
        targets = list(clients.keys())
    for sock in targets:
        send_json(sock, payload)


def _current_room(conn: socket.socket) -> str | None:
    with master_lock:
        return clients.get(conn, {}).get("room")


def _queue_file_payload(room_name: str, item: dict) -> dict | None:
    with master_lock:
        room = rooms.get(room_name)
        if room is None:
            return None
        file_info = room["queued_files"].get(item["queue_id"])
    if file_info is None:
        return None
    return {
        "type": "song_file",
        "room": room_name,
        "queue_id": item["queue_id"],
        "filename": item.get("filename", ""),
        "name": item.get("name", ""),
        "artist": item.get("artist", ""),
        "by": item.get("added_by", ""),
        "data": file_info["data"],
    }


def _send_room_queue_files(conn: socket.socket, room_name: str):
    with master_lock:
        room = rooms.get(room_name)
        if room is None:
            return
        playlist = list(room["session"]["playlist"])
    for item in playlist:
        payload = _queue_file_payload(room_name, item)
        if payload:
            send_json(conn, payload)


def _maybe_assign_new_host(room_name: str):
    with master_lock:
        room = rooms.get(room_name)
        if room is None:
            return
        host = room.get("host", "")
        members = [clients[s]["username"] for s in room["members"] if s in clients]
        if host and host in members:
            return
        new_host = members[0] if members else ""
        if new_host == host:
            return
        room["host"] = new_host
    _broadcast_room_list_to_all()


def _can_add_song(room_name: str, username: str) -> tuple[bool, str]:
    with master_lock:
        room = rooms.get(room_name)
        if room is None:
            return False, "Room not found."
        mode = room.get("mode", MODE_FREE_FOR_ALL)
        host = room.get("host", "")
    if mode == MODE_HOST_ONLY and username != host:
        return False, "Only the host can add songs in this room."
    return True, ""


def _can_remove_song(room_name: str, username: str) -> tuple[bool, str]:
    with master_lock:
        room = rooms.get(room_name)
        if room is None:
            return False, "Room not found."
        mode = room.get("mode", MODE_FREE_FOR_ALL)
        host = room.get("host", "")
    if mode in (MODE_HOST_ONLY, MODE_HOST_AUTHORITY) and username != host:
        return False, "Only the host can remove songs in this room."
    return True, ""


def _join_room(conn: socket.socket, username: str, room_name: str):
    with master_lock:
        old_room = clients.get(conn, {}).get("room")
        if old_room and old_room in rooms:
            rooms[old_room]["members"].discard(conn)
        _ensure_room(room_name)
        rooms[room_name]["members"].add(conn)
        if conn in clients:
            clients[conn]["room"] = room_name
        sess = dict(rooms[room_name]["session"])
        sess["playlist"] = list(rooms[room_name]["session"]["playlist"])
        history = list(rooms[room_name]["history"])
        members = [clients[s]["username"] for s in rooms[room_name]["members"] if s in clients]
        sess["position"] = room_session_position(room_name)
        host = rooms[room_name].get("host", "")
        mode = rooms[room_name].get("mode", MODE_FREE_FOR_ALL)

    if old_room and old_room != room_name:
        room_broadcast(old_room, {
            "type": "room_user_left",
            "room": old_room,
            "username": username,
            "members": room_members_names(old_room),
        })
        _maybe_assign_new_host(old_room)

    send_json(conn, {
        "type": "room_joined",
        "room": room_name,
        "session": sess,
        "history": history,
        "members": members,
        "host": host,
        "mode": mode,
        "mode_name": MODE_NAMES.get(mode, ""),
    })
    _send_room_queue_files(conn, room_name)
    room_broadcast(room_name, {
        "type": "room_user_joined",
        "room": room_name,
        "username": username,
        "members": room_members_names(room_name),
    }, exclude=conn)


def _leave_room(conn: socket.socket, username: str, room_name: str):
    with master_lock:
        if room_name in rooms:
            rooms[room_name]["members"].discard(conn)
        if conn in clients:
            clients[conn]["room"] = None
    room_broadcast(room_name, {
        "type": "room_user_left",
        "room": room_name,
        "username": username,
        "members": room_members_names(room_name),
    })
    _maybe_assign_new_host(room_name)


def _append_history(room_name: str, username: str, text: str, ts: str):
    with master_lock:
        room = rooms.get(room_name)
        if room is None:
            return
        room["history"].append({"username": username, "text": text, "ts": ts})
        if len(room["history"]) > 100:
            room["history"].pop(0)


def _find_queue_item(room_name: str, queue_id: str) -> dict | None:
    with master_lock:
        room = rooms.get(room_name)
        if room is None:
            return None
        for item in room["session"]["playlist"]:
            if item.get("queue_id") == queue_id:
                return dict(item)
        current_song = room["session"].get("current_song")
        if current_song and current_song.get("queue_id") == queue_id:
            return dict(current_song)
    return None


def handle_client(conn: socket.socket, addr: tuple):
    log.info("New connection: %s:%s", *addr)
    send_json(conn, {"type": "welcome", "message": "Welcome to MusicJam Server!"})
    send_json(conn, {"type": "request_name"})

    buf = ""
    try:
        while True:
            chunk = conn.recv(65536).decode(errors="replace")
            if not chunk:
                break
            buf += chunk
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                with master_lock:
                    username = clients.get(conn, {}).get("username", f"Guest-{addr[1]}")
                if msg.get("type") == "queue_song":
                    log.info("[%s] queue_song: %s (%d bytes b64)",
                             username, msg.get("filename", "?"), len(msg.get("data", "")))
                else:
                    log.info("[%s] %s", username, msg)
                process_message(conn, username, msg)
                if msg.get("type") == "exit":
                    return
    except (ConnectionResetError, OSError) as exc:
        log.warning("Connection error: %s", exc)
    finally:
        with master_lock:
            info = clients.pop(conn, {})
            username = info.get("username", "?")
            room_name = info.get("room")
            if room_name and room_name in rooms:
                rooms[room_name]["members"].discard(conn)
        conn.close()
        log.info("%s disconnected.", username)
        if room_name:
            room_broadcast(room_name, {
                "type": "room_user_left",
                "room": room_name,
                "username": username,
                "members": room_members_names(room_name),
            })
            _maybe_assign_new_host(room_name)


def process_message(conn: socket.socket, username: str, msg: dict):
    msg_type = msg.get("type", "")

    if msg_type == "set_name":
        name = msg.get("name", "").strip() or username
        with master_lock:
            clients[conn] = {"username": name, "room": None}
            _ensure_room(DEFAULT_ROOM)
        _join_room(conn, name, DEFAULT_ROOM)
        send_json(conn, {"type": "room_list", "rooms": _room_list_payload()})
        send_json(conn, {"type": "message", "text": f"Connected as {name}"})
        return

    if msg_type == "list_rooms":
        send_json(conn, {"type": "room_list", "rooms": _room_list_payload()})
        return

    if msg_type == "create_room":
        room_name = msg.get("room", "").strip()
        mode = int(msg.get("mode", MODE_FREE_FOR_ALL))
        if mode not in (MODE_HOST_ONLY, MODE_FREE_FOR_ALL, MODE_HOST_AUTHORITY):
            mode = MODE_FREE_FOR_ALL
        if not room_name:
            send_json(conn, {"type": "error", "text": "Room name cannot be empty."})
            return
        with master_lock:
            _ensure_room(room_name, host=username)
            rooms[room_name]["host"] = username
            rooms[room_name]["mode"] = mode
        _broadcast_room_list_to_all()
        _join_room(conn, username, room_name)
        return

    if msg_type == "join_room":
        room_name = msg.get("room", "").strip()
        with master_lock:
            exists = room_name in rooms
        if not exists:
            send_json(conn, {"type": "error", "text": f"Room '{room_name}' does not exist."})
            return
        _join_room(conn, username, room_name)
        return

    if msg_type == "leave_room":
        room_name = msg.get("room", "").strip()
        _leave_room(conn, username, room_name)
        _join_room(conn, username, DEFAULT_ROOM)
        return

    if msg_type == "set_mode":
        room_name = msg.get("room") or _current_room(conn)
        new_mode = int(msg.get("mode", MODE_FREE_FOR_ALL))
        if new_mode not in (MODE_HOST_ONLY, MODE_FREE_FOR_ALL, MODE_HOST_AUTHORITY):
            send_json(conn, {"type": "error", "text": "Invalid mode."})
            return
        with master_lock:
            room = rooms.get(room_name)
            if room is None:
                return
            if room.get("host") != username:
                send_json(conn, {"type": "error", "text": "Only the host can change the mode."})
                return
            room["mode"] = new_mode
        room_broadcast_all(room_name, {
            "type": "mode_changed",
            "room": room_name,
            "mode": new_mode,
            "mode_name": MODE_NAMES[new_mode],
            "by": username,
        })
        _broadcast_room_list_to_all()
        return

    if msg_type == "chat":
        text = msg.get("text", "").strip()
        room_name = msg.get("room") or _current_room(conn)
        if not room_name:
            send_json(conn, {"type": "error", "text": "Not in a room."})
            return
        ts = time.strftime("%H:%M")
        _append_history(room_name, username, text, ts)
        room_broadcast_all(room_name, {
            "type": "chat",
            "room": room_name,
            "username": username,
            "text": text,
            "ts": ts,
        })
        return

    room_name = _current_room(conn)

    if msg_type == "queue_song":
        if not room_name:
            return
        allowed, reason = _can_add_song(room_name, username)
        if not allowed:
            send_json(conn, {"type": "error", "text": reason})
            return
        queue_id = msg.get("queue_id", "").strip()
        filename = msg.get("filename", "").strip()
        name = msg.get("name", "").strip() or filename
        artist = msg.get("artist", "").strip()
        data = msg.get("data", "")
        if not queue_id or not filename or not data:
            send_json(conn, {"type": "error", "text": "Incomplete queued song data."})
            return
        item = {
            "queue_id": queue_id,
            "filename": filename,
            "name": name,
            "artist": artist,
            "added_by": username,
        }
        with master_lock:
            room = rooms.get(room_name)
            if room is None:
                return
            room["queued_files"][queue_id] = {
                "filename": filename,
                "artist": artist,
                "data": data,
            }
            room["session"]["playlist"].append(item)
            playlist = list(room["session"]["playlist"])
        room_broadcast(room_name, {
            "type": "song_file",
            "room": room_name,
            "queue_id": queue_id,
            "filename": filename,
            "name": name,
            "artist": artist,
            "by": username,
            "data": data,
        }, exclude=conn)
        room_broadcast_all(room_name, {
            "type": "update_playlist",
            "room": room_name,
            "playlist": playlist,
            "by": username,
        })
        room_broadcast_all(room_name, {
            "type": "chat",
            "room": room_name,
            "username": "System",
            "text": f"{username} added '{name}' to the queue",
            "ts": time.strftime("%H:%M"),
        })
        return

    if msg_type == "play":
        if not room_name:
            return
        position = float(msg.get("position", room_session_position(room_name)))
        with master_lock:
            sess = rooms[room_name]["session"]
            sess["position"] = position
            sess["playing"] = True
            sess["started_at"] = time.time()
        room_broadcast(room_name, {
            "type": "play",
            "room": room_name,
            "position": room_session_position(room_name),
            "by": username,
        })
        return

    if msg_type == "pause":
        if not room_name:
            return
        position = float(msg.get("position", 0.0))
        with master_lock:
            sess = rooms[room_name]["session"]
            sess["position"] = position
            sess["playing"] = False
            sess["started_at"] = None
        room_broadcast(room_name, {
            "type": "pause",
            "room": room_name,
            "position": position,
            "by": username,
        })
        return

    if msg_type == "seek":
        if not room_name:
            return
        position = float(msg.get("position", 0.0))
        with master_lock:
            sess = rooms[room_name]["session"]
            sess["position"] = position
            if sess["playing"]:
                sess["started_at"] = time.time()
        room_broadcast(room_name, {
            "type": "seek",
            "room": room_name,
            "position": position,
            "by": username,
        })
        return

    if msg_type == "load_song":
        if not room_name:
            return
        queue_id = msg.get("queue_id", "").strip()
        allowed, reason = _can_add_song(room_name, username)
        if not allowed:
            send_json(conn, {"type": "error", "text": reason})
            return
        item = _find_queue_item(room_name, queue_id)
        if item is None:
            send_json(conn, {"type": "error", "text": "Song not found in room queue."})
            return
        with master_lock:
            rooms[room_name]["session"].update({
                "current_song": item,
                "position": 0.0,
                "playing": False,
                "started_at": None,
            })
        room_broadcast(room_name, {
            "type": "load_song",
            "room": room_name,
            "song": item,
            "by": username,
        })
        return

    if msg_type == "remove_queue_item":
        if not room_name:
            return
        allowed, reason = _can_remove_song(room_name, username)
        if not allowed:
            send_json(conn, {"type": "error", "text": reason})
            return
        index = int(msg.get("index", -1))
        with master_lock:
            room = rooms.get(room_name)
            if room is None:
                return
            playlist = room["session"]["playlist"]
            if 0 <= index < len(playlist):
                removed = playlist.pop(index)
                updated = list(playlist)
            else:
                removed = None
                updated = list(playlist)
        if removed is not None:
            room_broadcast_all(room_name, {
                "type": "update_playlist",
                "room": room_name,
                "playlist": updated,
                "by": username,
            })
            room_broadcast_all(room_name, {
                "type": "chat",
                "room": room_name,
                "username": "System",
                "text": f"{username} removed '{removed.get('name', '?')}' from queue",
                "ts": time.strftime("%H:%M"),
            })
        return

    if msg_type == "clear_queue":
        if not room_name:
            return
        allowed, reason = _can_remove_song(room_name, username)
        if not allowed:
            send_json(conn, {"type": "error", "text": reason})
            return
        with master_lock:
            room = rooms.get(room_name)
            if room is None:
                return
            room["session"]["playlist"] = []
            room["session"]["current_song"] = None
            room["session"]["playing"] = False
            room["session"]["position"] = 0.0
            room["session"]["started_at"] = None
        room_broadcast_all(room_name, {
            "type": "queue_cleared",
            "room": room_name,
            "by": username,
        })
        room_broadcast_all(room_name, {
            "type": "update_playlist",
            "room": room_name,
            "playlist": [],
            "by": username,
        })
        room_broadcast_all(room_name, {
            "type": "pause",
            "room": room_name,
            "position": 0.0,
            "by": username,
        })
        return

    if msg_type in ("next_song", "prev_song"):
        if not room_name:
            return
        room_broadcast(room_name, {**msg, "room": room_name, "by": username})
        return

    if msg_type == "exit":
        send_json(conn, {"type": "message", "text": "Goodbye!"})
        return

    send_json(conn, {"type": "message", "text": f"Message received (type: {msg_type})"})


def get_lan_ips() -> list[str]:
    ips = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ips.append(sock.getsockname()[0])
    except Exception:
        pass
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips or ["127.0.0.1"]


def main():
    with master_lock:
        _ensure_room(DEFAULT_ROOM, host="")

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((HOST, PORT))
    server.listen(20)

    lan_ips = get_lan_ips()
    print("=" * 62)
    print("MusicJam Server")
    print("=" * 62)
    print(f"Listening on 0.0.0.0:{PORT}")
    print("LAN IPs:")
    for ip in lan_ips:
        print(f"  - {ip}:{PORT}")
    print("Modes:")
    print("  - Host-Only: only host can add/remove songs")
    print("  - Free-For-All: everyone can add/remove songs")
    print("  - Host-Authority: everyone adds, host removes")
    print("Queue sync:")
    print("  - queued songs are transferred to everyone in the room")
    print("=" * 62)

    try:
        while True:
            conn, addr = server.accept()
            threading.Thread(target=handle_client, args=(conn, addr), daemon=True).start()
    except KeyboardInterrupt:
        print("\nStopping server...")
    finally:
        server.close()


if __name__ == "__main__":
    main()
