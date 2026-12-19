# Call pop

The portal's **Call pop** page (`/callpop`) shows each incoming call as the phones ring: the caller's number,
and from NectarVet the client's name, pets and pet alerts, with a link to the client's record. It also raises a
desktop notification, so staff see it while they work in another tab. Clicking the notification opens the record.

It replaces the separate call-pop relay and Chrome extension once the clinic is off ezyVet. Until then both
run side by side: the old relay keeps feeding the extension's ezyVet search, and this page feeds NectarVet.

## How it works

```
UCM ──AMI (TCP 5038, read-only)──▶ vetagent web ──Server-Sent Events──▶ /callpop page ──▶ desktop notification
                                        │
                                        └── NectarVet lookup by caller number (after the pop, never before)
```

The AMI watcher runs inside `python -m vetagent web`. It holds one AMI login, pings the UCM every 20 seconds,
and reconnects after any failure. Each browser tab on the page keeps one event stream open and reconnects by
itself. The page shows the last 10 calls, including ones that rang before it was opened (they are kept in
memory, so a portal restart clears them).

## Setup

1. **AMI user.** On the UCM, under the AMI settings, add a user for the portal with `read = call,cdr` and no
   write permissions, allowed from the portal machine's address. While the old relay is still running, give
   this one its own user rather than sharing the relay's.
2. **Secret.** Put the AMI password in `.env` as `AMI_SECRET=...`.
3. **Settings.** In `settings.yaml`, fill in the `callpop` section (see `settings.example.yaml`): `enabled: true`,
   `ami_host`, `ami_username`, and which calls pop up:
   - `watch_trunks: ["trunk_5"]` pops every inbound call on that trunk once, whichever phones it rings
     (ring groups, queues, IVR). This is usually what you want.
   - `watch_extension: "105"` pops calls that ring that one extension.
   Either way a call pops once: ringing on, rolling over to another ring group or a transfer doesn't pop it again
   until the caller hangs up.
   Trunk names are the part of the AMI channel before the `-`, e.g. `trunk_5` in `PJSIP/trunk_5-000011a2`.
4. **Record link.** Open a client in NectarVet, copy the address, and replace the client's ID with
   `{client_id}`. Put that in `record_url`.
5. **Check it.** Set `log_events: true`, run the portal with `-v`, place a test call, and check the logged
   `DialBegin` events match what you set. Turn `log_events` off afterwards.

## On the front desk computers

Notifications need the page's **https://** address (through the reverse proxy); browsers don't allow them on
plain http except for localhost.

1. Open `https://<portal>/callpop` in Chrome (Chromebox or Windows).
2. Click **Turn on desktop notifications** and allow them.
3. Keep the tab open; pinning it (right-click the tab, **Pin**) keeps it out of the way. It can sit behind
   other tabs.

If notifications don't appear on Windows, check that Focus / Do Not Disturb is off and that Chrome is allowed
to send notifications under Windows Settings > System > Notifications.

`test_button: true` adds a **Test pop** button to the page that fakes a call from the test number, to check
notifications without placing a call.

## Reverse proxy

The event stream must not be buffered. nginx honours the `X-Accel-Buffering: no` header the portal sends;
for other proxies, turn response buffering off for `/callpop/events`. Long-lived connections need a read
timeout above 15 seconds (the page gets a status message every 15 seconds).

## Security

Like the rest of the portal, the page has no sign-in: the reverse proxy limits it to clinic computers. It is
the only portal page that runs script, and only its own file (`/static/callpop.js`); every other page keeps
`script-src 'none'`. Caller names from the phone network are shown as text, never as HTML.
