# Plan: bring the PBX call-pop into vet-voice-agent

Source: `pbx_project` (Grandstream UCM AMI relay + Chrome MV3 extension for call pop).
Work happens on the `development` branch; `main` stays as it is.

## What pbx_project does, and where each piece goes

| pbx_project piece | What it does | Where it goes here |
|---|---|---|
| `relay/server.py` AMI connection (panoramisk, plus a stdlib `FallbackManager`) | Logs into the UCM's AMI on 5038, reconnects, optional event dump for verification | `src/vetagent/callpop/ami.py`. Keep both paths. |
| `on_dial_event`, `extract_channel_name`, `extract_caller_name`, trunk dedupe | Picks inbound calls by watched extension or by trunk (one pop per call for ring groups) | `src/vetagent/callpop/events.py`, pure functions with unit tests (pbx_project has no tests today) |
| WebSocket server: `broadcast`, `send_to`, heartbeats, health file, TLS context | Pushes calls to every connected extension over ws/wss | `src/vetagent/callpop/relay.py`, started with a new `python -m vetagent callpop` command |
| `relay/nectarvet.py` (stdlib urllib client) | Looks the caller up in NectarVet, builds a record link | Dropped. Reuse `vetagent.pims.nectarvet.NectarVetClient.find_clients_by_phone` and the shared `normalize_phone`; add the record-URL template to settings |
| `NECTARVET_DEVICES` gating (`nectarvet_enabled_for`, `device_from_request`, `client_ip`) | Rolls NectarVet lookups out to some workstations first | Kept in `callpop/relay.py` |
| Test inject listener (loopback only) | Fakes a call for end-to-end testing | Kept, off by default; also usable from tests |
| `extension/` (manifest, offscreen WS, popup, options, ezyvet content script, managed policy schema) | Shows last 5 callers, opens the ezyvet search or the NectarVet record | Copied to `extension/` at the repo root, unchanged at first |
| `relay/.env` settings | Runtime config | Non-secret settings move to a `callpop:` section in `settings.yaml`; `AMI_SECRET` joins the other secrets in `.env` |
| `relay/Dockerfile`, `docker-compose.yml` | Container | Same image as the agent; a second compose service `callpop` on bridge networking, port 8765 |
| `architecture.md`, `docs/tls-certificate-setup.md` | Design and TLS setup | Trimmed into `docs/callpop.md` |

## Never copied (secrets / build output)

`relay/.env`, `relay/.env.bak`, `extension.pem` (extension signing key), `extension.crx`, `__pycache__/`.
`.gitignore` gets `extension.pem`, `*.crx` and `relay/certs/` entries before anything is copied.

## Decision: portal page first, extension only for the ezyVet period

The clinic is moving to NectarVet; front desk is a mix of Chromeboxes and Windows PCs.
The long-term call pop is a page in the portal (`/callpop`) that gets calls over the
same WebSocket feed and raises desktop notifications (Notifications API, HTTPS required);
clicking a notification opens the client's NectarVet record. No install on either platform.
The Chrome extension is carried over only while staff still search in ezyVet, and is
retired after the NectarVet cutover. Both read the same relay, so its message format
stays compatible with the current extension.

## Later: things the two halves can do together

- When the voice agent transfers a call to staff, push its summary (pet, reason, urgency) to the call-pop popup with the caller.
- Use AMI events in the portal's call list to show calls the agent never saw.

## Order of work

1. Port the relay into `src/vetagent/callpop/` using the shared NectarVet client, with tests.
2. Add settings, CLI command and compose service; check it in Docker.
3. Add the portal call-pop page with notifications.
4. Copy the extension (ezyVet period only) and docs.
5. Live check against the UCM with event dumping on.
