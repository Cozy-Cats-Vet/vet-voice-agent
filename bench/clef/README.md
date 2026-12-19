# Clef-flash on CPU: test kit

Tests whether Cloudflare's open-weight Clef-flash decision model, running on the clinic server's CPU, is fast and
accurate enough to make live call decisions (emergency check, urgency, which flow). Nothing here is wired into the
agent.

## Run it on the clinic server

```sh
git clone --branch claude/project-thread-91y0nq https://github.com/Cozy-Cats-Vet/vet-voice-agent clef-test
cd clef-test/bench/clef
docker compose up -d clef            # first start downloads the model (6 GB), then starts the server
docker compose logs -f clef          # wait for "server is listening", then Ctrl-C
docker compose run --build --rm viability    # 5-15 minutes; prints the report and saves results/report.md + report.json
docker compose down                  # stops it; the model stays in the clef-models volume for next time
```

To remove everything afterwards: `docker compose down -v` (also deletes the downloaded model).

## Or test Clef hosted on Cloudflare (no local model)

1. In the Cloudflare dashboard, note your Account ID, and create an API token with **Workers AI: Read** and
   **Workers AI: Edit** (My Profile > API Tokens > Create Token, or the "Workers AI" template).
2. Put both in `bench/clef/.env` (it's git-ignored):
   ```
   CLOUDFLARE_ACCOUNT_ID=...
   CLOUDFLARE_API_TOKEN=...
   ```
3. Run `docker compose run --rm viability-cloud`. It runs every check (full question set, 3 repeats, late-in-call turns,
   3 calls at once) from the clinic's network, so the latency includes the internet round trip. Report:
   `results/cloud/report.md`. The test sends only the made-up lines in `cases.jsonl`, about 200 requests (well under
   a cent). `CLEF_MODEL=clef` tries the larger model.

## What's in it

- `clef-model`: one-shot download of `Cloudflare_clef-flash-<quant>.gguf` from huggingface.co/bartowski/Cloudflare_clef-flash-GGUF
  into a Docker volume. Skipped when the file is already there.
- `clef`: llama.cpp's CPU server image (`ghcr.io/ggml-org/llama.cpp:server-b13499`; Clef needs b11430 or newer) serving
  the model's `/v1/systemone` decision endpoint on `127.0.0.1:8090`. Capped at `CLEF_CPUS` cores and 12 GB of memory, so the
  server's other work keeps running.
- `viability`: builds from this repo and runs `viability.py`, using the agent's own `config/script.yaml` (triage lists,
  flows) and its red-flag code. It checks, on 58 labeled caller lines:
  - emergency recall and false alarms, compared with today's red-flag phrases, plus urgency and flow accuracy
  - determinism: the same input three times gives the same answer
  - latency for a short turn and for a turn late in a call (about 500 tokens of transcript)
  - latency with `CONCURRENT_CALLS` calls at once

## Settings

Put these in a `.env` next to `docker-compose.yml`, or before the command (`CLEF_THREADS=16 docker compose up -d clef`).

| Setting | Default | Meaning |
|---|---|---|
| `CLEF_QUANT` | `Q4_K_M` | Model file. `Q8_0` (9.7 GB) is more exact and slower. |
| `CLEF_THREADS` | `8` | CPU threads llama.cpp uses. |
| `CLEF_CPUS` | same as `CLEF_THREADS` | Docker CPU cap. Never below `CLEF_THREADS`, or threads fight over cores and it gets slower. |
| `CLEF_QUESTIONS` | `full` | `slim` asks only the emergency question with a short list: far fewer tokens, so much faster on CPU. |
| `CLEF_PARALLEL` | `2` | Requests the server handles at once (one per simultaneous call). |
| `CLEF_BATCH` | `4096` | Batch size; must hold the longest request, since Clef scores it in one pass. |
| `FULL` | `0` | `1` runs every check even when the first timing probe is far over the pass line. |
| `CLEF_PORT` | `8090` | Host port, bound to 127.0.0.1 only. |
| `MAX_P95_MS` | `500` | Pass line for latency. |
| `MIN_EMERGENCY_RECALL` | `0.9` | Pass line for emergencies caught. |
| `MAX_FALSE_ALARM_RATE` | `0.1` | Pass line for false alarms. |
| `CONCURRENT_CALLS` | `3` | Simulated calls at once. |

On CPU, time grows with the request's token count: the full question list is most of the ~1,100 tokens, so `slim`
is the biggest lever. `Q4_0` is often faster than `Q4_K_M` on AVX2 CPUs (`CLEF_QUANT=Q4_0`, a 5.6 GB download).

A useful sweep: run `viability` with `CLEF_THREADS=CLEF_CPUS=8`, then 16, then 24 (`docker compose up -d clef` again after
each change), and compare the latency tables.

## Notes

- Labels in `cases.jsonl` are a first pass written for this test, not vet-reviewed.
- The request shape (`state` + typed `questions`) follows the model card and Cloudflare's docs. If the server rejects it,
  the error shows the server's reply; adjust `clef_questions()` / `post()` in `bench.py`.
- `bench.py` also runs each approach on its own (`python bench/clef/bench.py regex|clef|claude`); see its docstring.
