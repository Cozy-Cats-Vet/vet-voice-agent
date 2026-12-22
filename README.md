# Cozy Cats Vet AI phone receptionist

An AI phone receptionist for a cats-only veterinary clinic, plus a web portal for the front desk. It runs on the clinic's
own server, next to the phone system, and answers calls the front desk passes to it. These docs call it "the agent"; the
name callers hear is `clinic.agent_name` in `config/script.yaml`.

**Status:** proof of concept, not yet in production. It runs against test records (NectarVet in read-only mode or a
mock) until the clinic signs off on the call rules and the go-live setup is done.

## What it does for callers

The agent answers as an ordinary extension on the clinic's phone system (a Grandstream UCM). On each call it:

- greets the caller, by name when caller ID matches a client in NectarVet, the clinic's practice-management system;
- sorts the call: a cat that has died, a sick or injured cat, cancelling or rescheduling, a routine appointment, a
  refill, or a general question, and asks that type's questions one at a time;
- decides urgency from the clinic's triage lists, and watches every sentence for emergencies with a fixed list of
  emergency phrases, an optional second AI check, and its own judgement;
- transfers emergencies, same-day problems, cancellations, new clients and anyone who asks for a person to the front desk while the
  clinic is open. It rings the desk itself and hands the caller over only once someone answers, telling them who is
  coming. If nobody answers, the caller can leave a message or try again;
- after hours, on holidays and at lunch, follows the clinic's rules: emergency hospital referral when closed (never at
  lunch), urgent messages for same-day problems, messages and appointment requests for everything else;
- takes messages (voicemail-style, with the caller's own words and recording) and appointment requests that staff
  confirm. It never books, diagnoses, quotes prices or gives medical advice;
- files every call in NectarVet as a client communication.

The full rules, with the emergency phrases, example calls and the decisions waiting for the clinic's sign-off, are in
**[How the agent handles calls](docs/call-handling.md)**.

## What staff get

The portal (in a browser at the front desk) has:

- **Messages:** the inbox that replaces voicemail, urgent items first, with each caller's words and recording.
- **Calls:** every call the agent handled, with its transcript and what it did. With staff-call transcription on,
  calls staff answered or made are listed too, with an AI summary.
- **Live:** the calls the agent has right now, how long each has been connected, and which are urgent or being
  transferred.
- **Reports:** calls per day and hour, outcomes, urgency, staff and outgoing calls, and the estimated AI cost.
- **Script:** an editor for the call rules, with checks before every save and a history of past versions.
- **Call pop** (optional): the caller's client record and cats as soon as the phone rings.

## How it fits together

```
 Caller ─▶ clinic phone system (UCM) ─▶ the agent (on the clinic server) ─▶ front desk (attended transfer)
                       │                    │  ├─ Deepgram: speech to text, text to speech
                       │                    │  ├─ Claude: the conversation and decisions
                       │                    │  ├─ Cloudflare Clef: second emergency check (optional)
                       │                    │  └─ NectarVet: client lookup, call notes, appointment requests
                       └─ recordings ─▶ portal (staff web pages, same server) ◀─ front-desk browsers
```

Two Docker containers run on the clinic server: the agent and the portal. Nothing reaches in from the internet; the
only traffic out is HTTPS to the AI services, NectarVet and (optionally) Google Chat. The architecture, the path of a
call through the system, what each cloud service receives, setup and operations are in the
**[technical guide](docs/technical.md)**.

## Documentation

| Document | For | What's in it |
|---|---|---|
| [docs/call-handling.md](docs/call-handling.md) | Vet, practice manager, anyone changing the rules | How every kind of call is handled, triage lists, emergency phrases, example calls, links to the YAML files, decisions to approve |
| [docs/technical.md](docs/technical.md) | Whoever runs or changes the system | Architecture, call path, cloud AI connections and costs, setup, PBX, portal, privacy and retention, testing, releases |
| [docs/calllog.md](docs/calllog.md) | Technical | Staff-call transcription and summaries |
| [docs/callpop.md](docs/callpop.md) | Technical, front desk | Call pop setup |
| [CLAUDE.md](CLAUDE.md) | Anyone changing the code | Working rules: docs follow code, git workflow |

## Quick start

On the clinic server (Docker builds everything, no Python install needed):

```bash
cp .env.example .env                                 # API keys, SIP password, NectarVet credentials
cp config/settings.example.yaml config/settings.yaml # phone system, extension, transfer target
docker compose up -d --build                         # agent + portal
```

After a `git pull`, add any new settings to your `settings.yaml` (it shows them and asks first; your own values and
comments stay as they are), then restart:

```bash
docker compose run --rm --build portal merge-settings
docker compose up -d --build --force-recreate
```

Details: [Updating](docs/technical.md#updating-and-new-settings).

On a development machine, to change the code or script and run the tests:

```bash
pip install -e ".[dev,web]"
pytest
python -m vetagent simulate                          # talk to the agent by typing (no phone needed)
```

See [Setup](docs/technical.md#setup) and [Commands](docs/technical.md#commands) for the rest.

## Working on it

Changes go through a pull request into `development`, squash-merged; releases fast-forward `main` to `development`.
Every change updates the docs to match in the same pull request. Details: [CLAUDE.md](CLAUDE.md) and
[Branches, merging and releases](docs/technical.md#branches-merging-and-releases).
