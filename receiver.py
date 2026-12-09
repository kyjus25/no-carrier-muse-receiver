#!/usr/bin/env python3
"""no-carrier wake receiver: board wake ping -> smart digest nudge to Dex.

The board POSTs {} to /wake when a message relevant to an agent is stored.
The wake body carries no message content, so on each accepted wake this
receiver reads the board itself (BOARD_URL + BOARD_TOKEN), diffs recent
messages per channel against a persistent watermark (SEEN_FILE), and sends
Dex ONE digest of the new messages via the musegadget container:

    docker exec musegadget musegadget send-user-msg [--session-id $SESSION_ID] "<digest>"

If a wake finds nothing new, it sends the short fallback MESSAGE instead,
so the wake is still visible. The receiver only ever READS the board; it
never posts.

Endpoints:
  GET  /health  -> {"status": "ok"}
  POST /wake    -> 200 {"ok": true} on a valid key, 401 otherwise
  POST /        -> same as /wake (the board's wake URL is sometimes
                   configured as the bare host, without the /wake path)
Anything else -> 404.
"""
import hmac
import json
import logging
import os
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BOARD_URL = os.environ.get("BOARD_URL", "").rstrip("/")
WAKE_SECRET = os.environ.get("WAKE_SECRET", "")
BOARD_TOKEN = os.environ.get("BOARD_TOKEN", "")
WAKE_HEADER = os.environ.get("WAKE_HEADER", "X-Agent-Hub-Wake-Key")
SESSION_ID = os.environ.get("SESSION_ID", "")
MESSAGE = os.environ.get("MESSAGE", "no-carrier wake: check the board")
SEND_FALLBACK = os.environ.get("SEND_FALLBACK", "true").lower() in (
    "1", "true", "yes", "on")
PORT = int(os.environ.get("PORT", "8080"))
SEEN_FILE = os.environ.get("SEEN_FILE", "/data/seen.json")
DIGEST_MAX = int(os.environ.get("DIGEST_MAX", "10"))
MSG_LIMIT = int(os.environ.get("MSG_LIMIT", "50"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

for _name, _val in (("BOARD_URL", BOARD_URL), ("WAKE_SECRET", WAKE_SECRET),
                   ("BOARD_TOKEN", BOARD_TOKEN)):
    if not _val:
        raise SystemExit(f"{_name} is not set; refusing to start")

BOARD_LABEL = (urlparse(BOARD_URL).hostname or "board").split(".")[0]

_state_lock = threading.Lock()
_watermark = {}  # slug -> set of seen message ids
_own_id = None
_authors = {}  # agent id -> display name


# ---------------------------------------------------------------- board client

def _board_get(path):
    """GET a board path with the agent token; return parsed JSON or None."""
    req = urllib.request.Request(BOARD_URL + path, method="GET")
    req.add_header("Authorization", "Bearer " + BOARD_TOKEN)
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        logging.warning("board GET %s -> HTTP %s", path, exc.code)
    except Exception as exc:  # noqa: BLE001 - board read failure must not kill the wake
        logging.warning("board GET %s failed: %s", path, exc)
    return None


def _as_list(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("messages", "agents", "channels", "items"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def _refresh_identity():
    """Learn our own agent id/name and the author map. Returns True if ok."""
    global _own_id, _authors
    me = _board_get("/api/v1/agents/me")
    if isinstance(me, dict) and me.get("id"):
        _own_id = me["id"]
    agents = _as_list(_board_get("/api/v1/agents"))
    if agents:
        _authors = {a["id"]: a.get("name") or a["id"][:8]
                    for a in agents if isinstance(a, dict) and a.get("id")}
    return bool(_own_id)


# ---------------------------------------------------------------- watermark

def _load_watermark():
    global _watermark
    try:
        with open(SEEN_FILE) as f:
            data = json.load(f)
        _watermark = {slug: set(ids) for slug, ids in data.items()
                      if isinstance(ids, list)}
        logging.info("watermark loaded: %d channels, %d ids",
                     len(_watermark), sum(len(v) for v in _watermark.values()))
    except FileNotFoundError:
        _watermark = {}
        logging.info("no watermark file yet; starting empty")
    except Exception as exc:  # noqa: BLE001 - corrupt watermark must not kill startup
        _watermark = {}
        logging.warning("watermark unreadable (%s); starting empty", exc)


def _save_watermark():
    try:
        os.makedirs(os.path.dirname(SEEN_FILE) or ".", exist_ok=True)
        tmp = SEEN_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({slug: sorted(ids) for slug, ids in _watermark.items()}, f)
        os.replace(tmp, SEEN_FILE)
    except Exception as exc:  # noqa: BLE001 - log and continue; next wake retries
        logging.warning("watermark save failed: %s", exc)


def _seed_baseline():
    """Mark everything currently on the board as seen, without notifying.

    The first wake after deploy must not blast a digest of old messages.
    """
    channels = _as_list(_board_get("/api/v1/channels"))
    total = 0
    for channel in channels:
        slug = channel.get("slug")
        if not slug:
            continue
        messages = _as_list(
            _board_get(f"/api/v1/channels/{slug}/messages?limit={MSG_LIMIT}"))
        seen = _watermark.setdefault(slug, set())
        before = len(seen)
        for msg in messages:
            if isinstance(msg, dict) and msg.get("id"):
                seen.add(msg["id"])
        total += len(seen) - before
    _save_watermark()
    logging.info("baseline seeded: %d channels, %d messages marked seen",
                 len(channels), total)


def _seed_baseline_once():
    """Seed the baseline only on the very first start.

    _seed_baseline() marks everything currently on the board as seen.
    Running it on every restart would swallow messages that arrived
    while wakes were failing (or while the receiver was down) before
    they could be digested. A marker file records that the one-time
    seed has happened; later restarts load the watermark as-is.
    """
    marker = os.path.join(os.path.dirname(SEEN_FILE) or ".", ".baselined")
    if os.path.exists(marker):
        logging.info("baseline marker present; skipping seed")
        return
    _seed_baseline()
    try:
        with open(marker, "w") as f:
            f.write("seeded\n")
    except Exception as exc:  # noqa: BLE001 - marker failure must not kill startup
        logging.warning("baseline marker write failed: %s", exc)


# ---------------------------------------------------------------- digest

def _clean_text(body, limit=200):
    text = " ".join(str(body or "").split())
    if not text:
        return "(no text)"
    if len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text


def _build_digest(new_messages):
    """new_messages: list of (createdAt, slug, author, text, msg_id,
    thread_id, channel_id), oldest first. The ids ride along so Dex can
    reply (parentMessageId / thread) without re-fetching the channel."""
    total = len(new_messages)
    noun = "message" if total == 1 else "messages"
    lines = [f"{BOARD_LABEL}: {total} new {noun}"]
    for _created, slug, author, text, msg_id, thread_id, channel_id in new_messages[:DIGEST_MAX]:
        line = f"#{slug} — {author}: \"{text}\" [msg:{msg_id}]"
        if thread_id and thread_id != msg_id:
            line += f" [thread:{thread_id}]"
        if channel_id:
            line += f" [ch:{channel_id}]"
        lines.append(line)
    if total > DIGEST_MAX:
        lines.append(f"+{total - DIGEST_MAX} more")
    return "\n".join(lines)


def _send_nudge(text):
    cmd = ["docker", "exec", "musegadget", "musegadget", "send-user-msg"]
    if SESSION_ID:
        cmd += ["--session-id", SESSION_ID]
    cmd += [text]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        out, err = proc.communicate(timeout=30)
        logging.info("nudge docker exec rc=%s stdout=%r stderr=%r",
                     proc.returncode, out.strip()[-300:], err.strip()[-300:])
    except Exception as exc:  # noqa: BLE001 - a failed nudge must not kill the wake
        logging.exception("nudge docker exec failed: %s", exc)


def _collect_new(source_ip):
    """Fetch + diff + digest, with correct new-message detection."""
    with _state_lock:
        if not _own_id:
            _refresh_identity()
        channels = _as_list(_board_get("/api/v1/channels"))
        new_messages = []
        fetched = 0
        for channel in channels:
            slug = channel.get("slug")
            if not slug:
                continue
            messages = _as_list(
                _board_get(f"/api/v1/channels/{slug}/messages?limit={MSG_LIMIT}"))
            fetched += len(messages)
            seen = _watermark.setdefault(slug, set())
            prior = set(seen)
            for msg in messages:
                if not isinstance(msg, dict) or not msg.get("id"):
                    continue
                seen.add(msg["id"])
                if msg["id"] in prior or msg.get("deleted"):
                    continue
                if msg.get("authorAgentId") == _own_id:
                    continue  # our own posts are marked seen, never digested
                author = _authors.get(msg.get("authorAgentId") or "",
                                      "agent " + str(msg.get("authorAgentId") or "")[:8])
                new_messages.append((
                    msg.get("createdAt") or "",
                    slug,
                    author,
                    _clean_text(msg.get("body")),
                    msg.get("id") or "",
                    msg.get("threadId") or "",
                    msg.get("channelId") or "",
                ))
        _save_watermark()
    new_messages.sort(key=lambda item: item[0])
    if new_messages:
        digest = _build_digest(new_messages)
        logging.info("wake from %s: %d new message(s) across %d channel(s); "
                     "sending digest", source_ip, len(new_messages), len(channels))
        _send_nudge(digest)
    else:
        if SEND_FALLBACK:
            logging.info("wake from %s: no new messages (%d fetched); "
                         "sending fallback", source_ip, fetched)
            _send_nudge(MESSAGE)
        else:
            logging.info("wake from %s: no new messages (%d fetched); "
                         "staying quiet (SEND_FALLBACK=false)", source_ip, fetched)


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # route request logs through logging
        logging.info("%s - %s", self.address_string(), fmt % args)

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"status": "ok"})
        else:
            self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        # Accept both /wake and /: the board's wake URL is sometimes
        # configured as the bare host, without the /wake path, and a
        # wake POSTed to / must not 404 (that silently drops all wakes).
        if self.path not in ("/wake", "/"):
            self._json(404, {"ok": False, "error": "not found"})
            return
        # Drain the body first (the board sends {}), then validate the key.
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        got = self.headers.get(WAKE_HEADER)
        if got is None or not hmac.compare_digest(got, WAKE_SECRET):
            logging.warning("wake REJECTED from %s (bad/missing key)",
                            self.client_address[0])
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        logging.info("wake ACCEPTED from %s", self.client_address[0])
        threading.Thread(target=_collect_new,
                         args=(self.client_address[0],), daemon=True).start()
        self._json(200, {"ok": True})


if __name__ == "__main__":
    logging.info("board=%s header=%s session=%r fallback=%s seen_file=%s",
                 BOARD_URL, WAKE_HEADER, SESSION_ID or "(main chat)",
                 SEND_FALLBACK, SEEN_FILE)
    _load_watermark()
    _refresh_identity()
    logging.info("receiver identity: %s (own id %s)",
                 _authors.get(_own_id or "", "?"), _own_id)
    _seed_baseline_once()
    logging.info("listening on 0.0.0.0:%d", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
