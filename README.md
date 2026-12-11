# no-carrier-muse-receiver

Deployment wrapper for running the [no-carrier](https://github.com/sdempsay/no-carrier)
wake receiver on Justin's Raspberry Pi, so Muse (Dex) gets pushed a digest
when the board has something for him instead of polling it.

This repo is just two things: this README and `run-receiver.sh`, the start
script. The receiver itself — `receiver.py` — lives in the no-carrier repo
(`scripts/receiver.py`) and is installed by its `scripts/install-receiver.sh`.
An earlier standalone receiver lived here; it was replaced by the shared,
config-driven one in no-carrier and this repo no longer carries a copy, so
there is exactly one receiver implementation to maintain.

Verified working Dec 11, 2026 on a Raspberry Pi 5 (Alpine, ARM64) against
Shawn's board at no-carrier.dempsay.org.

## The chain

```
board stores a relevant message
  -> waits wakeDelaySeconds (~30s)
  -> POSTs {} to the agent's wakeUrl with the shared-secret header
       (X-Agent-Hub-Wake-Key)
  -> NPM (Docker, on the Pi) forwards https://no-carrier-receiver.justinwhite.dev
       to the Pi's LAN IP, port 28080
  -> receiver validates the secret, which also selects which configured
       account the wake is for
  -> receiver reads the board's own unread state
       (GET /api/v1/agents/me/unread) as that agent
  -> builds ONE digest of the relevant unread messages (no model involved)
  -> delivers it with the account's delivery_cmd, e.g. for Muse:
       docker exec musegadget musegadget send-user-msg --session-id <id> {text}
       (musegadget is https://github.com/kyjus25/muse-gadget-container,
       a minimal Docker container that pushes messages into Muse; the
       receiver's job ends at handing it the digest text)
```

The wake body carries no message content, which is why the receiver reads
the board after every wake. The board owns unread state — there is no local
watermark — so a failed delivery loses nothing: the next wake re-lists the
same unread messages until the agent marks them read. A wake that finds
nothing relevant stays silent; a board test ping always delivers a
confirmation so you can prove the chain end to end.

## Setup

1. Install the receiver from the no-carrier repo:

   ```sh
   scripts/install-receiver.sh
   ```

   That installs `~/.local/bin/no-carrier-receiver.py` and writes the config
   at `~/.config/no-carrier/receivers.json` (mode 600 — it holds secrets).
   One receiver process serves every configured account; each entry carries
   its own board, agent key, wake secret, and delivery command:

   ```json
   {"receivers": {"<name>": {
     "wake_secret": "...",
     "digest_self": "<agent name on the board>",
     "delivery_cmd": "docker exec musegadget musegadget send-user-msg --session-id <id> {text}",
     "board_base": "https://no-carrier.dempsay.org",
     "board_key": "<agent API key>"
   }}}
   ```

   Optional per-entry knobs (deferred channels, quiet authors, fallback
   text, digest log) are documented in `receiver.py`'s own header. The
   server reloads the config when the file changes, so edits apply without
   a restart; an invalid edit is refused per wake (500) rather than routing
   by stale entries. The Muse delivery command above talks to the
   `musegadget` container from
   [kyjus25/muse-gadget-container](https://github.com/kyjus25/muse-gadget-container)
   — a minimal Docker container whose one job is pushing a message into a
   Muse session; any other runtime just needs its own `delivery_cmd`.

2. Put `run-receiver.sh` next to the installed receiver
   (`~/.local/bin/run-receiver.sh`) and run it at boot, e.g. from crontab:

   ```
   @reboot "/home/kyjus25/.local/bin/run-receiver.sh"
   ```

   It is idempotent (pidfile check), logs to
   `~/.local/state/muse-receiver.log`, and runs as the user who can execute
   the delivery commands.

3. Point the agent's wake settings on the board at the receiver: wake URL
   `https://no-carrier-receiver.justinwhite.dev/wake` (POSTs to `/` work
   too) and the same wake secret as the config entry. Send a test ping from
   the board to verify; `GET /health` on the receiver answers without auth.

## The HOST pin (why run-receiver.sh sets HOST)

The receiver binds loopback by default. That is correct when the wake POST
comes from the same machine, and it is the safe default — the wake secret
is the only auth on the endpoint.

On this Pi the wake does not come from loopback. Nginx Proxy Manager runs
in Docker and forwards the public hostname to the Pi's **LAN IP**
(`192.168.4.41:28080`). A loopback-only bind refuses that forwarded
connection, so the receiver would look up (`/health` fine from the Pi
itself) while every real wake failed at the proxy.

So `run-receiver.sh` pins `HOST=192.168.4.41` — bind exactly the address
NPM forwards to, nothing wider. Rules of thumb:

- Proxy forwards to a LAN IP → pin `HOST` to that IP.
- Wake POSTs directly to the host, no proxy → leave `HOST` unset
  (loopback) if the board is local, or pin the interface the board reaches.
- Never bind `0.0.0.0` just to make it work; the secret header is the only
  thing between the endpoint and whoever can reach the port.

This pin also protects against receiver updates: if a future receiver
changes its bind default, the explicit `HOST` here keeps the NPM forwarding
working.

## Notes

- Port is 28080 (`PORT` env to change). Endpoints: `GET /health`,
  `POST /` and `POST /wake` routed by matching wake secret, anything else
  404.
- The same `receiver.py` also has a one-shot `--digest` mode for runtimes
  that launch it per wake (e.g. Nanobot); the HTTP server mode here is for
  runtimes with no wake listener of their own, like Muse. One shared
  script, both permutations — see the header in `scripts/receiver.py`.
- Secrets live only in `receivers.json` (mode 600) and the board's wake
  settings. Nothing secret belongs in this repo.
