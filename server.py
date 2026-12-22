import base64
import hashlib
import json
import os
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
DB_FILE = os.path.join(BASE_DIR, "accounts.json")
WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

db_lock = threading.Lock()
ws_lock = threading.Lock()
clients = {}  # client_obj -> player_dict


def load_db():
    if not os.path.exists(DB_FILE):
        return {}
    try:
        with open(DB_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_db(db):
    with open(DB_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2)


class WSClient:
    def __init__(self, sock):
        self.sock = sock
        self.lock = threading.Lock()

    def send_text(self, text):
        data = text.encode("utf-8")
        n = len(data)
        if n < 126:
            header = bytes([0x81, n])
        elif n < 65536:
            header = struct.pack("!BBH", 0x81, 126, n)
        else:
            header = struct.pack("!BBQ", 0x81, 127, n)
        with self.lock:
            self.sock.sendall(header + data)

    def send_pong(self, data):
        n = len(data)
        header = bytes([0x8A, n]) if n < 126 else struct.pack("!BBH", 0x8A, 126, n)
        with self.lock:
            self.sock.sendall(header + data)


def broadcast(msg_obj, exclude=None):
    txt = json.dumps(msg_obj)
    dead = []
    with ws_lock:
        targets = [c for c in clients if c is not exclude]
    for c in targets:
        try:
            c.send_text(txt)
        except Exception:
            dead.append(c)
    if dead:
        with ws_lock:
            for c in dead:
                clients.pop(c, None)


def send_to_user(username, msg_obj):
    txt = json.dumps(msg_obj)
    with ws_lock:
        target = next((c for c, st in clients.items() if st.get("username") == username), None)
    if target:
        try:
            target.send_text(txt)
            return True
        except Exception:
            pass
    return False


def read_exact(rfile, n):
    buf = b""
    while len(buf) < n:
        chunk = rfile.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


class GameHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass  # Keep console clean

    def send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            return self.send_json(400, {"error": "Invalid JSON"})

        if self.path == "/api/register":
            u = (body.get("username") or "").strip()
            p = body.get("password") or ""
            if len(u) < 2 or len(p) < 2:
                return self.send_json(400, {"error": "Username and password must be at least 2 characters."})
            with db_lock:
                db = load_db()
                if u in db:
                    return self.send_json(400, {"error": "Username already exists."})
                db[u] = {
                    "password": p, "level": 1, "xp": 0, "cash": 150, "sea": 1,
                    "equippedFruit": None, "inventory": [], "activeQuest": None
                }
                save_db(db)
                safe = {k: v for k, v in db[u].items() if k != "password"}
            return self.send_json(200, {"username": u, "data": safe})

        if self.path == "/api/login":
            u = (body.get("username") or "").strip()
            p = body.get("password") or ""
            with db_lock:
                db = load_db()
                if u not in db or db[u].get("password") != p:
                    return self.send_json(401, {"error": "Invalid username or password."})
                safe = {k: v for k, v in db[u].items() if k != "password"}
            return self.send_json(200, {"username": u, "data": safe})

        if self.path == "/api/save":
            u = body.get("username")
            data = body.get("data") or {}
            with db_lock:
                db = load_db()
                if u not in db:
                    return self.send_json(404, {"error": "Account not found."})
                data["password"] = db[u]["password"]
                db[u] = data
                save_db(db)
            return self.send_json(200, {"ok": True})

        self.send_json(404, {"error": "Not found"})

    def do_GET(self):
        if self.headers.get("Upgrade", "").lower() == "websocket":
            return self.handle_websocket()

        rel = "index.html" if self.path in ("/", "") else self.path.lstrip("/").split("?")[0]
        file_path = os.path.abspath(os.path.join(PUBLIC_DIR, rel))
        if not file_path.startswith(os.path.abspath(PUBLIC_DIR)) or not os.path.isfile(file_path):
            self.send_response(404)
            self.send_header("Content-Length", "9")
            self.end_headers()
            self.wfile.write(b"Not found")
            return

        with open(file_path, "rb") as f:
            content = f.read()
        ctype = "text/html; charset=utf-8" if file_path.endswith(".html") else "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def handle_websocket(self):
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_MAGIC).encode("utf-8")).digest()).decode("utf-8")
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        self.wfile.write(resp.encode("utf-8"))
        self.wfile.flush()
        self.close_connection = True

        client = WSClient(self.connection)
        try:
            while True:
                hdr = read_exact(self.rfile, 2)
                if not hdr:
                    break
                b1, b2 = hdr[0], hdr[1]
                opcode = b1 & 0x0F
                if opcode == 0x8:
                    break
                masked = (b2 & 0x80) != 0
                length = b2 & 0x7F
                if length == 126:
                    ext = read_exact(self.rfile, 2)
                    if not ext:
                        break
                    length = struct.unpack("!H", ext)[0]
                elif length == 127:
                    ext = read_exact(self.rfile, 8)
                    if not ext:
                        break
                    length = struct.unpack("!Q", ext)[0]
                mask = read_exact(self.rfile, 4) if masked else None
                if masked and not mask:
                    break
                payload = bytearray(read_exact(self.rfile, length) or b"")
                if len(payload) < length:
                    break
                if masked:
                    for i in range(length):
                        payload[i] ^= mask[i % 4]

                if opcode == 0x9:
                    client.send_pong(bytes(payload))
                    continue
                if opcode != 0x1:
                    continue

                try:
                    msg = json.loads(payload.decode("utf-8"))
                except Exception:
                    continue

                mtype = msg.get("type")
                if mtype == "join":
                    st = {
                        "username": msg.get("username"),
                        "sea": msg.get("sea", 1),
                        "x": msg.get("x", 0), "y": msg.get("y", 2), "z": msg.get("z", 10),
                        "yaw": 0, "level": msg.get("level", 1),
                        "fruit": msg.get("fruit"), "inBoat": False, "swinging": False
                    }
                    with ws_lock:
                        others = [v for k, v in clients.items() if k is not client]
                        clients[client] = st
                    client.send_text(json.dumps({"type": "snapshot", "players": others}))
                    broadcast({"type": "player_join", "player": st}, exclude=client)

                elif mtype == "state":
                    with ws_lock:
                        st = clients.get(client)
                        if st:
                            for field in ("sea", "x", "y", "z", "yaw", "level", "fruit", "inBoat", "swinging"):
                                if field in msg:
                                    st[field] = msg[field]
                    if st:
                        broadcast({"type": "player_state", "player": dict(st)}, exclude=client)

                elif mtype == "vfx":
                    with ws_lock:
                        st = clients.get(client)
                    if st:
                        broadcast({"type": "player_vfx", "username": st["username"], "sea": st["sea"], "vfx": msg.get("vfx")}, exclude=client)

                elif mtype == "trade_offer":
                    with ws_lock:
                        st = clients.get(client)
                    if st:
                        send_to_user(msg.get("to"), {
                            "type": "trade_incoming", "from": st["username"],
                            "offerFruit": msg.get("offerFruit"), "offerCash": msg.get("offerCash", 0),
                            "wantFruit": msg.get("wantFruit"), "wantCash": msg.get("wantCash", 0)
                        })

                elif mtype == "trade_accept":
                    with ws_lock:
                        st = clients.get(client)
                    if st:
                        send_to_user(msg.get("to"), {
                            "type": "trade_finalized", "by": st["username"],
                            "offerFruit": msg.get("offerFruit"), "offerCash": msg.get("offerCash", 0),
                            "wantFruit": msg.get("wantFruit"), "wantCash": msg.get("wantCash", 0)
                        })
        except Exception:
            pass
        finally:
            with ws_lock:
                st = clients.pop(client, None)
            if st:
                broadcast({"type": "player_leave", "username": st["username"]})


class Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    print("BloxLearn Fruits 3D Server running at http://localhost:3000")
    Server(("0.0.0.0", int(os.environ.get("PORT", 3000))), GameHandler).serve_forever()