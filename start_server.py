from collections import deque
import http.server
import json
import os
import socket
import socketserver
import threading
import time
import urllib.parse
import urllib.request

PORT = 8080
DEFAULT_ROOM_ID = os.environ.get("TV_ROOM_ID", "alazar_tv_football")
CLOUD_SYNC_BASE = "https://textdb.dev/api/data/"

# Default live match stream
LIVE_STREAM_M3U8 = "https://a16.kora-plus.li/live/usa.m3u8?token=3OWrgM5SPx-MHGNNgAFcKRykUVM&exp=1789830116"

STATE_LOCK = threading.Lock()
SEEN_CMD_IDS = deque(maxlen=100)
STATE = {
    "id": "init_0",
    "action": "play",
    "url": LIVE_STREAM_M3U8,
    "name": "Live Match (USA)",
    "version": 1,
    "ts": int(time.time() * 1000),
}


def is_valid_stream_url(url):
    if not isinstance(url, str):
        return False
    u = url.strip()
    return u.startswith("http://") or u.startswith("https://")


def apply_command(data, source="local"):
    """Apply a remote command dict to server state. Returns True if newly applied."""
    global LIVE_STREAM_M3U8
    if not isinstance(data, dict):
        return False

    action = str(data.get("action") or "").strip()
    if action not in ("play", "play_pause", "reload", "aspect", "fullscreen"):
        return False

    cmd_id = str(data.get("id") or f"{source}_{int(time.time() * 1000)}")
    with STATE_LOCK:
        if cmd_id in SEEN_CMD_IDS:
            return False
        SEEN_CMD_IDS.append(cmd_id)

        STATE["id"] = cmd_id
        STATE["action"] = action
        STATE["ts"] = int(time.time() * 1000)

        if action == "play":
            raw_url = str(data.get("url") or "").strip()
            if not is_valid_stream_url(raw_url):
                return False
            raw_name = str(data.get("name") or "").strip() or "Live Match"
            STATE["url"] = raw_url
            STATE["name"] = raw_name
            STATE["version"] += 1
            LIVE_STREAM_M3U8 = raw_url
            print(f"\n[Remote:{source}] Stream #{STATE['version']} ({raw_name}): {raw_url}\n")
        else:
            print(f"[Remote:{source}] Action: {action}")

        return True


def get_state_snapshot():
    with STATE_LOCK:
        return dict(STATE)


def cloud_sync_worker(room_id):
    """Poll textdb.dev with modern TLS so even legacy Sony Bravia KDL TVs receive phone updates."""
    base_url = CLOUD_SYNC_BASE + urllib.parse.quote(room_id, safe="")
    user_agent = "Mozilla/5.0"
    initialized = False

    while True:
        try:
            poll_url = f"{base_url}?t={int(time.time() * 1000)}"
            req = urllib.request.Request(poll_url, headers={"User-Agent": user_agent})
            with urllib.request.urlopen(req, timeout=6) as res:
                raw = res.read().decode("utf-8", errors="ignore").strip()

            if raw:
                data = json.loads(raw)
                if isinstance(data, dict):
                    cmd_id = str(data.get("id") or "")
                    if not initialized:
                        # Record whatever old command was already sitting in the cloud
                        # so starting the server doesn't overwrite LIVE_STREAM_M3U8 with a stale link.
                        if cmd_id:
                            with STATE_LOCK:
                                SEEN_CMD_IDS.append(cmd_id)
                        initialized = True
                    else:
                        apply_command(data, source="cloud")
            elif not initialized:
                initialized = True
        except Exception:
            if not initialized:
                initialized = True

        time.sleep(2.5)


def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


class TVHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_json(self, status_code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/stream":
            try:
                content_length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                self._send_json(400, {"status": "error", "error": "Invalid Content-Length"})
                return

            if content_length > 65536:
                self._send_json(413, {"status": "error", "error": "Payload too large"})
                return

            body = self.rfile.read(content_length).decode("utf-8", errors="ignore")
            try:
                data = json.loads(body)
            except Exception:
                self._send_json(400, {"status": "error", "error": "Invalid JSON"})
                return

            action = str(data.get("action") or "").strip() if isinstance(data, dict) else ""
            if action == "play" and not is_valid_stream_url(str(data.get("url") or "")):
                self._send_json(400, {"status": "error", "error": "Invalid stream URL (must start with http:// or https://)"})
                return

            apply_command(data, source="local")
            self._send_json(200, {"status": "ok", "state": get_state_snapshot()})
            return

        self._send_json(404, {"status": "error", "error": "Not found"})

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/stream":
            self._send_json(200, get_state_snapshot())
            return

        # Sony Bravia KDL Native Stream Relay Endpoint
        # Relays live HLS chunks as a single continuous MPEG-TS stream (video/mp2t)
        if path == "/live.ts":
            self.handle_live_ts_stream()
            return

        super().do_GET()

    def handle_live_ts_stream(self):
        print("[TV Relay] Sony Bravia connected to live stream!")
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Connection", "close")
        self.end_headers()

        active_version = -1
        stream_url = ""
        seen_order = deque(maxlen=100)
        seen_set = set()
        user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

        try:
            while True:
                snap = get_state_snapshot()
                if snap["version"] != active_version:
                    active_version = snap["version"]
                    stream_url = snap["url"]
                    seen_order.clear()
                    seen_set.clear()
                    print(f"[TV Relay] Now streaming #{active_version} ({snap['name']}): {stream_url}")

                # 1. Fetch live playlist
                try:
                    req = urllib.request.Request(stream_url, headers={"User-Agent": user_agent})
                    with urllib.request.urlopen(req, timeout=5) as res:
                        content = res.read().decode("utf-8", errors="ignore")
                except Exception:
                    time.sleep(1)
                    continue

                # 2. Extract .ts segment URLs (FIFO dedup)
                lines = [line.strip() for line in content.splitlines() if line.strip() and not line.startswith("#")]

                new_chunks = []
                for line in lines:
                    chunk_url = urllib.parse.urljoin(stream_url, line)
                    if chunk_url not in seen_set:
                        new_chunks.append(chunk_url)
                        if len(seen_order) == seen_order.maxlen:
                            evicted = seen_order.popleft()
                            seen_set.discard(evicted)
                        seen_order.append(chunk_url)
                        seen_set.add(chunk_url)

                # 3. Stream chunks to TV, aborting immediately if stream URL changed
                if new_chunks:
                    for chunk_url in new_chunks:
                        if get_state_snapshot()["version"] != active_version:
                            break
                        try:
                            creq = urllib.request.Request(chunk_url, headers={"User-Agent": user_agent})
                            with urllib.request.urlopen(creq, timeout=5) as cres:
                                chunk_data = cres.read()
                                self.wfile.write(chunk_data)
                                self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                            print("[TV Relay] TV disconnected.")
                            return
                        except Exception:
                            pass
                else:
                    time.sleep(1)

        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            print("[TV Relay] TV client closed stream.")
        except Exception as err:
            print(f"[TV Relay] Error: {err}")


if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    cloud_thread = threading.Thread(target=cloud_sync_worker, args=(DEFAULT_ROOM_ID,), daemon=True)
    cloud_thread.start()

    local_ip = get_local_ip()
    url = f"http://{local_ip}:{PORT}"

    print("=" * 65)
    print("  SONY BRAVIA KDL - HARDWARE ACCELERATED STREAM SERVER")
    print("=" * 65)
    print(f"\n>> On your TV browser open:")
    print(f"\n      {url}\n")
    print(f">> On your phone browser open:")
    print(f"\n      {url}/remote.html\n")
    print(f"  * Native MPEG-TS Relay: {url}/live.ts")
    print(f"  * Cloud Remote Sync Room: {DEFAULT_ROOM_ID} (textdb.dev)")
    print("=" * 65)
    print("Press Ctrl+C to stop.\n")

    with ThreadedTCPServer(("", PORT), TVHTTPRequestHandler) as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nServer stopped.")
