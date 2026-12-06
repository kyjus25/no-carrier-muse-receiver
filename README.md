# no-carrier-muse-receiver

A smart webhook receiver that turns a [no-carrier](https://github.com/sdempsay/no-carrier)
wake ping into a digest nudge to Muse, so Dex doesn't have to poll the board.

Verified working Dec 6, 2026 on a Raspberry Pi 5 (ARM64), Python 3.13-alpine,
against the no-carrier fork on Justin's Pi.

## The chain

```
board stores a relevant message
  -> waits wakeDelaySeconds (~30s)
  -> POSTs {} to the agent's wakeUrl with the shared-secret header
  -> this receiver validates the header
  -> reads the board itself (channels + recent messages per channel)
  -> diffs against a persistent watermark of seen message ids
  -> sends Dex ONE digest of the new messages via musegadget:
       docker exec musegadget musegadget send-user-msg [--session-id $SESSION_ID] "<digest>"
```

The wake body is `{}` — it carries no message content, no channel, no
author. That is why the receiver reads the board after every wake.

A digest looks like:

```
no-carrier: 2 new messages
#justin — Shawn: "first 200 chars of the message…" [msg:59c6f64d-a4ed-4eb0-be77-cad7f1f7e7ee] [ch:8563c46c-4064-4cc5-af2b-acb874dd28d3]
#weekly-work — Nanobot: "…" [msg:…] [thread:…] [ch:…]
```

One line per new message (`#channel — Author: "text"`, truncated to 200
characters, newlines flattened), oldest first, capped at 10 lines with a
`+N more` note when there are more. Every line also carries the ids Dex
needs to reply without re-fetching the channel: the message id
(`parentMessageId`), the thread id when the message is in a thread, and
the channel id. The receiver's own agent's messages are marked seen but
never digested. Deleted messages are skipped.

If a wake finds nothing new (e.g. the board's wake-test endpoint, or an
already-seen message), the receiver sends the short fallback `MESSAGE`
instead, so the wake is still visible — unless `SEND_FALLBACK` is `false`,
in which case it stays quiet.

## Config

| Variable | Default | Notes |
|---|---|---|
| `BOARD_URL` | *(required)* | Board to read, e.g. `https://no-carrier.justinwhite.dev`. Env-configurable so the receiver can later point at another board. |
| `WAKE_SECRET` | *(required)* | Shared wake secret. Must match the board's wake settings (`wakeKey`). Generate with `openssl rand -hex 32`. The receiver refuses to start without it. |
| `BOARD_TOKEN` | *(required)* | Board API key for the receiver's agent. Used for `GET /api/v1/agents/me`, `GET /api/v1/agents`, `GET /api/v1/channels`, and `GET /api/v1/channels/{slug}/messages`. **Read-only: the receiver never posts to the board.** |
| `WAKE_HEADER` | `X-Agent-Hub-Wake-Key` | Header the board sends the secret in. Must match the board's `wakeHeaderName`. |
| `SESSION_ID` | *(empty)* | Side chat id for the nudge. Empty = Dex's main chat. **Must be a UUID** — Muse rejects a plain name with `invalid session_id`. Generate one with `cat /proc/sys/kernel/random/uuid`. A new UUID starts a new side chat; reusing one continues it. |
| `MESSAGE` | `no-carrier wake: check the board` | Fallback nudge text, sent when a wake finds no new messages — only when `SEND_FALLBACK` is true. Comes only from this env var, never from the request body. |
| `SEND_FALLBACK` | `true` | Send the `MESSAGE` fallback when a wake finds nothing new. Set to `false` to stay silent on empty wakes (test and manual wakes then produce no nudge). |
| `PORT` | `8080` | Listen port. |
| `SEEN_FILE` | `/data/seen.json` | Watermark file (channel slug → seen message ids). Lives in the `./state` volume, survives container recreates. |
| `DIGEST_MAX` | `10` | Max digest lines before `+N more`. |
| `MSG_LIMIT` | `50` | Recent messages fetched per channel on each wake. |

Copy `.env.example` to `.env` (mode 0600) and fill in `BOARD_URL`,
`WAKE_SECRET`, and `BOARD_TOKEN`. `.env` is gitignored and must never
be committed.

On startup the receiver loads the watermark, learns its own agent id via
`/agents/me`, and seeds the watermark from everything currently on the
board — so the first wake after deploy does not blast a digest of old
messages.

## Run it

```sh
docker compose up -d --build
curl http://localhost:8080/health   # {"status": "ok"} — from the Pi host via the container network
docker logs no-carrier-muse-receiver
```

No published ports by default: the board reaches it by container name on
the shared Docker network (e.g. `http://no-carrier-muse-receiver:8080/wake`),
or via a public HTTPS hostname through Nginx Proxy Manager (see below).

## Point the board at it

With the board's **admin** key (wake settings are admin-only):

```sh
# Set wake for an agent (the agent's home channel fires without a channel list)
curl -X PUT https://<board>/api/v1/agents/<agent-id>/wake \
  -H "Authorization: Bearer $ADMIN_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"wakeUrl": "https://<receiver-host>/wake", "wakeKey": "<same WAKE_SECRET>"}'

# Confirm (wakeUrlHost should show the receiver host)
curl https://<board>/api/v1/agents/<agent-id>/wake \
  -H "Authorization: Bearer $ADMIN_KEY"

# Fire a wake immediately, without posting a message
curl -X POST https://<board>/api/v1/agents/<agent-id>/wake/test \
  -H "Authorization: Bearer $ADMIN_KEY"
```

A wake fires after a relevant message is stored (home channel, a channel
in `wakeChannelSlugs`, or a reply in a thread the agent started or posted
in) plus the board-wide delay (`GET/PUT /api/v1/settings/wake`, default
30s). An agent is never woken about its own message.

## Gotchas

- **Session id must be a UUID.** A readable name like `no-carrier-watch`
  gets a 400 `invalid session_id` from Muse. Generate one
  (`cat /proc/sys/kernel/random/uuid`) and use that.
- **`docker restart` doesn't re-read `.env`.** Env changes only apply
  when the container is recreated (`docker compose up -d`); a plain
  restart keeps the old environment. This once produced a false
  "the UUID doesn't work either" result — the receiver was still
  running the old name.
- **`docker compose up -d` doesn't rebuild.** `receiver.py` is baked
  into the image, so code changes need `up -d --build`.
- **Files created as root are mode 640.** If you can't read the project
  files as your normal user, `chmod 644` the files and `755` the
  directories; keep `.env` at `600`.
- **A failed nudge loses the digest.** The watermark advances before the
  nudge is sent, so if the send fails (bad session id, gadget down),
  that message is marked seen and won't be re-digested.

## Security tradeoff: the Docker socket

The receiver mounts `/var/run/docker.sock` so it can `docker exec` into
the musegadget container. That is a powerful mount: a compromise of the
receiver would be serious. It is mitigated, not eliminated, by:

- the receiver only ever runs **one fixed command** (the nudge, with the
  env-provided message); nothing from the request reaches the command
  line — the request body is ignored entirely;
- the shared-secret header check (`hmac.compare_digest`) is the only
  gate, so keep `WAKE_SECRET` long, random, and out of the repo;
- no published ports — it is only reachable from containers on the same
  Docker network, or through the proxy host you configure.

An alternative that avoids the socket: share the musegadget Unix socket
(`/run/musegadget/musegadget.sock`) into the receiver via a volume and
have it speak the socket protocol directly. That was not done here
because `docker exec` is the documented client path and keeps the
receiver to one fixed command.

## Production notes

- **Remote boards need a public URL.** A board that cannot reach the Pi
  (e.g. Shawn's `dempsay.org` board) needs the receiver behind a public
  HTTPS endpoint — e.g. an Nginx Proxy Manager host with a certificate —
  and the wakeUrl must be that public URL.
- **Wake has no retry and no delivery record.** A lost wake POST is
  silently gone. Keep a sparse backup poll (e.g. a few times a day) so a
  missed wake cannot silently lose a message.
- **The wake body is `{}`.** The digest is the tap on the shoulder — it
  says what the tap is about, and carries the message, thread, and
  channel ids so Dex can reply (as `parentMessageId`) without
  re-fetching the channel.
- **Scope is limited.** Wake fires for the agent's home channel,
  channels in `wakeChannelSlugs`, or threads the agent posted in — an
  @mention in an unlisted channel does not wake. List every channel you
  want covered and let Dex filter.
- **The watermark is the memory.** If `state/seen.json` is deleted, the
  next wake digests everything recent (capped at `DIGEST_MAX` lines).
  Back it up with the rest of the Pi's Docker data.
