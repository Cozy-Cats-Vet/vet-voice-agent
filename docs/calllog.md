# Staff calls (ported from call-log)

Every call the UCM records, including the ones staff answer, appears in the portal's **Calls** list next to the AI
agent's calls. Recordings are transcribed by Deepgram's batch API and summarized by Claude. This replaces the
separate call-log container, which transcribed locally with Whisper and had no summaries.

```
UCM ──writes .wav──▶ NAS share ──read-only mount──▶ portal (python -m vetagent web)
                                                     ├─ watch: finished recordings (size stops changing)
                                                     ├─ transcribe: Deepgram /v1/listen (nova-3, batch)
UCM ──AMI (read-only)──▶ same AMI login as call pop ─┼─ group: legs of a transferred call share a Linkedid
                                                     ├─ summarize: Claude, JSON fields like the agent's calls
                                                     └─ Calls list, Reports, /staff/<call>, /staff/pending
```

## What it does

- **Finding recordings.** The UCM writes a recording while the call is going. A file counts as finished once its size
  stays the same for `stable_scans` scans (15 s apart) and it is at least `min_age_s` old. This month is scanned
  every 15 s (and last month for the first day of a new month); the `backfill_months` before it every 30 minutes at
  a lower priority. Files untouched for a day are taken as finished at once.
- **Skipped recordings.** Recordings on `agent_extensions` (the AI agent's own calls, which it already transcribes)
  and recordings shorter than `min_seconds` are not sent anywhere.
- **Transcription.** One HTTPS request per recording (`deepgram_model` nova-3, `language` en-US) with `mip_opt_out=true` (not used for Deepgram's model
  training), `redact=pci` (card numbers masked), speaker labels (`diarize`, or `multichannel` if the UCM records
  each side on its own channel) and `stt.keyterms` + `calllog.keyterms` as vocabulary hints. `parallel` requests at
  once; a failure is retried after `retry_after_s`, up to `max_attempts`, then shown on the queue page with a
  **Try again** button.
- **Grouping.** With an AMI login (the `callpop` one, even if the call-pop page is off), a transfer's recordings are
  joined into one call and summarized together. A recording is only joined to a call whose legs started nearby and
  share its caller number or extension, and only when exactly one call fits; otherwise it stays on its own. Without AMI every recording is its own call.
- **Summary.** Once every leg is transcribed and nothing has changed for `settle_s`, Claude (`summary_model`, default
  `claude-sonnet-5-5`) writes: client name, cats, reason, outcome, follow-up, urgency and a short summary. Only the
  transcript text is sent. The instructions are `staff_calls` in script.yaml (editable on the Script page).
  Emergency words are found with the agent's own `red_flags` list, in code.
- **Calls list.** Staff calls carry an "Answered by staff" or "Outgoing call by staff" chip, plus "Transferred from AI agent" when the agent
  handed the same caller over in the 15 minutes before, with a link to the agent's call. The outcome filter has
  "Staff calls (in and out)" and "Any AI agent call". Outgoing calls (a staff extension dialing out) are
  transcribed and summarized the same way; the number shown is the one dialed. Search covers transcripts, summaries and phone numbers.
- **Reports.** The Reports page adds an "All phone calls" section: incoming calls split between the AI agent and
  staff, outgoing calls by staff, staff time on the phone, follow-ups, a per-day chart by who handled each call and
  the summary outcomes of staff calls. A call the agent transferred and staff answered counts once; recordings with
  no outside number (desk to desk) are left out.
- **Retention.** `keep_call_records_days` also clears staff-call transcripts and summaries, in the portal's
  nightly run at `prune_at` (the database overwrites deleted text on disk), and recordings
  already older than that are never sent to Deepgram, even inside `backfill_months`. Recordings on the NAS
  belong to the UCM and are never changed or deleted.

## Setting it up

1. Mount the UCM's recordings share on the host (as call-log had it, e.g. `/mnt/PBX_Recordings_000B82F23C66`) and
   set `RECORDINGS_HOST_PATH` in `.env`. The `portal` service mounts it read-only at `/mnt/recordings`.
2. In the `calllog:` section of `settings.yaml` (missing? run `merge-settings`, see
   [technical.md](technical.md#updating-and-new-settings)), set `enabled: true` and
   `agent_extensions` to the agent's extension. `DEEPGRAM_API_KEY` and `ANTHROPIC_API_KEY` are the agent's own keys.
3. For grouping, fill in `callpop.ami_host`, `ami_username` and `AMI_SECRET` (an AMI user with read = call,cdr).
4. Check one recording first: `ffprobe` (or any audio tool) on a .wav from the share. If it has 2 channels, set
   `multichannel: true`.
5. If call-log has been running, import its transcripts now, **before** the portal starts with `enabled: true`
   (see below). Otherwise the backfill scan sends the last `backfill_months` of audio to Deepgram first, and the
   import then skips those calls as already there: you pay twice and lose the old transcripts.
6. `docker compose up -d --build portal`, then watch `/staff/pending` fill and empty.
7. The portal now shows staff conversations: set `web.allowed_hosts` and a sign-in at the proxy ([technical.md](technical.md#call-records-page), Access).

### Bringing over the old transcripts

Do this before the first start with `calllog.enabled: true` (step 5 above; the import itself works with it off).
Stop the old call-log container (`docker compose stop transcriber` in its folder), then copy its database and transcript files out of its `transcriber-data`
volume and import them once (finished transcripts only; they keep their Whisper text and get no summary unless
you add `--summarize`):

```bash
docker run --rm -v call-log_transcriber-data:/old -v "$PWD/data/old-calllog:/out" alpine cp -r /old/. /out/
docker compose run --rm -v "$PWD/data/old-calllog:/old:ro" portal \
  calllog import /old/db/transcripts.db --transcripts /old/transcripts
```

Recordings that call-log hadn't finished are picked up again by the backfill scan if they are inside
`backfill_months`.

### Running both side by side

Until the new pipeline has matched call-log for a week, leave call-log running. Both only read the NAS. Both log into
AMI, so give the portal its own AMI user. Note both default to port 8080 if they run on the same machine; call-log's
`WEB_PORT` can move it.

## Commands

```bash
python -m vetagent calllog status       # counts, queued audio, the next 20 recordings and their errors
python -m vetagent calllog requeue 123  # try recording 123 again
python -m vetagent calllog import OLD_DB [--transcripts DIR] [--summarize]
```

`--old-transcripts` is the folder the old container kept its .txt files in (default `/data/transcripts`, call-log's
own path); `--transcripts` is where they are now.

## Not ported

- call-log's archive browser (transcribe one file from a month outside the backfill window). Raise
  `backfill_months` instead, or ask for it back.
- The Whisper engine and its tuning settings.
