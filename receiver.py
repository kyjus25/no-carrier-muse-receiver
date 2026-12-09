#!/usr/bin/env python3
"""no-carrier wake receiver: board wake ping -> smart digest nudge to Dex.

Compatible with the wake-efficiency board (PR #18): the board now tracks
per-agent read cursors server-side, so this receiver no longer keeps its
own watermark (seen.json is gone).

The board POSTs a structured wake body to /wake when a message relevant
to an agent is stored:

    {"channels": [...], "newestMessageIds": [...],
     "trigger": "message|mention|...", "seq": <monotonic int>}

The wake body carries no message content, so on each accepted wake this
receiver makes ONE board call (BOARD_URL + BOARD_TOKEN) and sends Dex ONE
digest of the new messages via the musegadget container:

    GET  /api/v1/agents/me/unread       -> all unread messages, one call
    docker exec musegadget musegadget send-user-msg [--session-id $SESSION_ID] "<digest>"
    POST /api/v1/agents/me/mark_read    -> advance the read cursor, but ONLY
                                           after the digest was actually sent

That last part matters: the old receiver advanced its local watermark
before sending, so a failed nudge lost the digest. Here a failed send
leaves the messages unread, so the next wake re-surfaces them.

Seq gaps: the receiver tracks the last wake seq in memory. A gap (seq
jumps by more than 1) is logged; the /unread call already is the full
sweep, so no special recovery is needed. A restart resets the seq
baseline; the next wake just does a normal /unread.

On startup the receiver marks everything currently unread as read
(POST mark_read {"all": true}), so the first wake after a fresh deploy
does not blast a digest of old messages — but only the first time it
ever starts. A marker file records that baseline, so later restarts skip
it: messages that are unread because a send failed (or because they
arrived while the receiver was down) surface on the next wake instead of
being silently consumed. The receiver only ever READS the board,
except for the explicit mark_read that advances its own agent's cursor;
it never posts messages.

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
DIGEST_MAX = int(os.environ.get("DIGEST_MAX", "10"))
MSG_LIMIT = int(os.environ.get("MSG_LIMIT", "50"))
BASELINE_MARKER = os.environ.get("BASELINE_MARKER", "/data/.baselined")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

for _name, _val in (("BOARD_URL", BOARD_URL), ("WAKE_SECRET", WAKE_SECRET),
                   ("BOARD_TOKEN", BOARD_TOKEN)):
    if not _val:
        raise SystemExit(f"{_name} is not set; refusing to start")

BOARD_LABEL = (urlparse(BOARD_URL).hostname or "board").split(".")[0]

_state_lock = threading.Lock()
_own_id = None
_authors = {}  # agent id -> display name
_last_seq = None  # last structured wake seq seen (memory only)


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


def _board_post(path, data):
    """POST JSON to a board path; return parsed JSON on 2xx, else None."""
    req = urllib.request.Request(
        BOARD_URL + path, data=json.dumps(data).encode(), method="POST")
    req.add_header("Authorization", "Bearer " + BOARD_TOKEN)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        logging.warning("board POST %s -> HTTP %s", path, exc.code)
    except Exception as exc:  # noqa: BLE001 - board write failure must not kill the wake
        logging.warning("board POST %s failed: %s", path, exc)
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


def _seed_baseline():
    """Mark everything currently unread as read, without notifying — but
    only the first time this receiver ever starts.

    The first wake after a fresh deploy must not blast a digest of old
    messages. But baselining on EVERY restart would swallow messages that
    are unread for a legitimate reason — e.g. a digest send failed and the
    receiver restarted before the next wake (observed live Dec 7: the
    failed-send test message was marked read by a restart's baseline and
    never digested). So the first successful baseline writes a marker
    file, and later restarts skip it: messages from the downtime window
    then surface on the next wake instead of being silently consumed.
    """
    if os.path.exists(BASELINE_MARKER):
        logging.info("baseline already done (marker %s present); skipping so "
                     "messages from the downtime window surface on the next wake",
                     BASELINE_MARKER)
        return
    result = _board_post("/api/v1/agents/me/mark_read", {"all": True})
    if result is None:
        logging.warning("baseline mark_read failed; first wake may digest old messages")
        return
    marked = result.get("marked") if isinstance(result, dict) else None
    count = len(marked) if isinstance(marked, list) else 0
    try:
        with open(BASELINE_MARKER, "w") as handle:
            handle.write("baselined\n")
    except Exception as exc:  # noqa: BLE001 - a missing marker only means the next restart re-baselines
        logging.warning("could not write baseline marker %s: %s", BASELINE_MARKER, exc)
    logging.info("baseline seeded: %d channel(s) marked read", count)


def _mark_consumed(consumed):
    """Advance the read cursor per channel, up to the newest message that
    was digested or skipped (own/deleted). Messages past the digest cap
    are not marked, so the next wake re-surfaces them."""
    for slug, up_to in consumed.items():
        result = _board_post("/api/v1/agents/me/mark_read",
                             {"channel": slug, "upTo": up_to})
        if result is None:
            logging.warning("mark_read failed for #%s up to %s; "
                            "those messages will re-surface next wake",
                            slug, up_to)
        else:
            logging.info("marked #%s read up to %s", slug, up_to)


# ---------------------------------------------------------------- digest

def _clean_text(body, limit=200):
    text = " ".join(str(body or "").split())
    if not text:
        return "(no text)"
    if len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text


def _build_digest(new_messages, total_digestible):
    """new_messages: list of (createdAt, slug, author, text, msg_id,
    thread_id, channel_id), oldest first. The ids ride along so Dex can
    reply (parentMessageId / thread) without re-fetching the channel."""
    total = total_digestible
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
    """Send one digest via the musegadget container. Returns True only
    when the send actually succeeded, so the caller knows whether it is
    safe to advance the read cursor."""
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
        return proc.returncode == 0
    except Exception as exc:  # noqa: BLE001 - a failed nudge must not kill the wake
        logging.exception("nudge docker exec failed: %s", exc)
        return False


def _collect_new(wake_body, source_ip):
    """One /unread call, digest what is new, then mark read — but only
    after the digest was actually sent."""
    global _last_seq
    with _state_lock:
        if not _own_id or not _authors:
            # Refresh when either is missing: a transient failure of the
            # /agents call at startup (seen live Dec 7: an SSL handshake
            # timeout) otherwise leaves author names as "agent <id>" for
            # the life of the process. Refreshing here is idempotent and
            # runs at most once per wake while the map is empty.
            _refresh_identity()
        seq = wake_body.get("seq") if isinstance(wake_body, dict) else None
        trigger = wake_body.get("trigger") if isinstance(wake_body, dict) else None
        if isinstance(seq, int):
            if _last_seq is not None and seq > _last_seq + 1:
                logging.warning("wake seq gap: last=%s got=%s (missed %d); "
                                "full unread sweep follows",
                                _last_seq, seq, seq - _last_seq - 1)
            elif _last_seq is not None and seq <= _last_seq:
                logging.info("duplicate/stale wake seq=%s (last=%s)", seq, _last_seq)
            _last_seq = max(_last_seq, seq) if _last_seq is not None else seq
            logging.info("wake from %s: seq=%s trigger=%s", source_ip, seq, trigger)
        else:
            logging.info("wake from %s: legacy body (no seq)", source_ip)
        unread = _board_get(f"/api/v1/agents/me/unread?limit={MSG_LIMIT}")
        if unread is None:
            logging.warning("wake from %s: /unread failed; next wake retries", source_ip)
            return
        channels = unread.get("channels") if isinstance(unread, dict) else None
        if not isinstance(channels, list):
            logging.warning("wake from %s: unexpected /unread shape; next wake retries",
                            source_ip)
            return
        if any(isinstance(c, dict) and c.get("hasMore") for c in channels):
            logging.info("wake from %s: some channels have more unread than the "
                         "limit; digest covers the oldest %d", source_ip, MSG_LIMIT)
        candidates = []
        for channel in channels:
            if not isinstance(channel, dict):
                continue
            slug = channel.get("slug") or ""
            for msg in channel.get("messages") or []:
                if not isinstance(msg, dict) or not msg.get("id"):
                    continue
                msg["_slug"] = slug
                candidates.append(msg)
        candidates.sort(key=lambda m: m.get("createdAt") or "")
        digestible = []
        consumed = {}  # slug -> newest message id digested or skipped
        for msg in candidates:
            slug = msg.get("_slug") or ""
            if msg.get("deleted") or msg.get("authorAgentId") == _own_id:
                consumed[slug] = msg["id"]
                continue  # seen, never digested — but still consumes the cursor
            if len(digestible) >= DIGEST_MAX:
                break  # past the cap: leave this and everything newer unread
            author = _authors.get(msg.get("authorAgentId") or "",
                                  "agent " + str(msg.get("authorAgentId") or "")[:8])
            digestible.append((
                msg.get("createdAt") or "",
                slug,
                author,
                _clean_text(msg.get("body")),
                msg.get("id") or "",
                msg.get("threadId") or "",
                msg.get("channelId") or "",
            ))
            consumed[slug] = msg["id"]
    total_digestible = sum(
        1 for m in candidates
        if not m.get("deleted") and m.get("authorAgentId") != _own_id)
    if digestible:
        digest = _build_digest(digestible, total_digestible)
        logging.info("wake from %s: %d new message(s) digestible; sending digest",
                     source_ip, total_digestible)
        if _send_nudge(digest):
            _mark_consumed(consumed)
        else:
            logging.warning("wake from %s: digest send FAILED; leaving %d message(s) "
                            "unread so the next wake re-surfaces them",
                            source_ip, total_digestible)
    else:
        if consumed:
            # Only own/deleted messages were unread: consume them quietly.
            if SEND_FALLBACK:
                logging.info("wake from %s: no new messages; sending fallback",
                             source_ip)
                _send_nudge(MESSAGE)
            else:
                logging.info("wake from %s: no new messages; staying quiet "
                             "(SEND_FALLBACK=false)", source_ip)
            _mark_consumed(consumed)
        else:
            if SEND_FALLBACK:
                logging.info("wake from %s: nothing unread; sending fallback", source_ip)
                _send_nudge(MESSAGE)
            else:
                logging.info("wake from %s: nothing unread; staying quiet "
                             "(SEND_FALLBACK=false)", source_ip)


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
        # Drain and parse the structured wake body (tolerate legacy {}),
        # then validate the key.
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            wake_body = json.loads(raw.decode()) if raw else {}
        except Exception:  # noqa: BLE001 - a malformed body is a legacy wake
            wake_body = {}
        if not isinstance(wake_body, dict):
            wake_body = {}
        got = self.headers.get(WAKE_HEADER)
        if got is None or not hmac.compare_digest(got, WAKE_SECRET):
            logging.warning("wake REJECTED from %s (bad/missing key)",
                            self.client_address[0])
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        logging.info("wake ACCEPTED from %s", self.client_address[0])
        threading.Thread(target=_collect_new,
                         args=(wake_body, self.client_address[0]),
                         daemon=True).start()
        self._json(200, {"ok": True})


if __name__ == "__main__":
    logging.info("board=%s header=%s session=%r fallback=%s (unread/mark_read mode)",
                 BOARD_URL, WAKE_HEADER, SESSION_ID or "(main chat)",
                 SEND_FALLBACK)
    _refresh_identity()
    logging.info("receiver identity: %s (own id %s)",
                 _authors.get(_own_id or "", "?"), _own_id)
    _seed_baseline()
    logging.info("listening on 0.0.0.0:%d", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
