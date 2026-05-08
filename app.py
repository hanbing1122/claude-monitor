"""Claude Code Live Monitor — real-time session tailing, command queue, AppleScript injection."""

import json
import os
import re
import time
import uuid
import queue
import hashlib
import secrets
import threading
import subprocess
from datetime import datetime
from pathlib import Path

import psutil
from flask import Flask, Response, jsonify, render_template, request, session as flask_session

app = Flask(__name__)

# Persistent secret key (survives restarts)
_secret_key_file = Path(__file__).parent / ".secret_key"
if _secret_key_file.exists():
    app.secret_key = _secret_key_file.read_text().strip()
else:
    app.secret_key = secrets.token_hex(32)
    _secret_key_file.write_text(app.secret_key)

HOME = Path.home()
CLAUDE_DIR = HOME / ".claude"
PROJECTS_DIR = CLAUDE_DIR / "projects"
SESSIONS_DIR = CLAUDE_DIR / "sessions"

# Password — set via get_password() env var, can be changed at runtime
_monitor_password = os.environ.get("MONITOR_PASSWORD", "")


def get_password():
    return _monitor_password


def set_password(new_pw):
    global _monitor_password
    _monitor_password = new_pw

# ---------------------------------------------------------------------------
# Password auth
# ---------------------------------------------------------------------------

def check_auth():
    if not get_password():
        return True
    return flask_session.get("authed") == _session_hash()


def _session_hash():
    return hashlib.sha256(
        f"{get_password()}:{request.remote_addr}".encode()
    ).hexdigest()[:16]


@app.before_request
def require_auth():
    if not get_password():
        return
    if request.path.startswith("/static/"):
        return
    if request.path == "/api/auth" and request.method == "POST":
        return
    if request.path == "/login":
        return
    if not check_auth():
        if request.path.startswith("/api/"):
            return jsonify({"error": "unauthorized"}), 401
        return render_template("login.html"), 403


@app.route("/login")
def login_page():
    return render_template("login.html")


@app.route("/api/auth", methods=["POST"])
def api_auth():
    data = request.get_json() or {}
    if data.get("password") == get_password():
        flask_session["authed"] = _session_hash()
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "密码错误"}), 403


@app.route("/api/auth/status")
def api_auth_status():
    return jsonify({"required": bool(get_password()), "authed": check_auth()})


@app.route("/api/password", methods=["POST"])
def api_change_password():
    """Change password at runtime. Requires current auth if password is set."""
    if get_password() and not check_auth():
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    data = request.get_json() or {}
    new_pw = data.get("new_password", "").strip()
    if not new_pw or len(new_pw) < 4:
        return jsonify({"ok": False, "error": "密码至少4位"}), 400

    # Require current password confirmation if changing existing password
    if get_password():
        current = data.get("current_password", "")
        if current != get_password():
            return jsonify({"ok": False, "error": "当前密码错误"}), 403

    set_password(new_pw)
    flask_session["authed"] = _session_hash()
    return jsonify({"ok": True, "message": "密码已更新"})


# ---------------------------------------------------------------------------
# Session discovery
# ---------------------------------------------------------------------------

def active_sessions():
    results = []
    if not SESSIONS_DIR.exists():
        return results
    for f in sorted(SESSIONS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            data = json.loads(f.read_text())
            sid = data.get("sessionId", "")
            cwd = data.get("cwd", "")
            status = data.get("status", "unknown")
            started = data.get("startedAt", 0)
            updated = data.get("updatedAt", 0)
            pid = data.get("pid", 0)

            # Verify process is still alive
            alive = False
            if pid:
                try:
                    p = psutil.Process(pid)
                    alive = p.is_running()
                except psutil.NoSuchProcess:
                    alive = False

            jsonl_path = find_jsonl(sid, cwd)

            results.append({
                "session_id": sid,
                "pid": pid,
                "cwd": cwd,
                "status": status,
                "alive": alive,
                "started_at": datetime.fromtimestamp(started / 1000).strftime("%H:%M:%S") if started else "?",
                "updated_at": datetime.fromtimestamp(updated / 1000).strftime("%H:%M:%S") if updated else "?",
                "jsonl_path": str(jsonl_path) if jsonl_path else None,
                "jsonl_size": jsonl_path.stat().st_size if jsonl_path else 0,
                "version": data.get("version", ""),
                "tty": data.get("tty", ""),
            })
        except (json.JSONDecodeError, KeyError):
            continue
    return results


def find_jsonl(session_id, cwd):
    candidates = []
    if cwd:
        slug = cwd.lstrip("/").replace("/", "-")
        candidates.append(PROJECTS_DIR / slug / f"{session_id}.jsonl")
    if PROJECTS_DIR.exists():
        for proj_dir in PROJECTS_DIR.iterdir():
            if proj_dir.is_dir():
                path = proj_dir / f"{session_id}.jsonl"
                if path.exists():
                    candidates.append(path)
    for p in candidates:
        if p.exists():
            return p
    return None


_sessions_cache = None
_sessions_cache_time = 0


def cached_active_sessions():
    global _sessions_cache, _sessions_cache_time
    now = time.time()
    if _sessions_cache is None or now - _sessions_cache_time > 2:
        _sessions_cache = active_sessions()
        _sessions_cache_time = now
    return _sessions_cache


def get_session_info(session_id):
    for s in cached_active_sessions():
        if s["session_id"] == session_id:
            return s
    return None


# ---------------------------------------------------------------------------
# Work status mapping
# ---------------------------------------------------------------------------

def work_status(session_info):
    """Return a rich work status for display."""
    if not session_info:
        return {"code": "stopped", "label": "已停止", "color": "red"}
    if not session_info.get("alive"):
        return {"code": "stopped", "label": "已停止", "color": "red"}
    if session_info.get("status") == "busy":
        return {"code": "working", "label": "工作中", "color": "yellow"}
    if session_info.get("status") == "idle":
        return {"code": "waiting", "label": "等待输入", "color": "green"}
    return {"code": "unknown", "label": "未知", "color": "gray"}


# ---------------------------------------------------------------------------
# Command queue + AppleScript injection
# ---------------------------------------------------------------------------

_prompt_queue: list[dict] = []
_queue_lock = threading.Lock()
_queue_cond = threading.Condition()


def get_queue():
    with _queue_lock:
        return list(_prompt_queue)


def add_to_queue(text):
    """Add a prompt to the queue, return the item."""
    with _queue_lock:
        item = {
            "id": uuid.uuid4().hex[:8],
            "text": text,
            "added_at": datetime.now().strftime("%H:%M:%S"),
            "status": "queued",  # queued | sending | done | failed
        }
        _prompt_queue.append(item)
    with _queue_cond:
        _queue_cond.notify()
    return item


def remove_from_queue(item_id):
    with _queue_lock:
        for i, item in enumerate(_prompt_queue):
            if item["id"] == item_id and item["status"] == "queued":
                _prompt_queue.pop(i)
                return True
    return False


def clear_done():
    with _queue_lock:
        _prompt_queue[:] = [item for item in _prompt_queue if item["status"] not in ("done", "failed")]


# ---------------------------------------------------------------------------
# Prompt injection — screen (no popup) + AppleScript fallback
# ---------------------------------------------------------------------------

def find_screen_session():
    """Find screen session name that Claude is running in, or None."""
    try:
        result = subprocess.run(["screen", "-ls"], capture_output=True, text=True, timeout=5)
        for line in result.stdout.split("\n"):
            if "claude" in line.lower():
                # Extract session name: "    12345.session_name    (Detached)"
                parts = line.strip().split()
                for p in parts:
                    if "." in p and not p.startswith("("):
                        return p.split(".")[-1]
    except Exception:
        pass
    return None


def inject_via_screen(session_name, text):
    """Inject text into a screen session. No popup, completely silent."""
    try:
        subprocess.run(
            ["screen", "-S", session_name, "-p", "0", "-X", "stuff", text + "\r"],
            timeout=5
        )
        return True, ""
    except Exception as e:
        return False, str(e)


def inject_via_applescript(text):
    """Paste text into Terminal via clipboard. Briefly activates Terminal then restores focus."""
    try:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=5)
    except Exception as e:
        return False, f"pbcopy failed: {e}"

    # Save frontmost app, type, restore — minimizes popup flash
    script = '''
    tell application "System Events"
        set frontApp to name of first application process whose frontmost is true
        tell process "Terminal"
            set frontmost to true
            delay 0.15
            keystroke "v" using command down
            delay 0.1
            keystroke return
        end tell
        delay 0.2
        set frontmost of process frontApp to true
    end tell
    '''

    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=10
        )
        return result.returncode == 0, result.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except Exception as e:
        return False, str(e)


def inject_prompt(text):
    """Smart injection: try screen first (no popup), fall back to AppleScript."""
    screen_name = find_screen_session()
    if screen_name:
        return inject_via_screen(screen_name, text)
    return inject_via_applescript(text)


# ---------------------------------------------------------------------------
# Queue worker thread
# ---------------------------------------------------------------------------

_queue_worker_started = False


def queue_worker():
    """Background thread: monitor Claude status, send queued prompts when idle."""
    global _queue_worker_started
    if _queue_worker_started:
        return
    _queue_worker_started = True

    def _run():
        while True:
            try:
                # Find an active session
                sessions = active_sessions()
                if not sessions:
                    time.sleep(2)
                    continue

                sess = sessions[0]  # primary session

                # Check if there are queued items
                with _queue_lock:
                    queued = [item for item in _prompt_queue if item["status"] == "queued"]
                    if not queued:
                        time.sleep(2)
                        continue

                # Wait for Claude to be idle
                if sess.get("status") != "idle":
                    time.sleep(2)
                    continue

                # Pop the first queued item
                with _queue_lock:
                    next_item = None
                    for item in _prompt_queue:
                        if item["status"] == "queued":
                            next_item = item
                            break
                    if not next_item:
                        time.sleep(2)
                        continue
                    next_item["status"] = "sending"

                # Inject via screen (preferred) or AppleScript fallback
                ok, err = inject_prompt(next_item["text"])

                with _queue_lock:
                    if ok:
                        next_item["status"] = "done"
                    else:
                        next_item["status"] = "failed"
                        next_item["error"] = err

                # Wait for Claude to process before sending next
                time.sleep(3)

            except Exception:
                time.sleep(2)

    t = threading.Thread(target=_run, daemon=True)
    t.start()


# ---------------------------------------------------------------------------
# JSONL parser
# ---------------------------------------------------------------------------

def parse_jsonl_line(line):
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return [{"kind": "raw", "text": line[:300]}]

    events = []
    record_type = obj.get("type", "unknown")
    uuid_str = obj.get("uuid", "")

    if record_type == "user":
        msg = obj.get("message", {})
        content = msg.get("content", [])
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    events.append({
                        "kind": "user_text",
                        "text": block.get("text", ""),
                        "uuid": uuid_str,
                    })
                elif block.get("type") == "tool_result":
                    result_content = block.get("content", "")
                    if isinstance(result_content, list):
                        result_content = "\n".join(
                            c.get("text", "") for c in result_content if isinstance(c, dict)
                        )
                    events.append({
                        "kind": "tool_result",
                        "tool_use_id": block.get("tool_use_id", ""),
                        "content": _strip_ansi(str(result_content)[:3000]),
                        "is_error": block.get("is_error", False),
                    })

    elif record_type == "assistant":
        msg = obj.get("message", {})
        model = msg.get("model", "")
        usage = msg.get("usage", {})
        content = msg.get("content", [])
        stop_reason = msg.get("stop_reason", "")

        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "thinking":
                    events.append({
                        "kind": "thinking",
                        "text": block.get("thinking", ""),
                    })
                elif block.get("type") == "text":
                    events.append({
                        "kind": "assistant_text",
                        "text": block.get("text", ""),
                    })
                elif block.get("type") == "tool_use":
                    inp = block.get("input", {})
                    events.append({
                        "kind": "tool_call",
                        "tool_id": block.get("id", ""),
                        "tool_name": block.get("name", ""),
                        "input": inp,
                        "input_summary": _summarize_input(inp),
                    })

        if usage:
            events.append({
                "kind": "turn_meta",
                "model": model,
                "stop_reason": stop_reason,
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
            })

    elif record_type == "system":
        subtype = obj.get("subtype", "")
        content = obj.get("content", "")
        if subtype == "turn_duration":
            events.append({
                "kind": "turn_duration",
                "duration_ms": obj.get("duration_ms", 0),
                "message_count": obj.get("message_count", 0),
            })
        elif subtype == "local_command":
            # Parse slash command / local command output
            cmd_match = re.search(r"<command-name>(.+?)</command-name>", content)
            msg_match = re.search(r"<command-message>(.+?)</command-message>", content)
            stdout_match = re.search(r"<local-command-stdout>(.*?)</local-command-stdout>", content, re.DOTALL)
            if cmd_match:
                events.append({
                    "kind": "slash_command",
                    "command": cmd_match.group(1),
                    "message": msg_match.group(1) if msg_match else "",
                })
            if stdout_match:
                events.append({
                    "kind": "slash_output",
                    "content": _strip_ansi(stdout_match.group(1).strip())[:3000],
                })

    return events


def _strip_ansi(text):
    """Remove ANSI escape sequences for clean terminal-like display."""
    import re
    ansi = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]|\x1b\].*?\x07|\x1b\[[0-9;]*m')
    return ansi.sub('', text)


def _summarize_input(inp):
    if not inp:
        return ""
    if "command" in inp:
        cmd = inp["command"]
        return cmd[:120] + ("..." if len(cmd) > 120 else "")
    if "description" in inp:
        return inp["description"][:120]
    if "file_path" in inp:
        return os.path.basename(inp["file_path"])
    if "query" in inp:
        return inp["query"][:120]
    parts = [f"{k}={str(v)[:60]}" for k, v in inp.items() if isinstance(v, str)]
    return ", ".join(parts[:3])


# ---------------------------------------------------------------------------
# JSONL tailer with SSE
# ---------------------------------------------------------------------------

class JSONLTailer:
    def __init__(self, jsonl_path, session_id):
        self.path = Path(jsonl_path)
        self.session_id = session_id
        self.subscribers: list[queue.Queue] = []
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def subscribe(self):
        q = queue.Queue()
        self.subscribers.append(q)
        return q

    def unsubscribe(self, q):
        try:
            self.subscribers.remove(q)
        except ValueError:
            pass

    def _push(self, event):
        dead = []
        for q in self.subscribers:
            try:
                q.put_nowait(event)
            except queue.Full:
                dead.append(q)
        for d in dead:
            self.subscribers.remove(d)

    def _run(self):
        # Send recent history (last 200 lines for good context)
        try:
            recent_lines = []
            with open(self.path, "r") as f:
                size = self.path.stat().st_size
                if size > 1_000_000:
                    f.seek(size - 500_000)
                    f.readline()
                recent_lines = [line.strip() for line in f if line.strip()]

            if len(recent_lines) > 200:
                recent_lines = recent_lines[-200:]

            for line in recent_lines:
                for ev in parse_jsonl_line(line):
                    self._push(ev)
                time.sleep(0.01)

            self._last_size = self.path.stat().st_size
            self._last_mtime = self.path.stat().st_mtime
        except (OSError, IOError):
            self._push({"kind": "error", "text": "无法读取会话文件"})
            return

        self._push({"kind": "caught_up"})

        # Tail mode
        while not self._stop.is_set():
            try:
                if not self.path.exists():
                    time.sleep(1)
                    continue
                st = self.path.stat()
                if st.st_size > self._last_size or st.st_mtime > self._last_mtime + 0.5:
                    with open(self.path, "r") as f:
                        f.seek(self._last_size)
                        for line in f:
                            line = line.strip()
                            if line:
                                for ev in parse_jsonl_line(line):
                                    self._push(ev)
                    self._last_size = self.path.stat().st_size
                self._last_mtime = st.st_mtime
                time.sleep(1)
            except (OSError, IOError):
                time.sleep(2)
            except Exception:
                time.sleep(1)


_tailers: dict[str, JSONLTailer] = {}


def get_or_create_tailer(session_id, jsonl_path):
    if session_id in _tailers:
        return _tailers[session_id]
    if not jsonl_path or not Path(jsonl_path).exists():
        return None
    t = JSONLTailer(jsonl_path, session_id)
    t.start()
    _tailers[session_id] = t
    return t


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    sessions = cached_active_sessions()
    ws = work_status(sessions[0] if sessions else None)
    return render_template("index.html", sessions=sessions, work_status=ws)


@app.route("/api/sessions")
def api_sessions():
    sessions = cached_active_sessions()
    for s in sessions:
        s["work_status"] = work_status(s)
    return jsonify(sessions)


@app.route("/api/stream/<session_id>")
def api_stream(session_id):
    info = get_session_info(session_id)
    if not info or not info.get("jsonl_path"):
        return jsonify({"error": "Session not found"}), 404

    tailer = get_or_create_tailer(session_id, info["jsonl_path"])
    if not tailer:
        return jsonify({"error": "Cannot open session file"}), 500

    def generate():
        q = tailer.subscribe()
        try:
            while True:
                try:
                    event = q.get(timeout=15)
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    if event.get("kind") == "error":
                        break
                except queue.Empty:
                    yield f"data: {json.dumps({'kind':'heartbeat'})}\n\n"
        finally:
            tailer.unsubscribe(q)

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/history/<session_id>")
def api_history(session_id):
    """Return parsed history from the session JSONL file. Supports ?offset=N&limit=N."""
    info = get_session_info(session_id)
    if not info or not info.get("jsonl_path"):
        return jsonify({"error": "Session not found"}), 404

    path = Path(info["jsonl_path"])

    # Count total lines first for accurate total
    total_lines = 0
    try:
        with open(path, "r") as f:
            for _ in f:
                total_lines += 1
    except (OSError, IOError):
        return jsonify({"error": "Cannot read session file"}), 500

    offset = request.args.get("offset", 0, type=int)
    limit = request.args.get("limit", 200, type=int)
    limit = min(limit, 500)

    events = []
    try:
        with open(path, "r") as f:
            # Skip to offset
            for i, line in enumerate(f):
                if i < offset:
                    continue
                if len(events) >= limit:
                    break
                line = line.strip()
                if line:
                    for ev in parse_jsonl_line(line):
                        if len(events) < limit:
                            events.append(ev)

    except (OSError, IOError):
        return jsonify({"error": "Cannot read session file"}), 500

    return jsonify({
        "events": events,
        "offset": offset,
        "limit": limit,
        "total": total_lines,
        "has_more": offset + len(events) < total_lines,
    })


@app.route("/api/system")
def api_system():
    mem = psutil.virtual_memory()
    sessions = active_sessions()
    ws = work_status(sessions[0] if sessions else None)
    return jsonify({
        "hostname": os.uname().nodename,
        "cpu": round(psutil.cpu_percent(interval=0.1), 1),
        "mem": round(mem.percent, 1),
        "time": datetime.now().strftime("%H:%M:%S"),
        "work_status": ws,
    })


# --- Queue API ---

@app.route("/api/queue", methods=["GET", "POST", "DELETE"])
def api_queue():
    if request.method == "POST":
        data = request.get_json() or {}
        text = data.get("text", "").strip()
        if not text:
            return jsonify({"error": "empty prompt"}), 400
        if len(text) > 2000:
            return jsonify({"error": "prompt too long (max 2000)"}), 400
        item = add_to_queue(text)
        # Start queue worker
        queue_worker()
        return jsonify(item)

    elif request.method == "DELETE":
        item_id = request.args.get("id", "")
        ok = remove_from_queue(item_id)
        return jsonify({"ok": ok})

    else:
        items = get_queue()
        # Attach work status
        sessions = cached_active_sessions()
        ws = work_status(sessions[0] if sessions else None)
        return jsonify({"items": items, "work_status": ws})


@app.route("/api/queue/clear", methods=["POST"])
def api_queue_clear():
    clear_done()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 9527))

    if not get_password():
        print("⚠  未设置 MONITOR_PASSWORD，无需密码即可访问")
        print(f"   设置密码: MONITOR_PASSWORD=yourpass ./run.sh")
    else:
        print("🔒 密码保护已启用")

    print(f"Claude Monitor → http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
