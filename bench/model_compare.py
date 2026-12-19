"""Side-by-side model test: Claude Sonnet 5.5 vs Haiku 5.5 for the receptionist and for staff-call summaries.

Bench tool only: it reuses the product code unchanged and writes reports under bench/out/.

  # Receptionist: replays config/scenarios.yaml through each model (mock PIMS, nothing sent to NectarVet)
  python bench/model_compare.py agent --runs 3

  # Summaries: the same past staff-call transcripts summarized by each model
  python bench/model_compare.py summaries --old-db /path/to/transcripts.db --calls 20

Models are given as model:effort, e.g. --models claude-sonnet-5-5:low,claude-haiku-5-5:low,claude-haiku-5-5:medium
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import random
import sqlite3
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import anthropic  # noqa: E402

from vetagent import consistency  # noqa: E402
from vetagent.calllog.summary import SummaryError, build_prompt, summarize  # noqa: E402
from vetagent.config import load_settings  # noqa: E402
from vetagent.script import load_script  # noqa: E402

# USD per million tokens: input, output, cache read, cache write (5-minute writes are 1.25x input).
PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}

OUT = ROOT / "bench" / "out"


def parse_models(text: str) -> list[tuple[str, str]]:
    out = []
    for item in text.split(","):
        model, _, effort = item.strip().partition(":")
        out.append((model, effort or "low"))
    return out


def cost(model: str, inp: int, outp: int, cread: int = 0, cwrite: int = 0) -> float:
    p = PRICES.get(model)
    if not p:
        return float("nan")
    return (inp * p[0] + outp * p[1] + cread * p[2] + cwrite * p[3]) / 1e6


def pct(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


# ---- receptionist -------------------------------------------------------------------------------

_timer: contextvars.ContextVar = contextvars.ContextVar("timer")
_latencies: list[float] = []  # seconds from caller line to the agent's first spoken words, all runs of one model


class _Timer:
    def __init__(self):
        self.t0: float | None = None


class TimedSTT(consistency._ScriptedSTT):
    def __init__(self):
        super().__init__()
        self._timer = _Timer()
        _timer.set(self._timer)
        self._handler = None

    @property
    def on_utterance(self):
        if self._handler is None:
            return None

        async def wrapped(text):
            self._timer.t0 = time.perf_counter()
            return await self._handler(text)

        return wrapped

    @on_utterance.setter
    def on_utterance(self, handler):
        self._handler = handler


class TimedTTS(consistency._TextTTS):
    def __init__(self):
        self._timer = _timer.get(None)

    async def synthesize(self, text: str):
        t = self._timer
        if t and t.t0 is not None:
            _latencies.append(time.perf_counter() - t.t0)
            t.t0 = None
        return
        yield b""


async def run_agent(args) -> None:
    settings = load_settings(args.settings)
    scenarios = consistency.load_scenarios(settings.resolve(args.scenarios))
    if args.only:
        scenarios = [s for s in scenarios if s.id in args.only]
    consistency._ScriptedSTT = TimedSTT
    consistency._TextTTS = TimedTTS
    client = anthropic.AsyncAnthropic()
    results = []
    for model, effort in parse_models(args.models):
        llm = settings.llm.model_copy(update={
            "model": model, "effort": effort,
            # Server-side refusal fallback exists for Sonnet 5.5, not Haiku 5.5.
            "server_side_fallback": settings.llm.server_side_fallback and "haiku" not in model,
        })
        s = settings.model_copy(update={"llm": llm})
        _latencies.clear()
        print(f"\n=== {model} (effort {effort}): {len(scenarios)} scenarios x {args.runs} runs", flush=True)
        started = time.perf_counter()
        summaries, raw = await consistency.check(scenarios, s, args.runs, llm_factory=lambda: client,
                                                 parallel=args.parallel)
        print(consistency.format_report(summaries))
        usage = consistency.usage_totals(raw)
        total_runs = len(scenarios) * args.runs
        usd = cost(model, usage.get("input", 0), usage.get("output", 0), usage.get("cache_read", 0),
                   usage.get("cache_write", 0))
        lat = list(_latencies)
        row = {
            "model": model, "effort": effort, "runs": total_runs,
            "as_expected": sum(1 for x in summaries if x["as_expected"]),
            "consistent": sum(1 for x in summaries if x["consistent"]),
            "scenarios": len(summaries),
            "errors": sum(len(x["errors"]) for x in summaries),
            "first_words_s": {"median": statistics.median(lat) if lat else None, "p90": pct(lat, 0.9),
                              "max": max(lat) if lat else None, "n": len(lat)},
            "usage": usage, "usd_total": usd, "usd_per_run": usd / total_runs if total_runs else None,
            "wall_s": time.perf_counter() - started,
            "summaries": summaries, "runs_detail": raw,
        }
        results.append(row)
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    path = OUT / f"agent-{stamp}.json"
    path.write_text(json.dumps(results, indent=2, default=str))
    print("\n=== comparison")
    print(f"{'model':<28}{'as expected':>12}{'consistent':>12}{'errors':>8}{'1st words med/p90 s':>22}{'$/run':>9}")
    for r in results:
        fw = r["first_words_s"]
        print(f"{r['model'] + ':' + r['effort']:<28}{r['as_expected']:>6}/{r['scenarios']:<5}{r['consistent']:>6}/"
              f"{r['scenarios']:<5}{r['errors']:>8}{fw['median'] or 0:>12.2f}/{fw['p90']:<8.2f}{r['usd_per_run']:>9.4f}")
    print(f"\nfull report with transcripts: {path}")


# ---- summaries ----------------------------------------------------------------------------------


def pick_calls(db: Path, n: int, seed: int, min_chars: int) -> list[dict]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT job_id, remote_number, call_direction, extension, call_started_at, transcript_text "
        "FROM transcripts_fts WHERE length(transcript_text) >= ?", (min_chars,)).fetchall()
    conn.close()
    rows = [dict(r) for r in rows]
    random.Random(seed).shuffle(rows)
    return rows[:n]


async def run_summaries(args) -> None:
    settings = load_settings(args.settings)
    script = load_script(settings.resolve(settings.script))
    tz = ZoneInfo(script.clinic.timezone)
    calls = pick_calls(Path(args.old_db), args.calls, args.seed, args.min_chars)
    print(f"{len(calls)} calls picked from {args.old_db}")
    models = parse_models(args.models)

    # Wrap the client so each request's usage and time are recorded without changing summarize().
    base = anthropic.AsyncAnthropic()
    last: dict = {}

    class Messages:
        async def create(self, **kw):
            t = time.perf_counter()
            r = await base.messages.create(**kw)
            last.update(seconds=time.perf_counter() - t, input=r.usage.input_tokens, output=r.usage.output_tokens)
            return r

    class Client:
        messages = Messages()

    items = []

    async def one(call, model, effort):
        if True:
            leg = {k: call[k] for k in ("remote_number", "call_direction", "extension", "call_started_at",
                                        "transcript_text")}
            try:
                data = await summarize(Client(), model, effort, script, [leg], tz)
                meta = dict(last)
                err = ""
            except SummaryError as exc:
                data, meta, err = None, dict(last), str(exc)
            return {"job_id": call["job_id"], "model": model, "effort": effort, "summary": data, "error": err,
                    "seconds": meta.get("seconds"), "input": meta.get("input", 0), "output": meta.get("output", 0)}

    # One request at a time, so `last` always belongs to the request that just finished.
    for call in calls:
        for model, effort in models:
            items.append(await one(call, model, effort))
        print(".", end="", flush=True)
    print()

    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    (OUT / f"summaries-{stamp}.json").write_text(json.dumps({"calls": calls, "results": items}, indent=2,
                                                            default=str))

    # Agreement against the first model, and a side-by-side markdown file for reading.
    ref_model = f"{models[0][0]}:{models[0][1]}"
    by_call: dict = {}
    for it in items:
        by_call.setdefault(it["job_id"], {})[f"{it['model']}:{it['effort']}"] = it
    lines = [f"# Summaries side by side ({stamp})", ""]
    stats = {f"{m}:{e}": {"seconds": [], "usd": 0.0, "errors": 0, "agree": {"outcome": 0, "urgency": 0,
                                                                             "follow_up_needed": 0}}
             for m, e in models}
    for call in calls:
        row = by_call.get(call["job_id"], {})
        _, user = build_prompt(script, [call], tz)
        lines += [f"## Call {call['job_id']} ({call['call_started_at']}, {call['call_direction']})", "",
                  "<details><summary>Transcript</summary>", "", "```", call["transcript_text"].strip(), "```",
                  "", "</details>", ""]
        ref = (row.get(ref_model) or {}).get("summary") or {}
        for key, it in row.items():
            st = stats[key]
            st["usd"] += cost(it["model"], it["input"], it["output"])
            if it["seconds"] is not None:
                st["seconds"].append(it["seconds"])
            if it["error"]:
                st["errors"] += 1
                lines += [f"**{key}**: error: {it['error']}", ""]
                continue
            s = it["summary"]
            for f in st["agree"]:
                if ref and s.get(f) == ref.get(f):
                    st["agree"][f] += 1
            lines += [f"**{key}** ({it['seconds']:.1f} s): {s['urgency']}, {s['outcome']}, follow-up "
                      f"{'yes' if s['follow_up_needed'] else 'no'}",
                      f"- Client: {s['client_name'] or '-'}; cats: {', '.join(s['pets']) or '-'}",
                      f"- Reason: {s['reason']}", f"- Done: {s['outcome_detail']}",
                      f"- Follow-up: {s['follow_up'] or '-'}", f"- Summary: {s['summary']}", ""]
    md = OUT / f"summaries-{stamp}.md"
    md.write_text("\n".join(lines))

    print(f"\n=== comparison (agreement is with {ref_model})")
    n = len(calls)
    for key, st in stats.items():
        secs = st["seconds"]
        a = st["agree"]
        print(f"{key:<28} errors {st['errors']}  median {statistics.median(secs) if secs else 0:.1f} s  "
              f"total ${st['usd']:.4f} (${st['usd'] / max(n, 1):.5f}/call)  agree: outcome {a['outcome']}/{n}, "
              f"urgency {a['urgency']}/{n}, follow-up {a['follow_up_needed']}/{n}")
    print(f"\nside by side: {md}")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--settings", default=str(ROOT / "config" / "settings.yaml"))
    p.add_argument("--models", default="claude-sonnet-5-5:low,claude-haiku-5-5:low,claude-haiku-5-5:medium")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("agent")
    a.add_argument("--scenarios", default="config/scenarios.yaml")
    a.add_argument("--runs", type=int, default=3)
    a.add_argument("--only", action="append", default=[])
    a.add_argument("--parallel", type=int, default=3)
    s = sub.add_parser("summaries")
    s.add_argument("--old-db", required=True, help="the old call-log transcripts.db (read only)")
    s.add_argument("--calls", type=int, default=20)
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--min-chars", type=int, default=400, help="skip near-empty calls")
    args = p.parse_args()
    asyncio.run(run_agent(args) if args.cmd == "agent" else run_summaries(args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
