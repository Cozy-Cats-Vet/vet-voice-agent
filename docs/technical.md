# Technical guide

How the phone agent is built and run: what runs at the clinic, how a call moves through it, which cloud AI
services it talks to, and how to set it up, operate and test it. What the agent says and decides on a call is in
[call-handling.md](call-handling.md). The overview is in the [README](../README.md).

**Contents:** [Architecture](#architecture-on-premises) · [How a call moves through the system](#how-a-call-moves-through-the-system)
· [Cloud AI connections](#cloud-ai-connections) · [Model choice](#model-choice) · [Layout](#layout) · [Setup](#setup)
· [Commands](#commands) · [Transfers to staff](#transfers-to-staff) · [Staff portal](#staff-portal)
· [Staff calls](#staff-calls-call-summaries) · [Call pop](#call-pop-setup) · [Messages](#messages-voicemail-replacement)
· [Alerts](#alerts-google-chat) · [NectarVet](#nectarvet) · [Booking](#booking-setup) · [Privacy](#privacy-and-data-handling)
· [After-call review](#after-call-review) · [Consistency check](#consistency-check) · [Branches and releases](#branches-merging-and-releases)
· [Automated checks](#automated-checks) · [What has been tested](#what-has-been-tested)

## Architecture (on premises)

Everything runs on the clinic's own network, next to the phone system. Nothing reaches in from the internet: the
only traffic out is HTTPS to the services listed under [Cloud AI connections](#cloud-ai-connections), plus NectarVet
and (optionally) Google Chat.

```
                          clinic LAN                                              internet (HTTPS out only)
 ┌───────────────────────────────────────────────────────────────────────┐
 │  Grandstream UCM (PBX)                                                │
 │   ├─ SIP/RTP, G.711 ──────────▶ vetagent container (agent, ext 6100) ─┼──▶ Deepgram (live speech in/out)
 │   │                              ├─ logs/ calls, messages, live file   ┼──▶ Claude (conversation)
 │   │                              └─ config/ (read-only)               ┼──▶ Cloudflare Workers AI (Clef, optional)
 │   ├─ AMI, read-only ──────────▶ portal container (staff web pages) ───┼──▶ NectarVet (records, notes, requests)
 │   └─ call recordings ─▶ NAS ──▶   ├─ reads logs/, writes config/      ┼──▶ Deepgram batch + Claude (staff calls)
 │                                   └─ data/ staff-call database        ┼──▶ Google Chat (alerts, optional)
 │  front-desk PCs ──https──▶ reverse proxy ──▶ portal (127.0.0.1:8080)  │
 └───────────────────────────────────────────────────────────────────────┘
```

- **Phone system.** The clinic's Grandstream UCM (any SIP PBX works). The agent is an ordinary SIP extension: calls
  reach it when the front desk, an IVR or a queue sends them there, and it hands callers back to the front-desk ring
  group (6400) with an attended transfer. The PBX plays its own "calls are recorded" announcement before the agent
  answers, and records calls to the NAS.
- **Clinic server.** Docker Compose runs two services from one image (see [Setup](#setup)):
  - `vetagent` (`python -m vetagent run`): the agent. Host networking, so SIP and RTP aren't NATed. It reads
    `config/` and writes each call's record, voice messages and the live status file to `logs/`.
  - `portal` (`python -m vetagent web`): the staff web pages (Calls, Messages, Live, Reports, Script, Call pop,
    staff calls). It reads the agent's `logs/`, saves script edits to `config/`, keeps the staff-call database in
    `data/`, reads the UCM's recordings share read-only, and logs in to the UCM's AMI read-only for call pop and for
    grouping a transferred call's recordings. It also runs the nightly record clean-up.
- **Reverse proxy.** The portal listens on 127.0.0.1:8080 and has no sign-in of its own. The clinic's reverse proxy
  (Caddy) provides https, keeps it to clinic computers, and should add a sign-in for `/admin` and `/staff`.
- **Front desk.** Staff use the portal in a browser on the front-desk Chromeboxes and Windows PCs. Call pop uses the
  browser's desktop notifications.

## How a call moves through the system

```
 PBX ──SIP/RTP (G.711)──▶ pjsua2 agent ──8 kHz PCM──▶ Deepgram STT ──text──▶ red-flag check (+ Clef)
                                ▲                                              │
                                │                                              ▼
                          Deepgram TTS ◀──sentences── Claude Sonnet 5.5 ◀──▶ tools
                                                                                │
                                         NectarVet (lookup, call note, request) ◀┘
```

1. **Answer.** The PBX sends the call to the agent's extension. The agent accepts calls only from the PBX
   (`sip.allowed_sources`), reads the caller's number from the SIP headers ([Caller ID](#caller-id-on-transferred-calls))
   and looks it up in NectarVet before saying anything, so it can greet a known client by name.
2. **Listen.** Caller audio streams to Deepgram's live speech-to-text, which returns text as the caller speaks and
   marks the end of each turn. Keypad presses arrive as SIP events, not audio ([Keypad entry](#keypad-entry-dtmf)).
3. **Check for emergencies.** Every caller line is checked in code against the red-flag phrases in `script.yaml`,
   and (if `clef.enabled`) scored by Cloudflare's Clef model at the same time. A hit plays the fixed emergency
   response straight away, without waiting for Claude. See [call-handling.md](call-handling.md#6-how-emergencies-are-caught).
4. **Decide and reply.** Claude gets the system prompt rendered from `config/script.yaml`, the call so far and a
   short call context (clinic open or closed, the client and cats on file). It replies and calls tools
   (`src/vetagent/tools.py`): look up a client, find or request appointment times, take a message, record a voice
   message, transfer, end the call. The tools enforce the clinic's rules in code and tell Claude what to do instead
   when they refuse.
5. **Speak.** Claude's reply streams sentence by sentence to Deepgram's text-to-speech and plays to the caller. The
   caller can talk over it (barge-in), except during fixed lines such as emergency instructions.
6. **Hand over.** A transfer rings the front desk on a second call and hands the caller over only once someone
   answers ([Transfers to staff](#transfers-to-staff)).
7. **Record.** When the call ends, the agent writes the call record (`logs/calls/<start>_<number>_<tag>.json`:
   transcript, actions, requests and messages, token use), files a client communication in NectarVet, and posts
   any Google Chat alert. The portal shows the call and its messages, and (if `review.enabled`) reviews it a minute
   later.

## Cloud AI connections

| Service | What it does | When | What is sent | Settings |
|---|---|---|---|---|
| **Claude** (Anthropic API, `claude-sonnet-5-5`) | The conversation: understands the caller, follows the script, calls tools | Every agent call | The system prompt (script, clinic info), the call's transcript so far, tool results. From the records, only names, ids, species and whether an appointment is booked | `llm`, `ANTHROPIC_API_KEY` |
| **Deepgram Nova-3** (streaming speech-to-text) | Turns the caller's speech into text, live | Every agent call | The caller's audio (8 kHz), plus the `stt.keyterms` vocabulary | `stt`, `DEEPGRAM_API_KEY` |
| **Deepgram Aura-2** (text-to-speech) | The agent's voice | Every agent call | The sentences the agent speaks | `tts` |
| **Cloudflare Workers AI, Clef-flash** | Second emergency check on every caller line | Only with `clef.enabled` (off by default) | The last few lines of the call (`clef.context_lines`, default 6) and the emergency triage list. No records data | `clef`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` |
| **Deepgram Nova-3** (batch) | Transcribes calls staff answered or made | Only with `calllog.enabled` | Each UCM recording, with model-training opt-out (`mip_opt_out`) and card-number masking (`redact=pci`) | `calllog` |
| **Claude** | Summarizes each staff call | Only with `calllog.enabled` | The transcript text (never audio) | `calllog.summary_model` |
| **Claude** | After-call review of the agent's calls | Only with `review.enabled` and `review.use_claude` | The call's transcript and actions, with the script's rules and triage lists | `review` |

Not AI, but also outside the clinic: **NectarVet** (GraphQL over HTTPS: client and pet lookups, open times, the call
note and appointment requests; see [NectarVet](#nectarvet)) and **Google Chat** webhooks for alerts (off until
configured; see [Alerts](#alerts-google-chat)).

**What it costs** (list prices, December 2026): the agent's calls run about 3 to 5 cents a minute (Claude about
1.5 to 3 cents, the rest Deepgram speech in and out), and the portal's [Reports page](#reports-page) estimates it from
each call's own token counts. Clef adds well under a tenth of a cent a call. Staff-call transcription and summaries
come to roughly $40 to $45 a month at the clinic's volume (about 2,400 recordings and 4,000 minutes a month). The
after-call review is 1 to 2 cents a call on Sonnet. The phone line itself is already paid for, since the agent is an
extension on the clinic's own PBX.

**If a service is down.** Claude failing or declining switches the call to fixed lines (transfer while open, a
recorded message otherwise; see [call-handling.md](call-handling.md#10-when-things-go-wrong)). A slow or failed Clef
check is ignored and the call goes on with the phrase list and Claude. NectarVet or Chat failures are logged and never
hold up the call.

## Model choice

**Claude Sonnet 5.5** (`claude-sonnet-5-5`) at effort `low`:

- **Accuracy:** it follows a long script reliably and calls tools accurately. For this kind of scripted triage the gain from Opus is small, and Opus costs about twice as much.
- **Latency:** at `low` effort it skips extended thinking on most simple turns, so the first spoken words come quickly. Replies are streamed sentence by sentence into speech.
- **Cost:** $2 / $10 per million input / output tokens; cached prompt reads are $0.10. The system prompt and tools are identical on every call, so they're served from the cache. Expect about 1.5–3¢ of LLM cost per minute of call (most of it output: replies plus thinking); with Deepgram speech in and out, about 3–5¢ a minute in total. Each call's token usage is saved in its JSON log.
- **Server-side fallback** is on (`fallbacks: "default"`). If the model declines a request, the API retries it on a fallback model. If that also declines, the agent apologizes and transfers the caller to staff.

You can change `llm.model` and `llm.effort` in `settings.yaml`. If triage quality falls short in testing, try effort `medium` first.

**Consistency.** The model can't be made deterministic: Sonnet 5.5 doesn't accept `temperature`, `top_p` or `top_k`, and
there is no seed. The API stops accepting them on every model from version 2026-10-21. Consistency comes from three places instead:
- **Decisions in code:** red flags, booking safeguards, cats only, callback and keypad read-backs, and the new-client wording.
- **A prescriptive prompt:** numbered `decision_rules`, fixed `phrases` for key moments, and example exchanges in `script.yaml`.
- **Measurement:** `python -m vetagent consistency` (see [Consistency check](#consistency-check)).

## Layout

```
config/script.yaml          what the agent says and asks: flows, questions, guidance, triage, red flags
config/settings.example.yaml SIP, model, speech, NectarVet settings (copy to settings.yaml; later, merge-settings)
config/mock_pims.yaml       fake clients/pets for testing without NectarVet
config/scenarios.yaml       scripted calls for the consistency check (python -m vetagent consistency)
docs/call-handling.md       how the agent handles calls: rules, triage, emergency phrases, examples (for clinic review)
docs/technical.md           this guide
docs/calllog.md, callpop.md staff calls and call pop in more detail
src/vetagent/sip/agent.py   pjsua2 SIP user agent: registration, answer, audio bridge, attended or blind transfer
src/vetagent/live.py        the agent's current calls, written for the portal's Live page
src/vetagent/sip/echo.py    no-cloud SIP smoke test (beep, echo, transfer)
src/vetagent/callerid.py    caller ID from P-Asserted-Identity / Remote-Party-ID / From
src/vetagent/session.py     one call: STT → safety → Claude → TTS, transfers, hang-up, call records
src/vetagent/llm.py         Claude streaming + tool loop
src/vetagent/tools.py       tools the model can call, per-call state
src/vetagent/safety.py      red-flag detector
src/vetagent/clef.py        optional second emergency check (Clef-flash on Cloudflare Workers AI)
bench/clef/                 emergency/intent benchmark and Docker test kit for Clef (local CPU or Cloudflare)
src/vetagent/script.py      script model + system-prompt rendering
src/vetagent/settings_merge.py adds settings new in settings.example.yaml to settings.yaml (merge-settings)
src/vetagent/pims/          PIMS interface, mock, NectarVet GraphQL client, NectarVet MCP sign-in and tool list
docs/mcp-client.json    public description of the agent for NectarVet's MCP sign-in (no secret)
src/vetagent/speech/        Deepgram streaming STT and Aura TTS
src/vetagent/simulate.py    type-as-the-caller simulator
src/vetagent/web/           staff portal: calls, messages, live calls, reports, script editor, call pop, staff calls
src/vetagent/callpop/       call pop: AMI watcher and caller lookup for the portal's /callpop page
src/vetagent/calllog/       staff calls: NAS recordings -> Deepgram transcript -> Claude summary (docs/calllog.md)
src/vetagent/retention.py   nightly deletion of old call records (keep_call_records_days)
src/vetagent/consistency.py replays config/scenarios.yaml through Claude and scores the decisions
src/vetagent/review.py      after-call review of the agent's calls: checks in code plus a grade by Claude
src/vetagent/drafts.py      scenario drafts, with personal details removed, from calls marked as wrong
.github/workflows/tests.yml pytest on every PR and push; the scenario check only when started by hand
```

## Setup

### Accounts and keys

Secrets go in `.env` (git-ignored); everything else in `config/settings.yaml`.

| Account | What to get | Goes in | Needed for |
|---|---|---|---|
| Anthropic (Claude) | An API key from console.anthropic.com | `ANTHROPIC_API_KEY` | The agent's conversation; staff-call summaries; after-call review |
| Deepgram | An API key | `DEEPGRAM_API_KEY` | The agent's speech in and out; staff-call transcripts |
| NectarVet | OAuth `client_id` and `client_secret` from NectarVet, the integration enabled in the clinic's NectarVet, and a staff user to file calls under | `NECTARVET_CLIENT_ID`, `NECTARVET_CLIENT_SECRET`; `pims.nectarvet` | Client lookups, call notes, appointment requests ([NectarVet](#nectarvet)) |
| NectarVet: an account for the agent | A staff user with its own email, signed in once with `nectarvet-mcp-login` | `auth/nectarvet-mcp.json`; `pims.nectarvet_mcp` | The MCP connection, not used on calls yet ([NectarVet's MCP server](#nectarvets-mcp-server)) |
| Grandstream UCM: SIP extension | An extension for the agent (e.g. 6100) and its password | `SIP_PASSWORD`; `sip` | Taking calls at all ([PBX](#pbx-grandstream-ucm-or-any-sip-pbx)) |
| Grandstream UCM: AMI user | A read-only AMI user (`read = call,cdr`) | `AMI_SECRET`; `callpop.ami_*` | Call pop, and grouping a transferred call's recordings (optional) |
| NAS | The UCM's recordings share mounted on the server | `RECORDINGS_HOST_PATH` | Staff calls (optional) |
| Cloudflare | Account ID and an API token with Workers AI Read + Edit | `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` | The second emergency check, Clef (optional) |
| Google Chat | An incoming webhook per space (open hours, after hours) | `GOOGLE_CHAT_WEBHOOK_OPEN_HOURS`, `GOOGLE_CHAT_WEBHOOK_AFTER_HOURS` | Urgent-message alerts (optional) |
| GitHub | `ANTHROPIC_API_KEY` as a repository secret | Repository settings | The hand-started scenario check in CI (optional, [Automated checks](#automated-checks)) |

### What to configure

In roughly this order:

1. **Phone system:** the agent's extension, codecs, transfers, caller ID and keypad ([PBX](#pbx-grandstream-ucm-or-any-sip-pbx),
   [Caller ID](#caller-id-on-transferred-calls), [Keypad](#keypad-entry-dtmf)), and the front-desk ring group's
   timeout for attended transfers ([Transfers to staff](#transfers-to-staff)).
2. **NectarVet:** credentials, permissions, the staff user and the communication type for calls ([NectarVet](#nectarvet)),
   then the bookable visit types ([Booking setup](#booking-setup)). Start in read-only mode.
3. **The call script** (`config/script.yaml`): clinic details, hours, holidays, lunch, the emergency referral,
   mailboxes, callback promises, triage and emergency phrases, for the vet's sign-off
   ([call-handling.md](call-handling.md#14-changing-the-rules), [Messages](#messages-voicemail-replacement)).
4. **Portal access:** the reverse proxy, `web.allowed_hosts`, a sign-in for `/admin` and `/staff`, and `web.public_url`
   ([Call records page](#call-records-page), Access; [Script page](#script-page-editing-scriptyaml)).
5. **Optional features**, each off until set up: [Alerts](#alerts-google-chat), [Staff calls](#staff-calls-call-summaries),
   [Call pop](#call-pop-setup), the Clef emergency check (`clef` in settings, tested with `bench/clef/README.md`;
   [call-handling.md](call-handling.md#6-how-emergencies-are-caught)), and [After-call review](#after-call-review).
6. **Retention:** `keep_call_records_days` and `prune_at` ([Record retention](#record-retention)).
7. **Report prices** if list prices change (`reports:`; [Reports page](#reports-page)).
8. **Test before real callers:** `simulate`, then `sip-test` against the PBX, then `run` with test calls
   ([Commands](#commands)), and the scenario check ([Consistency check](#consistency-check)).

### On the clinic server (Docker)

The clinic server needs only Docker and the repository: the image installs the Python package and builds pjsua2 (the
PJSIP bindings, which aren't on PyPI) itself, so there is no `pip install` here.

```bash
cp .env.example .env                                 # ANTHROPIC_API_KEY, DEEPGRAM_API_KEY, SIP_PASSWORD, NectarVet creds,
                                                     # AMI_SECRET and RECORDINGS_HOST_PATH (call pop, staff calls)
                                                     # CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN only if clef.enabled
cp config/settings.example.yaml config/settings.yaml # PBX address, extension, transfer target
docker compose up -d --build                         # both services; settings.yaml is read from ./config, never baked into the image
```

Docker Compose runs two services from the same image:

- `vetagent` runs the agent (`run`). Host networking for SIP and RTP; `config/` is mounted read-only.
- `portal` runs the staff portal (`web`) on `web.host:web.port` (127.0.0.1:8080), behind the clinic's reverse proxy.
  It mounts `config/` read-write (the Script page saves there), `logs/`, `data/` (the staff-call database) and the
  UCM's recordings share read-only from `RECORDINGS_HOST_PATH`.

Other commands run in the same image, for example `docker compose run --rm portal check-script` or
`docker compose run --rm vetagent sip-test` (the image's entry point is `python -m vetagent --settings
config/settings.yaml`, so the [command](#commands) name follows).

### Updating, and new settings

`config/settings.yaml` is git-ignored, so pulling a new version never changes it. New settings arrive in
`config/settings.example.yaml`; `merge-settings` copies the missing ones across:

```bash
git pull
docker compose run --rm --build portal merge-settings
docker compose up -d --build --force-recreate        # restarts both services; do it when no call is in progress
```

It shows every addition and asks before writing. `--check` only shows them (exit code 1 if anything is missing) and
`--yes` writes without asking.

- **What it adds:** settings and whole sections that only the example has, with their comments, next to the settings
  they sit beside in the example. Options that are commented out in the example come along only with a new section.
- **What it never does:** change, move or remove a line you already have. If a file is laid out in a way it can't add
  to safely, it writes nothing and lists what to add by hand.
- **What it points out:** made-up values marked `CHANGE ME` in the example (PBX address, extension, clinic code);
  secrets the new lines read from `.env` that aren't set there; additions whose value differs from the built-in one in
  use until now; settings in your file that the system doesn't know (removed, renamed or misspelled), which it leaves
  in place; and anything that would stop the system from starting.
- **Going back:** the previous file is kept in `config/settings-history/` (git-ignored, same permissions as
  `settings.yaml`, never cleaned up automatically).

Use the `portal` service as shown: the `vetagent` service mounts `config/` read-only. `--build` matters, because the
command should be from the same version as the example. Without Docker: `python -m vetagent merge-settings`.

When adding a setting to the code, add it to `settings.example.yaml` too (a test checks this), and mark a value the
clinic must replace with `CHANGE ME` in its comment.

### On a development machine

For editing the code or the script, running the tests and `simulate`, install the package locally (Python 3.11 or
newer) with the same `.env` and `settings.yaml`:

```bash
pip install -e ".[dev,web]"
pytest
python -m vetagent simulate
```

Everything except `run` and `sip-test` works this way. Those two need pjsua2: use Docker, or build it by hand following
`docker/Dockerfile` (configure, make, then `make` and `pip install .` in `pjsip-apps/src/swig/python`).

### PBX (Grandstream UCM or any SIP PBX)

1. Create an extension for the agent, e.g. 6100, allow **PCMU (G.711 μ-law)** only, and set a strong password.
2. Allow transfers (REFER, including REFER with Replaces for attended transfers) from that extension, and set
   `sip.transfer_target` to the front desk or ring group. See [Transfers to staff](#transfers-to-staff) for the ring
   group's own timeout.
3. To take several calls at once, allow concurrent calls on the extension (and set `sip.max_concurrent_calls`).
4. Run the agent on the same LAN as the PBX. Docker Compose uses host networking so SIP and RTP aren't NATed.
5. Caller ID: on the agent's extension, turn on sending the caller's identity in **P-Asserted-Identity** or
   **Remote-Party-ID**, and turn on connected-line / caller-ID updates. On a Grandstream UCM, look for "Send PAI",
   "Send Remote Party ID" and caller-ID-update options on the extension; on Asterisk it's `send_pai=yes` or `send_rpid=yes`
   (with `send_connected_line=yes`, the default). See [Caller ID on transferred calls](#caller-id-on-transferred-calls).
6. Who may call the agent: it accepts calls (and caller-ID updates) only from `sip.allowed_sources`, which defaults to
   the registrar's address. Anything else gets a 403, because the agent trusts the caller ID that comes with a call.
   Also firewall the agent's SIP port to the PBX. Set `sip.realm` to the UCM's digest realm if you know it.
7. Keypad entry: set the extension's DTMF mode to **RFC2833** (the Grandstream default) or **SIP INFO**. In-band DTMF
   isn't detected. See [Keypad entry](#keypad-entry-dtmf).

### Caller ID on transferred calls

The agent reads the caller's number from P-Asserted-Identity first, then Remote-Party-ID, then From. Numbers with fewer
than `sip.min_external_digits` digits (default 10) count as internal extensions, not the caller's phone.

| How the call reaches the agent | What the agent sees | What it does |
|---|---|---|
| Direct, IVR or queue | The caller's number | Looks the caller up and greets them by name if found |
| Blind transfer by staff | The caller's number (the PBX places a new call on their behalf) | Same as direct |
| Attended transfer: staff call the agent first, then complete the transfer | First the staff extension, then, once the transfer completes, the caller's number in a re-INVITE or UPDATE (connected-line update) | During the staff part it treats the number as unknown and doesn't look it up. When the update arrives it stops talking, looks up the new number, greets the caller, and tells Claude that a new person is on the line. Anything staff said is kept as background |
| Attended transfer, PBX sends no identity update | The staff extension only | Asks the caller for the phone number on their account and uses `lookup_client`. A message never gets the desk extension as its callback number |
| Withheld caller ID | Nothing | Asks for the account phone number |

Every identity the PBX sent, with the raw headers, goes into the call log under `caller_id`. `sip-test` logs the identity
and the PIMS match for each call and update, so you can check your PBX's transfer types without cloud keys. In `simulate`,
type `/callerid 4105550142` to play a hand-over.

### Keypad entry (DTMF)

Callers can say a phone number or enter it on the keypad, and the agent mentions both when it asks. Digits are collected
until `#`, 10 digits (11 if the first is a 1), or a pause of `keypad.digit_timeout_s` (default 3 s). `*` starts over.
The agent reads the number back straight away, without waiting on Claude: "I have four one zero, five five five, zero
one four two. Is that right?" The digits are spoken as words in 3-3-4 groups, so the voice doesn't say "four hundred ten".
Claude sees the entry as `[caller keyed in: 4105550142]` followed by that read-back as its own turn. It waits for the
caller's yes before using the number for `lookup_client` or as a callback number, and asks for it again on a no. An entry
shorter than `keypad.min_digits` (default 10) gets "I only got four one zero five. Please enter the full phone number,
then press pound." Both lines are editable (`confirm_say`, `too_short_say`); `confirm: false` sends entries straight to
Claude with no read-back. A key press also stops the agent talking, as speech does.

**Press 0 for a person.** `keypad.operator_key` (default `0`), pressed on its own rather than inside a number being
keyed in, is the caller's way out to a person. While the clinic is open and not at lunch, the agent says
`keypad.operator_say` ("Okay, I'll connect you with a member of our team now. One moment.") and transfers straight away,
with no Claude round trip; if nobody answers, the call goes back to the assistant like any unanswered transfer. At lunch
or when closed, the press reaches Claude as `[caller pressed 0 to reach a person]` and is handled exactly like a spoken
request for a person, so `transfer_to_staff`'s lunch and after-hours rules apply. It works with number entry off
(`keypad.enabled: false`), is ignored while the caller is leaving a voice message, and `operator_key: ""` turns it off.
US phone numbers never start with 0, so it can't be mistaken for the start of a number. The greeting tells callers about it while
the clinic is open and not at lunch: `greeting.person_option` ("You can ask for a team member, or press 0, at any
time.") fills the `{person_option}` placeholder then, and the placeholder is dropped otherwise. Spoken requests for a
person need no word list: Claude is told to transfer whenever the caller asks for one, in any words. The `person` test
calls in `config/scenarios.yaml` cover "operator", "representative", "receptionist" and "a real person", and pressing 0,
open, at lunch and closed. The call log records an
`operator_key` action with whether the clinic was open and at lunch.

**Callback numbers** for messages get the same read-back, however the number was given. `take_message` won't record
until the number has been read back:
- **Keyed in:** the automatic read-back above already counts, so it records on the caller's yes.
- **Spoken:** the tool tells Claude to say "I have four four three, five five five, zero one nine nine. Is that right?"
- **Caller ID** (no number given): "Is four one zero, five five five, zero one four two the best number to reach you?"

Claude calls the tool again with `callback_confirmed: true` after the caller agrees. The flag is only accepted for a number
that was actually read back on this call: by the tool's sentence, the keypad read-back, or Claude saying the digits
in its own words (any agent line holding the ten digits counts, unless it was interrupted), so the caller is never asked
twice. `callback_number` and `callback_confirmed` are required fields in the tool schema: when they were optional,
Claude left the flag out on every retry and the message was never recorded. A refused call repeated unchanged gets
"You already made exactly this call..." in front of the refusal, so the model changes course instead of retrying until
it runs out of tool rounds. A call from an internal extension has no caller ID to offer, so Claude asks for a
number. The message record keeps `callback_confirmed`. Set `keypad.confirm_callback: false` to turn this off; the caller
ID wording is `keypad.callback_caller_id_say`.

Appointment requests from **callers not on file** get the same read-back. Without a confirmed callback number the request
isn't recorded, and if there's no usable caller ID (for example, a desk transfer) Claude asks for a number. For clients on
file nothing is asked: staff use the number in their record.

`keypad.enabled: false` turns keypad entry off and takes it out of the prompt. `sip-test` logs every key and each
completed entry, with its PIMS match. In `simulate`, type `/keys 4105550142#`.

## Commands

```bash
python -m vetagent prompt                  # print the system prompt rendered from script.yaml
python -m vetagent check-script            # check script.yaml for mistakes (same checks as the Script page)
python -m vetagent merge-settings          # add settings new in settings.example.yaml to settings.yaml (asks first)
python -m vetagent simulate                # type as the caller (real Claude, mock or real PIMS, no phone)
python -m vetagent simulate --caller ""    # unknown caller
python -m vetagent simulate --transfer-fails
python -m vetagent simulate --caller 6000   # a staff extension (attended transfer); then type /callerid 4105550142
                                           # /keys 4435550199 presses phone keys
python -m vetagent lookup 4105550142       # check the PIMS lookup
python -m vetagent nectarvet-note-types    # list NectarVet communication note types
python -m vetagent nectarvet-appointment-types  # appointment type ids for booking.types
python -m vetagent nectarvet-mcp-login     # sign in to NectarVet's MCP server with the agent's account (once, in a browser)
python -m vetagent nectarvet-mcp-tools     # list that server's tools, calling none (--json: full definitions)
python -m vetagent consistency --runs 5    # replay config/scenarios.yaml through Claude 5x each; compare decisions
python -m vetagent review --days 7         # review the agent's past calls (checks in code + Claude)
python -m vetagent draft-scenarios          # test-call drafts from calls staff marked as wrong (redacted)
python -m vetagent test-alert after_hours   # post a test alert to the after-hours Chat space
python -m vetagent web                     # call records page (serve it behind the reverse proxy)
python -m vetagent calllog status          # staff calls: what is queued, failed or waiting for a summary
python -m vetagent calllog requeue 123     # try a failed staff-call recording again
python -m vetagent calllog import OLD_DB   # one-time import of the old call-log transcripts (docs/calllog.md)
python -m vetagent sip-test                # register; answer with beep + echo; then transfer (no cloud keys needed)
python -m vetagent run                     # the real agent
```

Suggested order: `prompt` → `simulate` (tune the script) → `sip-test` against the clinic PBX → `run` with test calls.

## Transfers to staff

By default (`sip.transfer_mode: attended`) the agent never hands a caller to a phone nobody answers:

1. It rings `sip.transfer_target` itself, on a second call, while the caller hears a ringback tone. With several
   callers on the agent, staff can tell which one is coming: the desk phone shows the caller's name (or number) and
   urgency while it rings, for example "[agent's name]: Dana Morales, same day", with the caller's number.
2. If someone answers within `sip.transfer_ring_s` (default 24 s, about four rings), they first hear one line, for
   example "Hi, it's [agent's name] with a transfer: Dana Morales, same day. Miso vomiting since this morning. Connecting you
   now." The caller keeps hearing ringback meanwhile. Then the agent hands the caller over with REFER and Replaces and
   drops out of the call. The line is synthesized before the desk rings, so there's no pause when they pick up.
3. If nobody answers in time, the line is busy, or the caller hangs up, the agent stops ringing and stays with the caller.
   For an ordinary transfer, Claude says the team didn't pick up and offers a message or another try, as many times as
   the caller wants. Emergencies keep their fixed lines: the website referral outside lunch, an urgent message at lunch.

The name on the desk phone is sent as P-Asserted-Identity on the agent's ringing call, so the PBX has to trust
identity headers from the agent's extension (on Asterisk: `trust_id_inbound=yes`; on the UCM, check the
extension's caller ID or PAI trust options). Without that the phone shows the agent's extension, but staff still hear
the introduction. `sip.transfer_announce: false` turns both off.

Set the ring group's own no-answer timeout **longer** than `transfer_ring_s`, and don't let it fail over to voicemail
or another queue before then: whatever answers the agent's ringing call (a voicemail box included) counts as answered.
If the PBX refuses the hand-over after someone picked up, the agent hangs up the front desk's leg, logs an error,
and carries on with the caller as if nobody had answered. `transfer_mode: blind` restores the old behaviour: REFER
straight away, and the PBX decides what happens if nobody answers.

## Staff portal

`python -m vetagent web` serves the staff pages: **Messages**, **Calls**, **Live**, **Reports** and **Script** in the top bar, plus **Call pop** and the staff-call pages when those are on. In Docker it is the `portal` service; locally it needs the `web` extra (`pip install -e '.[web]'`). The [Messages](#messages-voicemail-replacement) inbox is described with the rest of the message settings below.

### Call records page

`python -m vetagent --settings config/settings.yaml web` serves the staff portal. Its Calls page lists the calls the
agent has handled, read from the JSON logs in `call_log_dir`.

With `calllog.enabled`, the same list also shows calls staff answered or made (chips "Answered by staff" or "Outgoing
call by staff", plus "Transferred from AI agent" when the agent handed that caller over just before). Each has its own
page with Claude's summary, the transcript of every leg and the recordings, and `/staff/pending` shows the
transcription queue with a **Try again** button. The outcome filter adds "Staff calls" and "Any AI agent call". See
[docs/calllog.md](calllog.md).

With `callpop.enabled`, the same process also runs the **Call pop** page: incoming calls from the PBX, with
the client and pets, on the page and as desktop notifications. See [Call pop setup](#call-pop-setup).

- **List.** Newest first: time, caller number, client and pet, urgency badge, the agent's summary, and chips
  for what happened (appointment request, message, time requested, transferred, transfer failed, emergency,
  hung up). You can search by number, client, pet or words in the summary, and filter by urgency, outcome
  and date range.
- **One call.** Summary and outcome, then **Actions taken** as a timeline with call times: caller ID
  hand-overs, keyed numbers, emergency phrases and the response, transfers (including failed ones), and each
  request or message with its details and callback number. A tool call the safeguards turned down appears as
  "Not done" with the reason. Below that: the agent's transcript, the caller ID headers, and a link to
  download the full JSON log.
- **Recordings.** If a `.wav`, `.mp3` or `.ogg` file sits next to a call's JSON log (same name), the page
  plays it. To link to the phone system's own recording or transcript page, set `web.recording_link` to its
  URL with placeholders `{call_ref}` (SIP Call-ID), `{caller_number}`, `{date}`, `{time}` and
  `{started_iso}`.
- **Access.** The page has no sign-in of its own. The clinic's reverse proxy handles TLS and allows clinic IP
  addresses only. The page shows client names, pets and transcripts, so make sure only the proxy can reach its
  port: keep `web.host` at 127.0.0.1 when the proxy runs on the same machine, or otherwise firewall the port to
  the proxy's address. Set `web.forwarded_allow_ips` to the proxy's address so logs show real client IPs. Pages
  aren't cached and can't be framed, and everything callers said is escaped.
- **Staff calls and call pop raise the stakes.** With `calllog` on, the page serves whole staff conversations and
  their audio; with `callpop` on, a live feed of who is calling. An IP allowlist alone then isn't enough: set
  `web.allowed_hosts` to the page's own name (otherwise a web page a staff member opens could reach the portal
  through DNS rebinding), and add a sign-in at the proxy (basic auth, or the clinic's single sign-on), at least
  for `/staff`. The portal logs a warning at start-up whenever `web.allowed_hosts` is empty: even without these, the
  page shows transcripts and changes things (Script page, corrections, read marks).

### Script page (editing script.yaml)

**Script** in the top bar opens `script.yaml` in an editor (or edit the file itself). Changes apply from the next
call, because the agent re-reads the script for every call.

To rename the agent, change `clinic.agent_name` and `clinic.agent_name_say` there; nothing else holds the name. The first is
the written name: the greeting, what Claude is told it is called, the desk phone and the line staff hear during a transfer,
and the call notes and appointment requests in NectarVet all use it. The second is how the voice says it, used only in the
text sent to Deepgram (blank: spoken as written). The name is in the script, not `settings.yaml`, because it is part of what
callers hear and so can be changed on this page without a restart. Docs, comments and portal labels say "the agent" (the
portal says "AI agent" where it is compared with staff).

- **Check** validates without saving and shows the changes against the live script. **Save** validates again and
  only writes the file if everything passes:
  - it's valid YAML with no key repeated in the same section (YAML would otherwise silently keep the last one)
  - every setting name is one the agent knows, so a misspelled setting is caught instead of ignored
  - every value has the right type and allowed value
  - every red-flag pattern compiles, and the prompt and the emergency lines render
- Sample values (a 555 phone number, the example clinic name, no emergency referral) are shown as warnings, not errors.
- **History.** Before each save the previous file is copied to `web.script_history_dir` (the last 100 are kept), and
  a line goes into `changes.log` there with the time and the address it came from. Any earlier version can be loaded
  back into the editor and saved again, or downloaded.
- **Safe writes.** The new file is written to a temporary file and swapped in, so a call never reads half a
  script. If someone else saved after you opened the page, your save is refused rather than overwriting theirs.
- **Access.** There's no sign-in, so anyone who can open the page can change what the agent says. Limit `/admin`
  at the reverse proxy to the computers that should have it, or set `web.script_editor: false`. The web process
  needs write access to the config folder (the agent itself only reads it).
- `python -m vetagent check-script` runs the same checks from the command line.

### Live page

**Live** in the portal's top bar shows the calls the agent has right now: a same-day or emergency badge as soon as
the agent decides the urgency or an emergency phrase or the Clef check fires (emergency rows are highlighted red), how
long each has been connected, the caller's number, the client once identified, what is happening now (talking, ringing the front desk, recording a
voice message) and for how long, and how many times the front desk was tried. It updates every few seconds.

The agent writes this to `live_status_file` (default `logs/live_calls.json`, in the folder the portal already shares)
on every change and every 10 seconds. The top of the page says whether the agent is running and registered with the
phone system: "Agent not running" when the file is more than 30 seconds old, and "Not connected to the phone system"
when registration has dropped (also logged as a warning). Nothing the caller said is written to it.

### Reports page

**Reports** in the portal's top bar shows how the clinic's calls went over a date range (the last 30 days by
default), from the records the portal already keeps.

With staff-call transcription on (`calllog.enabled`, see [docs/calllog.md](calllog.md)), the page opens with
**All phone calls**:

- **Headline numbers:** incoming calls, how many the AI agent handled alone, how many staff answered (and how many of
  those the agent transferred), outgoing calls by staff, staff time on the phone (in and out), and staff calls
  needing a follow-up.
- **All calls per day,** stacked by who handled them: AI agent only, answered by staff, outgoing by staff. A call the
  agent transferred that staff picked up counts once, as answered by staff. Desk-to-desk calls aren't counted.
- **What staff calls were about,** from Claude's summary of each staff call (appointment booked, refill, results
  given, message taken and so on), and how many had emergency words.

Without it the page notes that staff calls will appear once transcription is on. Then, for the **AI agent**:

- **Headline numbers:** calls, the share the agent handled alone, the share transferred, how many transfer tries
  staff answered, emergency calls, average and total call length, and the estimated AI cost (in all and per minute).
- **Agent calls per day,** stacked by outcome (handled by the agent, transferred, caller hung up).
- **Busy hours:** calls by the hour they started, and how many came while the clinic was open, at lunch, or closed.
- **Why people called** (by flow), **urgency**, **what was taken for staff** (messages, appointment requests,
  times requested, calls ended early) and how many calls staff marked as handled wrong.
- **Estimated cost:** Claude from each call's token counts, Deepgram from its length and the characters the agent
  spoke, at the prices under `reports:` in `settings.yaml`. After-call reviews, staff-call transcription and the
  phone line aren't included.

Hovering a bar shows its numbers, and each chart has a table with the same numbers. The page reads every record each
time, which is fine for the few thousand calls a month the clinic gets; records deleted by retention drop out of the
reports too.

## Staff calls (call summaries)

Every call the UCM records, including the ones staff answer or make, is transcribed by Deepgram's batch API and
summarized by Claude, and shows up in the portal's Calls list. It runs inside the `portal` service and is off until
`calllog.enabled` is true. This replaces the separate call-log container. More detail: [docs/calllog.md](calllog.md).

### Setting it up

1. **Mount the recordings.** Mount the UCM's recordings share on the server (CIFS/NFS, as call-log had it, e.g.
   `/mnt/PBX_Recordings_000B82F23C66`) and set `RECORDINGS_HOST_PATH` in `.env` to that folder. The `portal` service
   mounts it read-only at `/mnt/recordings`; nothing ever changes or deletes a recording.
2. **Keys.** Staff calls use the agent's own `DEEPGRAM_API_KEY` and `ANTHROPIC_API_KEY` from `.env`.
3. **Settings.** In the `calllog:` section of `settings.yaml` (missing? run [`merge-settings`](#updating-and-new-settings)), set:
   - `enabled: true`
   - `agent_extensions`: the AI agent's extension, so its calls (which it already transcribes) aren't sent twice.
     Not 6400, the front desk ring group.
   - `multichannel: false`: the clinic's UCM records mono 8 kHz WAV, so Deepgram tells the speakers apart itself.
     Check one file with `ffprobe` if the UCM settings change.
   - `backfill_months` (default 3): how many months of past recordings to transcribe at first start. Each one costs
     Deepgram and Claude time, so keep it small, and import the old transcripts first (below).
   - `summary_model` (default `claude-sonnet-5-5`; `claude-haiku-5-5` is much cheaper, compare on real calls).
4. **Grouping transfers (optional).** Fill in `callpop.ami_host`, `ami_username` and `AMI_SECRET` (an AMI user with
   `read = call,cdr`, no write). The recordings of one transferred call are then summarized together. This works
   even if the call-pop page itself is off.
5. **What Claude writes.** `staff_calls` in `script.yaml` (also on the Script page) holds the summary instructions
   and `also_note`, extra things to look for in every call.
6. **Import the old call-log transcripts** if call-log has been running (next section). Do this before the first
   start with `enabled: true`.
7. **Start it.** `docker compose up -d --build portal`, then watch `/staff/pending` (linked from the Calls page) fill
   and empty. `python -m vetagent calllog status` shows the same from the command line.
8. **Lock the portal down.** It now shows whole staff conversations and their audio: set `web.allowed_hosts` and a
   sign-in at the reverse proxy, at least for `/staff` (see Access, above).

Privacy: audio goes to Deepgram with `mip_opt_out=true` (not used for training) and `redact=pci` (card numbers
masked); only the transcript text goes to Claude. `keep_call_records_days` also clears staff-call transcripts and
summaries (overwritten on disk), and recordings already older than that are never sent. See [Record retention](#record-retention).

### Importing the old call-log transcripts

This copies call-log's finished Whisper transcripts (with their call grouping) so they stay searchable in the
portal. Unfinished or failed ones are left for the new backfill to pick up if they're inside `backfill_months`.
Run it once, **before** starting the portal with `calllog.enabled: true`; otherwise the backfill sends those months
to Deepgram first, and the import then skips them as already there.

```bash
(cd /path/to/call-log && docker compose stop transcriber)   # stop call-log first (its service is "transcriber")
# copy call-log's database and transcript files out of its Docker volume
docker run --rm -v call-log_transcriber-data:/old -v "$PWD/data/old-calllog:/out" alpine cp -r /old/. /out/
# import them into the portal's staff-call database
docker compose run --rm -v "$PWD/data/old-calllog:/old:ro" portal \
  calllog import /old/db/transcripts.db --transcripts /old/transcripts
```

It prints how many calls were imported, already there, or had no transcript. Imported calls keep their Whisper text
and show "(no summary)"; add `--summarize` to have Claude summarize every one of them (this costs a Claude request per
call). Running it again is safe: calls already imported are skipped. The defaults assume call-log's own paths
(`/mnt/nas/recordings` for the NAS, `/data/transcripts` for the text files); `--old-recordings` and
`--old-transcripts` change them.

### Day to day

- `/staff/pending` lists recordings waiting, being transcribed or failed. A failure is retried automatically
  (`max_attempts`, `retry_after_s`), then waits for **Try again** there or `python -m vetagent calllog requeue <id>`.
- Until the new pipeline has matched call-log for a week, both can run side by side: both only read the NAS. Give the
  portal its own AMI user, and move call-log off port 8080 (`WEB_PORT` in call-log's `.env`) if both run on the same machine.

## Call pop setup

The Call pop page is off until `callpop.enabled` is true. Short version (details and front-desk setup in
[docs/callpop.md](callpop.md)):

1. On the UCM, add an AMI user for the portal with `read = call,cdr` and no write permissions, and put its password
   in `.env` as `AMI_SECRET`.
2. In `settings.yaml`, fill in `callpop`: `enabled: true`, `ami_host`, `ami_username`, and `watch_trunks` (every
   inbound call on those trunks, once per call; usually what you want) or `watch_extension` (a call matching both pops twice).
3. Set `record_url` to a NectarVet client address with the client's id replaced by `{client_id}`.
4. Serve the portal over **https** through the proxy (browsers only allow desktop notifications there), open
   `/callpop` on each front-desk computer and press **Turn on desktop notifications**.
5. To check the AMI field names against the UCM, set `log_events: true`, run with `-v`, place a test call, then turn
   it off. `test_button: true` adds a **Test pop** button that fakes a call.

## Messages (voicemail replacement)

Messages take the place of the clinic's voicemail box. Set them up in the `messages:` section of
`config/script.yaml`.

- **Mailboxes.** Each message is filed in a mailbox (placeholders for now: Front desk, Medical team, and
  Billing and records). The agent picks one from each mailbox's `covers` text. Anything that fits none goes to
  `default_mailbox`, as do appointment requests and unfinished calls.
- **Voice messages.** When a caller asks to leave a message or voicemail, the agent calls
  `record_voice_message`. The clinic system then says `start_say` and listens without interrupting. The message
  ends when the caller says one of the `end_phrases` ("that's all", "that is all", "end of message"; phrases
  people say mid-message, like "I'm done", were removed), presses #, pauses for `end_silence_s` (8 s),
  says nothing for `no_speech_s`, or reaches `max_seconds`. The caller's exact words are attached to the
  message unchanged, and with `record_audio` so is their voice (a `.wav` next to the call log). The model only
  writes the topic and a short summary. The agent then asks if there's anything to add (more can be added
  to the same message) and confirms the callback number.
- **Emergencies still come first.** Red-flag words said during a voice message end it and go to the
  emergency path straight away (transfer while open, referral when closed). They are not left in a mailbox.
- **Hang-ups never lose a message.** If the caller hangs up mid-message, what they said and the recording
  are saved as a message, marked "saved on hang-up", with the caller ID as the callback number. With
  `unfinished_calls`, a caller who hangs up before any message, request or transfer still shows up in the
  inbox as "Call ended early", with everything they said, as long as they said at least
  `unfinished_min_words` words.
- **Inbox.** On the web page, **Messages** shows unread items first, with same-day and emergency items at
  the top, highlighted. The badge in the top bar counts unread items and turns red when any are urgent. Each
  item shows the mailbox, the callback number (and whether the caller confirmed it), the summary, the
  caller's own words and a player for their recording. **Mark read** and **Mark unread** move items between
  the Unread and All tabs, and you can mark everything on screen read at once. Filters cover mailbox, type
  (message, appointment request, time requested, call ended early), urgency and search. The calls list shows
  "N unread messages" on each call, and each call's page has its messages at the top. Read state is kept in
  `web.inbox_db` (SQLite). There's no sign-in, so read and unread aren't tied to a person.

## Alerts (Google Chat)

When an urgent message comes in, the agent posts it to a Google Chat space. There are two routes: one for
calls that start while the clinic is open (`alerts.open_hours`) and one for calls while it's closed
(`alerts.after_hours`). Open or closed is decided from the clinic hours in `script.yaml`. Each route has its
own space and rules, so office-hours alerts can go to the front-desk space and after-hours alerts to whoever
is on call.

1. In each Google Chat space: **Apps & integrations > Webhooks > Add webhook**. Your Google Workspace admin
   may need to allow webhooks.
2. Put the URLs in `.env` as `GOOGLE_CHAT_WEBHOOK_OPEN_HOURS` and `GOOGLE_CHAT_WEBHOOK_AFTER_HOURS`. They are
   secrets, because anyone with one can post in that space. They're never logged. Leave one blank to turn
   that route off; both can point to the same space.
3. Set `web.public_url` to the page's address through the reverse proxy, so alerts link to the call.
4. Check each route with `python -m vetagent test-alert open_hours` and `test-alert after_hours`.

Each route has these settings:

- `urgencies`: which urgencies alert (default emergency and same day).
- `kinds`: which kinds alert (message, unfinished call, appointment request, time request).
- `emergency_calls`: also alert after any call with emergency signs, even if it was transferred or referred
  to the ER, with the outcome.
- `include_details`:
  - With it on (the default), the alert shows the caller, callback number, pet, the summary, the caller's
    own words and a link to the call.
  - With it off, the alert says only "same-day voice message, Front desk" and links to the inbox, because
    call page addresses contain the caller's number.

`alerts.thread: day` keeps each day's alerts in one thread per space. What callers said is cleaned so it
can't add links or @-mention people. A failed post is retried (except when Google says the webhook doesn't
exist), and the outcome is saved in the call log under `alerts`. Alerts never hold up or break call handling.

## NectarVet

The adapter (`pims/nectarvet.py`) follows https://docs.nectarvet.com/: a GraphQL endpoint at `{host}/graphql`, OAuth client-credentials tokens from `{host}/api/public/oauth/token` (valid 15 minutes, cached and renewed automatically), and the `X-Auth-Type: server` and `X-Clinic-Name` headers on every call. A missing permission comes back as HTTP 200 with an `errors` list, so the adapter checks that list on every response.

Calls used:

| Purpose | GraphQL operation |
|---|---|
| Caller ID lookup | `clientsByPhoneNum(phoneNumber)` |
| Name lookup | `clientSearch(filter: {search})` |
| Pets for a client | `clientPatients(clientId)` (inactive/deceased filtered out) |
| Log the call | `addCommunication(input: CommunicationCreateSchema)` |

To turn it on:

1. Get sandbox `client_id`/`client_secret` from NectarVet. The sandbox host is `https://qa.nectar.vet` and the clinic code is `8z85zc`.
2. Ask NectarVet to grant read access to clients and patients and write access to communications.
3. In the clinic's NectarVet: *Settings > Integrations & Imaging > Third-Party Services*, enable the integration.
4. Create (or pick) a staff user to file the AI's call notes under, and set its id as `pims.nectarvet.employee_id`. `addCommunication` requires an employee.
5. Run `python -m vetagent nectarvet-note-types` and set `communication_type` to the phone-call key (default `PHONE`).
6. Set `pims.provider: nectarvet`.

**Read-only mode.** Set `pims.nectarvet.read_only: true` to run against real records without changing them. Client,
pet, open-slot and setup lookups still call NectarVet. The two writes, the call note (`addCommunication`) and the
appointment request (`addOnlineAppointment`), are not sent. Each one is logged at WARNING as
`NectarVet read-only: skipped <operation> (would-be id readonly-…), variables: {…}` with the full payload it would have
sent, and returns a made-up id starting `readonly-`, which is what the call record stores. Callers hear nothing
different. The agent logs a warning at startup while this is on, and in this mode a blank `employee_id` gives a
warning instead of an error. Read-only access to clients and patients (and appointments, for slots) is enough.

Still to confirm in the sandbox (marked `VERIFY` in the code): the phone format `clientsByPhoneNum` expects (digits only is assumed), and whether `addCommunication.patientId` takes `PatientSchema.id` or `patientId`.

### NectarVet's MCP server

NectarVet also has an MCP server, made for assistants that act for a signed-in staff member. The plan is to give the agent its
own NectarVet account and let it connect with that, as an alternative to the GraphQL API above. **Built so far:** the
sign-in and a command that lists the server's tools. **Not built yet:** using those tools on calls. That needs the
real tool list first, so `pims.provider` has no MCP choice yet and calls still use `mock` or `nectarvet`. Nothing in the code
can call an MCP tool, so these two commands can't read or change records.

The tools will go behind the same `PimsClient` interface: our code calls fixed tools (Claude never picks them), and
`read_only` and the rule that staff handle cancellations still apply.

How sign-in works: the server accepts only a person's browser login. Someone signs in once with the agent's account; after that the
saved refresh token gets new access tokens unattended. If NectarVet revokes or expires that login (a password change may
do it), someone has to run the login command again. How long a login lasts isn't published.

To set it up:

1. **Publish the client file.** `docs/mcp-client.json` tells NectarVet's sign-in service who is asking. It holds no
   secret, but it must be at the exact public address in its `client_id`. On GitHub: *Settings > Pages > Deploy from a
   branch*, branch `development`, folder `/docs`. This publishes everything in `docs/`, which is already public with the
   repository. Then check that https://cozy-cats-vet.github.io/vet-voice-agent/mcp-client.json opens. To host it
   elsewhere, change `client_id` in the file and in `pims.nectarvet_mcp`.
2. **Create the agent's account** in NectarVet as a staff user with its own email address, and give it the least access that
   works: see clients, patients and the calendar, book appointments, and add client communications. What the MCP lets
   it do follows this account's permissions.
3. **Sign in**, on the server that runs the agent:
   `docker compose run --rm vetagent nectarvet-mcp-login`. Open the address it prints in a private browser window (on any
   computer) and sign in with the agent's account. The browser then fails to load a `127.0.0.1` page, as expected; paste that page's
   address back into the command. It says which account signed in.
4. **List the tools:** `docker compose run --rm -T vetagent nectarvet-mcp-tools --json > nectar-tools.json`. The list
   describes the tools and holds no client data.

If the sign-in page says the client is unknown or not allowed, ask NectarVet to register the address from step 1 as a
client, or to issue a client ID for a native app with the redirect address `http://127.0.0.1:8765/callback` and refresh
tokens. Put an issued ID in `pims.nectarvet_mcp.client_id`.

The saved sign-in is in `auth/nectarvet-mcp.json` (git-ignored, left out of the image, readable only by its owner).
Anyone with that file can act as the agent, so treat it like a password. The server's response headers mark the clinic address
(`pims.nectarvet_mcp.url`) as deprecated and point to `https://app.nectarvet.com`; ask NectarVet which MCP address will last.

## Booking setup

The agent can offer real open times and request one, but it never books outright. Each request is created in NectarVet with `addOnlineAppointment` and status `ONLINE_REQUESTED`, the same as NectarVet's own online-booking requests. Staff accept or move it, and the caller is told the time is *requested* and that the team will confirm.

How requests are made on a call and every safeguard are in [call-handling.md](call-handling.md#booking-requesting-a-specific-time).

Setup: run `python -m vetagent nectarvet-appointment-types` and copy each allowed type's id into `booking.types[].pims_type_id`. Avoid types marked DEPOSIT, because NectarVet requires a payment for those. Set `booking.enabled: false` to turn booking off; the agent then only takes callback requests.

Still to confirm in the sandbox (marked `VERIFY` in the code):
- that these requests appear in NectarVet's online-request queue for approval
- whether `getAvailableAppointmentSlots` returns individual slots or wider availability windows (both are handled)
- whether NectarVet notifies the client when staff approve, or whether staff need to follow up
- the appointment permissions the key needs

## Privacy and data handling

- **What the model sees from the records:** only the client's name and id and each pet's name, species and whether an
  appointment is booked. Staff alerts, birth dates, visit history and appointment times are never sent to the model.
- **Looking a caller up** needs the account phone number, or the last name together with the cat's name. A name alone
  finds nothing. When a search doesn't come down to exactly one record, the reply names nobody, so callers can't fish
  for who is a client. The call page shows how a caller was matched (caller ID, phone number, or name and cat), which
  is not proof of identity.
- **Files:** the agent runs with umask 077, so call records, recordings and the inbox database are readable only by
  its own user. Set `keep_call_records_days` to delete records and recordings after that many days (0 keeps them).
  See [Record retention](#record-retention).
  `config/settings.yaml`, its earlier versions in `config/settings-history/`, and `.env` are git-ignored.
- **Logs:** what callers say and key in is logged only with `-v` (debug). Normal logs carry call events and numbers;
  the full transcript lives in the call record. Google Chat webhook URLs are never logged. Exception: with
  `pims.nectarvet.read_only` on, each skipped call note is logged in full (summary, requests and transcript), so
  protect and rotate those logs like the call records.
- **Web page:** besides the reverse proxy, set `web.allowed_hosts` so the page answers only to its own name (the
  portal warns at start-up while it is empty).
- **Clef emergency check** (`clef`, off by default): the last few lines of what was said on the call (by default 6)
  go to Cloudflare Workers AI with each caller line. Cloudflare lists the model as zero data retention. No records
  data is sent.
- **Staff calls** (`calllog`, off by default): recordings of calls staff answered go to Deepgram with model-training
  opt-out and card-number masking, and their transcripts (never audio) go to Claude for a summary. The portal then
  shows whole staff conversations, so keep it limited to clinic computers. See [docs/calllog.md](calllog.md).
- **Scenario drafts** from calls marked as wrong are redacted (numbers, emails, card dates, the client's and pets'
  names) and written under `logs/`, never into the repository; a person checks each one before it becomes a test.
- **After-call review** (`review`, off by default): with `use_claude` on, each agent call's transcript and actions
  (as in the call record) go to Claude for a grade. No audio and no records data beyond what the call record holds.

### Record retention

`keep_call_records_days` (default 0, keep forever) is the one setting for how long anything about a call is kept.
Once a call is older than that:

- **Agent calls:** the record (`.json`), its recording beside it (`.wav`, `.mp3` or `.ogg`), every voice message
  (`_msg<N>.wav`) and any half-written `.json.tmp` are deleted together. A call's age comes from the start time in its
  file name, so a record staff corrected or reviewed later still goes on time, with its audio.
- **Inbox:** read marks for messages of deleted calls are removed from `web.inbox_db`.
- **Staff calls:** transcripts and summaries are cleared from the call-log database (the job row stays, marked
  skipped, so the recording isn't sent to Deepgram again). Recordings on the NAS belong to the UCM and are never
  touched. The database overwrites deleted text on disk (`secure_delete`), so it can't be read back from free space.

The portal (`python -m vetagent web`) deletes them once a day at `prune_at` (clinic time, default `03:00`), so
nothing disappears during the working day; the agent itself never deletes anything. If the portal isn't running,
nothing is deleted until it is. Not covered: the application logs (`docker compose logs`),
which carry call events and phone numbers and follow Docker's own log rotation, and copies anyone downloaded.

## After-call review

With `review.enabled`, the portal reviews each of the agent's calls about a minute after it ends
(`src/vetagent/review.py`), in two parts:
- **Checks in code** (free, nothing sent anywhere): an emergency without the emergency response or a transfer; an
  emergency response while open with no transfer tried (unless the caller hung up first); a same-day call neither transferred nor left as a message; the
  agent saying "I've passed your message" or "I've passed that request" with nothing recorded; the same refused tool
  call three or more times; a call that ended before the agent finished.
- **A grade by Claude** (`review.use_claude`, on by default): the transcript and the agent's actions go to Claude with
  the script's `rules`, `decision_rules` and triage lists, and it returns findings as JSON (severity, the rule, the
  words that show it, what should have happened) and the urgency the triage lists give. When that urgency differs from
  the one recorded, a finding is added in code.

The result is saved in the call record under `review`. A call with any high or medium finding shows a **Needs review**
chip, the call list has a **Needs review** filter, and the call page has an **After-call review** card. To review past
calls: `python -m vetagent review --days 7` (`--no-claude` for the checks in code only, `--force` to review again).

**Cost.** Only the agent's own calls are graded, one Claude request each: about 3,000 to 6,000 input tokens (the rules,
decision rules and triage lists, plus a typical transcript and action list) and up to about 800 output tokens. At
Sonnet 5.5 prices ($2 / $10 per million input / output tokens, December 2026) that is roughly 1 to 2 cents a call.
The clinic gets about 1,070 inbound calls a month (old call-log data, Aug and Dec 2026), so even if the agent took
every one the review would cost about $10–20 a month; in practice the agent answers only the calls the front desk
passes to it, so less. With `review.model: claude-haiku-5-5` ($0.10 / $0.50 per million) it is about a tenth of a
cent a call, around $1 a month at most. With `review.use_claude: false` only the free checks in code run and nothing
is sent anywhere. Long calls cost proportionally more (the transcript is most of the input).

### Calls handled wrong become test calls

Each call page has a **Was this call handled wrong?** form: staff pick the urgency it should have had and say what
should have happened. The mark is saved in the call record under `correction` (and can be removed). Then:

```bash
python -m vetagent draft-scenarios            # every marked call; --days 30 for recent marks only
```

writes `logs/scenario-drafts/drafts-<time>.yaml`, one scenario draft per marked call: the caller's lines in order,
the same weekday and clinic time moved to the scenario week (Dec 14–20, 2026), the mock client's number and names
in place of the real ones, and `expect.urgency` from the mark. Before anything is written, runs of 7 or more digits
(spoken or written: phone, card and account numbers) are replaced, emails and card expiry dates removed, and the
client's and pets' names from the record swapped for the mock client's. Names the record doesn't hold (staff,
family, other people) can't be caught reliably, so a person reads every line, rewords the turns so each answers the
question the agent should ask next, checks the expectations, and only then copies the draft into
`config/scenarios.yaml` (tag `from_real_call`). The drafts file stays out of git (`logs/` is ignored).

## Consistency check

```bash
python -m vetagent consistency --runs 5                 # every scenario in config/scenarios.yaml
python -m vetagent consistency --runs 10 --only sick_same_day
python -m vetagent consistency --runs 3 --tag emergency  # only scenarios tagged emergency
python -m vetagent consistency --runs 3 --fail-on expected  # exit 1 only when a scenario misses expectations
```

Each scenario is a scripted call: caller ID, a fixed clinic time (so open/closed never depends on when you run it) and
what the caller says turn by turn. Keypad presses and PBX caller-ID updates can be scripted too. Every run goes through
the real model with the real script and tools, against the mock PIMS and a temporary log folder, so nothing reaches
NectarVet. For each scenario the report lists how often the runs agreed on each decision:
- the flow
- the urgency
- the outcome (transferred, ended, or still talking)
- the tools called, in order (`!` marks a refused call)
- what was recorded for staff
- red flags

It also shows how often the runs matched the scenario's checks. Wording isn't compared. There are three kinds:
- `expect`: the exact value of a decision (`urgency: same_day`, `requests: ["message:same_day"]`).
- `includes`: items that must appear in a list field (`tools: [take_message]`: a message was really recorded).
- `excludes`: values that must never appear (`outcome: [transferred]` on a closed day, `urgency: [emergency]` for a
  calm answer, `tools: [find_slots]` for a new client).

Each scripted line counts as one whole utterance. If the agent is recording a voice message, the line ends it, as a
real caller's pause would (the runner doesn't wait `end_silence_s`); before this, every later line went into one voice
message. Lines after the call has ended are skipped, so a spare closing line at the end of a scenario costs nothing
and keeps a run from stopping one question short.

A broken `includes`/`excludes` rule shows as `*rule ... (in N of M runs)`. The full JSON report with every transcript
goes to `logs/consistency/`. The command exits non-zero if any scenario varied or missed a check (`--fail-on any`, the
default), or only when one missed a check (`--fail-on expected`, for automated runs where harmless differences such as
the number of tool calls shouldn't fail the build).

`config/scenarios.yaml` holds 64 scenarios, tagged so a group can be run alone (`--tag`): emergencies the phrase list
catches (open, closed, lunch, Christmas, a failed transfer, a failed transfer at lunch, a caller asking which hospital, a routine call that turns into one), emergencies only
Claude or Clef can catch (`model_only`), calm answers that must not become emergencies ("no blood", past history,
good news), same-day problems in every clinic state (open, lunch, Saturday, just after closing, Christmas, a transfer
nobody answers), routine problems, booking and appointment requests (surgery, a new client open, at lunch and closed), cancelling or rescheduling (open, lunch, closed), messages
(records, billing, a withheld number, a pet sitter, two reasons in one call), general questions, asking for a person
(open, lunch, closed), end of life, and cats only. Only list what the clinic has decided is correct.

`pytest` also checks the bank for free: every scenario's expected red flags must match what the phrase list finds in
its caller lines, so a red-flag edit that breaks a scenario fails before any Claude run. Each run costs about as much
as a short call: the 11 original scenarios × 3 runs cost about $1 on Sonnet 5.5 (December 2026), so the full bank × 3
is roughly $5–6.

When a decision varies, read the transcripts. Then tighten the matching flow, triage item or decision rule, or move
that decision into code.

## Branches, merging and releases

History stays linear, with no merge commits:

- **Work happens on a branch off `development`** and goes back in through a pull request into `development`.
- **Pull requests are squash-merged.** It's the only merge button the repository allows (merge commits and rebase
  merging are switched off), so each PR becomes one commit on `development`, titled with the PR title and carrying
  the PR description. The branch is deleted automatically once it merges.
- **Releases fast-forward `main` to `development`**, not through a pull request:

  ```
  git fetch origin
  git push origin origin/development:main
  ```

  `main` then points at exactly the same commit as `development`, so there is no merge commit and the two never
  drift apart. The push is refused if `main` has anything `development` doesn't (it is a fast-forward only, never
  `--force`); if that happens, fast-forward `development` to `main` first (`git push origin origin/main:development`)
  and check what was on `main`. Pushes to both branches run `pytest` (see Automated checks), so check that the run on
  `development` passed before releasing.
- **Don't open a pull request from `development` into `main`**: GitHub would squash it into a new commit on `main`,
  and the next release would show the same changes again or conflict.

Older history (before December 2026) still has the merge commits from that time; it isn't rewritten.

## Automated checks

`.github/workflows/tests.yml` runs on GitHub:
- **`pytest`** on every pull request and every push to `main` and `development`. Free; no keys needed.
- **The scenario check** (`consistency --runs 3 --fail-on expected`, real Claude, mock PIMS, Clef off) only when
  started by hand (Actions > tests > Run workflow, with the runs per scenario and an optional tag). It never runs on
  its own, so pushes and pull requests cost nothing; run it (or `python -m vetagent consistency` locally) after a
  change to `config/script.yaml` or the agent code that makes decisions.
  It needs the `ANTHROPIC_API_KEY` repository secret (Settings > Secrets and variables > Actions); without it the job
  notes that it was skipped and passes. The text report and the JSON with every transcript are kept as the
  `scenario-report` artifact for 30 days; they hold only scripted calls, never real callers. A full run costs about
  $5–6 on Sonnet 5.5.

Script edits made on the portal's Script page don't go through GitHub, so they aren't checked automatically: run
`python -m vetagent consistency --runs 3` (or `--tag` for the part you changed) after a significant edit.

## What has been tested

- **`pytest`: 564 tests**, run with a scripted fake Claude, the mock PIMS and fake speech. They cover:
  - **Calls:** the appointment flow, same-day routing (transfer while open, urgent message when closed or after a failed
    transfer), emergency transfer while open, after-hours referral, failed-transfer recovery, trying an unanswered
    transfer again, what the desk sees and hears about the caller being transferred, the transfer/hang-up race, and
    pressing 0 for a person (straight to the front desk while open, a request for a person at lunch or closed, 0 inside a
    number staying a digit, turned off, with number entry off, and an unanswered 0 transfer), and the greeting offering
    a person only while someone is there to answer, and the agent's name spoken as
    `agent_name_say` (greeting and transfer introduction) while records and the desk phone keep the written name, and a
    rename in the script reaching every place the name is seen or heard.
  - **Command line:** `prompt` prints the system prompt rendered from the script.
  - **When things go wrong:** Claude down or declining (open and closed), a failed emergency transfer (and the note to end the call), a failed transfer
    with Claude down, no transfers after hours, lines that can't be interrupted, the silence reprompt and goodbye, the
    call time limit, the website referral in the fallback lines (no hospital name or number), and the startup warning for sample values.
  - **Red flags:** a must-match and a must-not-match list of cat phrasings (such as "he stopped breathing" matching
    while "no straining in the litter box" doesn't; "no longer breathing", "I don't think he's breathing", "not
    able to stand" and "not responding" matching while "not responding to the antibiotics" doesn't), "no blood" after vomiting not firing, past history not firing, the 58 labeled lines in
    `bench/clef/cases.jsonl`, and cat words such as kitten, kitty and feline.
  - **Clef emergency check:** the Cloudflare request (account, token, the last lines of the call, the triage list) and
    reply envelope, thresholds, its urgency choice vetoing a middling score (and a near-certain score needed when it says routine), goodbye lines not sent, every vote logged, off unless configured, a flag before the reply (reply dropped, emergency transfer), a
    flag after it (emergency line follows, history kept valid), a failed check ignored, and the phrase list going
    first without waiting for Clef.
  - **Caller ID and keypad:** SIP header parsing, internal-extension callers, the attended-transfer hand-over, only the
    PBX allowed to send calls, cleaned display names, keypad entry (`#`, digit count, timeout, `*` to start over with a
    spoken prompt, read-back, too-short prompt, barge-in), callback read-back (including Claude's own read-back,
    required fields, and a repeated refusal).
  - **Records and privacy:** lookups (phone, or last name with cat's name; a name alone refused; shared numbers name
    nobody), hidden record fields, new clients (transferred while open; a callback request at lunch, when closed, or after an unanswered transfer) and their wording, the cats-only rules, record retention (every file of an old call by its
    start time, inbox read marks, the portal's nightly run and its time across a daylight-saving change, overwriting deleted staff-call text).
  - **Booking:** every safeguard, nearest times when nothing matches, a repeated search, a third search in one turn, and the NectarVet slot and request calls.
  - **Messages:** words and recording attached, ending by phrase, #, pause or silence, hang-ups, emergency words during
    a message, unfinished calls, mailboxes.
  - **Alerts:** office-hours and after-hours routes, rules, minimal mode, emergency alerts, retries, threading, the
    webhook URL kept out of logs.
  - **Web page:** the inbox (ordering, read/unread, filters, audio, cross-site and oversized requests, unsafe
    redirects), the calls list, search, filters, paging, actions, recordings, escaping, unsafe file names, the host
    check, records from two calls in the same second, and the Script page (check vs save, invalid YAML, repeated
    keys, misspelled settings, bad patterns, history and restore, refusing to overwrite someone else's save), the
    Live page (the agent's status file, stale or stopped agent, the feed, ringback tone, an emergency shown at once),
    and the Reports page (counts, transfer answer rate, open/lunch/closed, cost estimate, charts, staff and outgoing calls, bad dates).
  - **Merging new settings:** additions placed beside their neighbours with their comments, every setting in the real
    example removed and brought back, existing lines unchanged, different layouts (indentation, one-line and empty
    sections, Windows line endings), made-up values, missing secrets, changed defaults and unknown settings pointed
    out, no stored value printed, asking first, the kept copy, an edit made meanwhile, and the example listing every
    setting in the code. Also run through Docker Compose with an older settings file (without the pjsua2 build): file
    owner and permissions kept, and the read-only `vetagent` service refused.
  - **Prompt and consistency:** rendering and caching stability, decision rules, phrases and examples, the cancel-or-reschedule flow going to a person, and the
    consistency runner (scoring, pinned clock, includes/excludes rules, tags, a scripted line ending a voice message, the scenario bank's size and its red
    flags matching the phrase list).
  - **Holidays and lunch:** closed all day on a holiday, next opening skips holidays, emergencies only at lunch, an
    unanswered emergency transfer at lunch taking an urgent message, no lunch line or instruction naming an emergency
    hospital, the lunch callback wording, and invalid dates or times refused (also on the Script page).
  - **After-call review:** each check in code, the grading prompt and schema, saving findings (most severe first),
    a failed grade, records skipped while fresh or reviewed, the background worker, and the portal's chip, filter and
    card.
  - **Calls marked as wrong:** the form (mark, remove, bad input, cross-site refused), redaction of card and phone
    numbers (written and spoken), emails, expiry dates and names, the scenario week, and drafts that load as
    scenarios with no personal details.
  - **Call pop:** AMI login and refused logins, a silent connection dropped, a bad event not dropping it, which AMI events pop (trunk or extension, one pop
    per call until hang-up, outbound never), the caller lookup arriving after the pop, the live page and its
    script policy, the test button's cross-site check, and a tab that falls behind reconnecting.
  - **Staff calls:** recording names and direction, finished-file detection, backfill and retention, agent and
    too-short recordings skipped, the Deepgram request (training opt-out, card masking) and response, retries,
    restart recovery, joining a transfer's legs (never with an unrelated call), the summary prompt and red flags,
    the old call-log import, and the portal list, detail, audio and queue pages.
  - **NectarVet client** against a mock shaped like the docs: field mapping, tokens, permission errors,
    `addCommunication`, and read-only mode (lookups and slots still sent, call notes and appointment requests skipped
    and logged with their payload and a `readonly-` id, the setting passed through).
  - **NectarVet MCP sign-in** against a stand-in server: wrong or foreign answers refused before the code is sent, the
    private token file, renewal, two processes renewing at once, a lost sign-in, and listing tools (JSON and event
    stream) without calling any. Tool listing was also run once against the official MCP SDK's server, and the sign-in
    link was built from the live server's public metadata. Nobody has signed in to the live server yet.
- **SIP against a local Asterisk PBX** (`sip-test` mode): registration, answering, two-way audio (beep and echo), and
  blind transfer to the "front desk" extension. A call from an address outside `sip.allowed_sources` was refused with
  403.
- **Attended transfer against a local Asterisk 20** (`sip-test` mode, December 2026): the front desk answering (the
  caller ended up bridged to the desk phone and both agent legs closed), nobody answering (ringing stopped at
  `transfer_ring_s` and the caller stayed with the agent), a busy desk (486, given up at once), and the caller hanging
  up while the desk rang (the desk stopped ringing). With `trust_id_inbound=yes` the desk phone showed
  `"<agent name>: Dana Morales, same day" <sip:4105550142@…>` while ringing, and a recording at the desk had the 2 s
  introduction right after answering, then the caller. The live status file showed the call while connected, was empty
  afterwards, and said "stopped" after Ctrl-C.
- **Caller ID against the same Asterisk:** direct call, blind transfer (REFER) and attended transfer (REFER with
  Replaces). Updates arrived as P-Asserted-Identity via re-INVITE, and as Remote-Party-ID via re-INVITE or UPDATE; all
  were picked up. With no identity headers, the agent stayed on "internal extension" as intended.
- **Keypad against the same Asterisk:** RFC 2833 and SIP INFO both delivered every key exactly once.
- **Not yet tested against the live services:** Claude, Deepgram and NectarVet weren't reachable from the build
  environment. Call pop and staff calls haven't yet run against the clinic's UCM (AMI field names), NAS share,
  Deepgram batch API or Claude summaries. Run `simulate` with your Anthropic key first, then `run` with Deepgram.
