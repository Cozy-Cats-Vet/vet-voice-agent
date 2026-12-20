# Plan: bring the PBX call-pop into vet-voice-agent

> **Status (Dec 2026): built.** This is the original plan, kept for the record. How it works and how to set it up:
> [callpop.md](callpop.md) and "Call pop setup" in [technical.md](technical.md#call-pop-setup). Where the build differs from the plan below:
> - Call pop runs inside the portal (`python -m vetagent web`, compose service `portal`), not as its own `callpop`
>   service on port 8765, and the page gets calls over Server-Sent Events (`/callpop/events`), not a WebSocket.
> - The AMI client is a small asyncio one (`callpop/ami.py`); panoramisk and the fallback manager weren't kept.
> - The per-workstation NectarVet rollout (`NECTARVET_DEVICES`) wasn't ported: every open page gets the lookup.
> - The test inject listener became the page's **Test pop** button (`callpop.test_button`).
> - Still to do: step 5, the live check against the UCM. The "later" idea of showing calls the agent never saw is
>   covered by staff calls ([calllog.md](calllog.md)).

Source: `pbx_project` (Grandstream UCM AMI relay + Chrome MV3 extension for call pop).
Work happens on the `development` branch; `main` stays as it is.

## What pbx_project does, and where each piece goes

| pbx_project piece | What it does | Where it goes here |
|---|---|---|
| `relay/server.py` AMI connection (panoramisk, plus a stdlib `FallbackManager`) | Logs into the UCM's AMI on 5038, reconnects, optional event dump for verification | `src/vetagent/callpop/ami.py`. Keep both paths. |
| `on_dial_event`, `extract_channel_name`, `extract_caller_name`, trunk dedupe | Picks inbound calls by watched extension or by trunk (one pop per call for ring groups) | `src/vetagent/callpop/events.py`, pure functions with unit tests (pbx_project has no tests today) |
| WebSocket server: `broadcast`, `send_to`, heartbeats, health file, TLS context | Pushes calls to every connected extension over ws/wss | A WebSocket route on the portal (`/callpop/ws`) fed by the AMI watcher; the portal's existing HTTPS/auth covers TLS |
| `relay/nectarvet.py` (stdlib urllib client) | Looks the caller up in NectarVet, builds a record link | Dropped. Reuse `vetagent.pims.nectarvet.NectarVetClient.find_clients_by_phone` and the shared `normalize_phone`; add the record-URL template to settings |
| `NECTARVET_DEVICES` gating (`nectarvet_enabled_for`, `device_from_request`, `client_ip`) | Rolls NectarVet lookups out to some workstations first | Kept in `callpop/relay.py` |
| Test inject listener (loopback only) | Fakes a call for end-to-end testing | Kept, off by default; also usable from tests |
| `extension/` (manifest, offscreen WS, popup, options, ezyvet content script, managed policy schema) | Shows last 5 callers, opens the ezyvet search or the NectarVet record | Not copied. Stays in pbx_project until ezyVet is retired; the portal page replaces it |
| `relay/.env` settings | Runtime config | Non-secret settings move to a `callpop:` section in `settings.yaml`; `AMI_SECRET` joins the other secrets in `.env` |
| `relay/Dockerfile`, `docker-compose.yml` | Container | Same image as the agent; a second compose service `callpop` on bridge networking, port 8765 |
| `architecture.md`, `docs/tls-certificate-setup.md` | Design and TLS setup | Trimmed into `docs/callpop.md` |

## Never copied (secrets / build output)

`relay/.env`, `relay/.env.bak`, `extension.pem` (extension signing key), `extension.crx`, `__pycache__/`.
`.gitignore` gets `extension.pem`, `*.crx` and `relay/certs/` entries before anything is copied.

## Decision: leave the current call pop running, build the new one beside it

The clinic is moving to NectarVet; front desk is a mix of Chromeboxes and Windows PCs.

- The existing pbx_project relay and Chrome extension stay in service unchanged while
  staff use ezyVet, and are decommissioned when the clinic moves off ezyVet.
  Nothing from `extension/` is copied here.
- vet-voice-agent gets its own AMI watcher and a call-pop page in the portal (`/callpop`)
  with desktop notifications (Notifications API, HTTPS required). Clicking a
  notification opens the client's NectarVet record. No install on either platform.
- Both relays log into the UCM's AMI at the same time during the overlap. Give the new
  one its own read-only AMI user (read = call,cdr; write empty).
- The new relay does not need to keep the extension's message format.

## Later: things the two halves can do together

- When the voice agent transfers a call to staff, push its summary (pet, reason, urgency) to the call-pop popup with the caller.
- Use AMI events in the portal's call list to show calls the agent never saw.

## Order of work

1. Port the relay into `src/vetagent/callpop/` using the shared NectarVet client, with tests.
2. Add settings, CLI command and compose service; check it in Docker.
3. Add the portal call-pop page with notifications.
4. Docs (`docs/callpop.md`), including the overlap with the old relay.
5. Live check against the UCM with event dumping on.
