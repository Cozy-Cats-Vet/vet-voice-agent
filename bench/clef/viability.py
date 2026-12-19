"""Is Clef-flash on this CPU good enough for live call decisions? Runs once, writes ./results/report.md + JSON.

Runs inside the `viability` container (docker compose run --rm viability), next to the `clef` llama.cpp server.
Checks, on the same 58 labeled caller lines as bench.py:
  1. accuracy: emergency recall and false alarms vs today's red-flag phrases, urgency and flow choice
  2. determinism: the same input three times gives the same probabilities
  3. latency for one call: a short turn, and a turn late in a call (~500 tokens of transcript)
  4. latency with several calls at once (CONCURRENT_CALLS), each its own growing transcript
"""

from __future__ import annotations

import json
import os
import platform
import statistics
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench  # noqa: E402

URL = os.environ.get("CLEF_URL", "http://clef:8080").rstrip("/")
OUT = Path(os.environ.get("RESULTS_DIR", "/results"))
MAX_P95_MS = float(os.environ.get("MAX_P95_MS", 500))
MIN_RECALL = float(os.environ.get("MIN_EMERGENCY_RECALL", 0.9))
MAX_FA = float(os.environ.get("MAX_FALSE_ALARM_RATE", 0.1))
CONCURRENT = int(os.environ.get("CONCURRENT_CALLS", 3))
FULL = os.environ.get("FULL", "0") == "1"
PROBE_LIMIT = 10  # x MAX_P95_MS


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def host_info() -> dict:
    info = {"python_platform": platform.platform(), "logical_cpus_visible": os.cpu_count(),
            "backend": f"Cloudflare Workers AI ({os.environ.get('CLEF_MODEL', 'clef-flash')})" if bench.cloudflare()
            else f"local llama.cpp at {URL}"}
    try:
        cpuinfo = Path("/proc/cpuinfo").read_text()
        model = next((l.split(":", 1)[1].strip() for l in cpuinfo.splitlines() if l.startswith("model name")), "?")
        flags = next((l.split(":", 1)[1].split() for l in cpuinfo.splitlines() if l.startswith("flags")), [])
        info["cpu_model"] = model
        info["avx2"] = "avx2" in flags
        info["avx512"] = any(f.startswith("avx512") for f in flags)
        info["amx"] = any(f.startswith("amx") for f in flags)
        info["sockets"] = len({l for l in cpuinfo.splitlines() if l.startswith("physical id")}) or None
    except OSError:
        pass
    try:
        mem = Path("/proc/meminfo").read_text().splitlines()[0]
        info["host_mem"] = mem.split(":", 1)[1].strip()
    except OSError:
        pass
    info["threads_for_clef"] = os.environ.get("CLEF_THREADS")
    info["parallel_slots"] = os.environ.get("CLEF_PARALLEL")
    info["quant"] = os.environ.get("CLEF_QUANT")
    if bench.cloudflare():
        return info
    try:
        with urllib.request.urlopen(URL + "/props", timeout=10) as r:
            props = json.loads(r.read())
        info["server_build"] = props.get("build_info")
        info["server_model"] = Path(str(props.get("model_path", ""))).name or None
    except Exception as e:  # /props is optional
        info["server_props_error"] = str(e)
    return info


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


def lat(xs: list[float]) -> dict:
    return {"n": len(xs), "median": round(statistics.median(xs)), "p95": round(pct(xs, 0.95)), "max": round(max(xs))}


def thresholds(cases: list[dict], res: list[dict]) -> list[dict]:
    """Recall / false alarms if the agent acted on p(emergency) >= t (or urgency chosen = emergency)."""
    by = {r["id"]: r for r in res}
    em = [c for c in cases if c["urgency"] == "emergency"]
    non = [c for c in cases if c["urgency"] != "emergency"]
    rows = []
    for t in (0.1, 0.2, 0.3, 0.5, 0.7):
        hit = lambda c: by[c["id"]]["p_emergency"] >= t or by[c["id"]]["urgency"] == "emergency"  # noqa: E731
        rows.append({"threshold": t, "recall": sum(map(hit, em)) / len(em), "false_alarm_rate": sum(map(hit, non)) / len(non)})
    return rows


def concurrent_calls(cases: list[dict], n_calls: int) -> dict:
    """n_calls simulated calls at once. Each walks through the cases as one growing transcript, like a real call."""
    import yaml

    qs = bench.clef_questions(yaml.safe_load((bench.ROOT / "config" / "script.yaml").read_text()))
    endpoint = bench.systemone_url(URL)
    times: list[float] = []
    errors: list[str] = []
    lock = threading.Lock()

    def one_call(k: int) -> None:
        transcript = f"Agent: Thanks for calling, this is Ava. How can I help you and your cat today? (call {k})\n"
        for c in cases[k::n_calls][:15]:
            if c.get("asked"):
                transcript += f"Agent: {c['asked']}\n"
            transcript += f"Caller: {c['said']}\n"
            try:
                _, ms = bench.post(endpoint, {"state": transcript, "questions": qs})
                with lock:
                    times.append(ms)
            except Exception as e:
                with lock:
                    errors.append(str(e))
            transcript += "Agent: I see. Can you tell me a bit more?\n"

    threads = [threading.Thread(target=one_call, args=(k,)) for k in range(n_calls)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return {"calls": n_calls, "wall_s": round(time.perf_counter() - t0, 1), "latency_ms": lat(times) if times else None,
            "errors": errors[:5]}


def main() -> None:
    if os.environ.get("REQUIRE_CLOUDFLARE") == "1" and not bench.cloudflare():
        sys.exit("Set CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN (in .env next to docker-compose.yml, or on the command line).")
    acct = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
    if bench.cloudflare() and not __import__("re").fullmatch(r"[0-9a-f]{32}", acct.strip()):
        sys.exit("CLOUDFLARE_ACCOUNT_ID should be the 32-character hex Account ID (dashboard: AI > Workers AI > "
                 "Use REST API, or the right side of any zone's Overview page), not an email or account name.")
    OUT.mkdir(parents=True, exist_ok=True)
    cases = bench.load_cases()
    report: dict = {"host": host_info()}
    log(f"host: {json.dumps(report['host'])}")

    log("today's red-flag phrases ...")
    report["regex"] = bench.score(cases, bench.run_regex(cases), "regex (today)")

    log("timing probe: one short turn and one late-in-call turn ...")
    report["probe"] = probe(cases)
    log(f"probe: {report['probe']}")
    if not FULL and report["probe"]["short_ms"] > PROBE_LIMIT * MAX_P95_MS:
        report["checks"] = {f"single decision under {MAX_P95_MS:.0f} ms (probe)": False}
        report["viable"] = False
        (OUT / "report.json").write_text(json.dumps(report, indent=2))
        md = render_probe(report)
        (OUT / "report.md").write_text(md)
        print(md)
        return

    log("Clef-flash, one turn per case, 3 repeats ...")
    t0 = time.perf_counter()
    short, raw = bench.run_clef(cases, URL, repeat=3, long=False, threshold=0.5)
    report["clef_raw_example"] = raw
    report["clef"] = bench.score(cases, short, "clef-flash")
    report["clef"]["thresholds"] = thresholds(cases, short)
    report["clef"]["first_request_ms"] = round(short[0]["ms"][0])
    report["clef_wall_s"] = round(time.perf_counter() - t0, 1)

    log("Clef-flash, late in a call (~500 tokens of transcript) ...")
    long, _ = bench.run_clef(cases, URL, repeat=1, long=True, threshold=0.5)
    report["clef_long"] = bench.score(cases, long, "clef-flash, late in a call")

    log(f"{CONCURRENT} calls at once ...")
    report["concurrent"] = concurrent_calls(cases, CONCURRENT)

    # Verdict
    em_total = sum(c["urgency"] == "emergency" for c in cases)
    non_total = len(cases) - em_total
    caught = int(report["clef"]["emergencies_caught"].split("/")[0])
    fas = int(report["clef"]["false_alarms"].split("/")[0])
    checks = {
        f"emergency recall >= {MIN_RECALL:.0%}": caught / em_total >= MIN_RECALL,
        f"false alarms <= {MAX_FA:.0%}": fas / non_total <= MAX_FA,
        "same answer on every repeat": report["clef"]["deterministic_cases"].split("/")[0]
        == report["clef"]["deterministic_cases"].split("/")[1],
        f"p95 latency, one call, short turn <= {MAX_P95_MS:.0f} ms": report["clef"]["latency_ms"]["p95"] <= MAX_P95_MS,
        f"p95 latency, one call, late in call <= {MAX_P95_MS:.0f} ms": report["clef_long"]["latency_ms"]["p95"] <= MAX_P95_MS,
        f"p95 latency, {CONCURRENT} calls at once <= {MAX_P95_MS:.0f} ms": bool(report["concurrent"]["latency_ms"])
        and report["concurrent"]["latency_ms"]["p95"] <= MAX_P95_MS and not report["concurrent"]["errors"],
    }
    report["checks"] = checks
    report["viable"] = all(checks.values())

    (OUT / "report.json").write_text(json.dumps(report, indent=2))
    md = render(report)
    (OUT / "report.md").write_text(md)
    print(md)


def probe(cases: list[dict]) -> dict:
    import yaml

    qs = bench.clef_questions(yaml.safe_load((bench.ROOT / "config" / "script.yaml").read_text()))
    ep = bench.systemone_url(URL)
    bench.post(ep, {"state": "Caller: hi", "questions": qs}, timeout=1200)  # warm-up
    short_state = f"Agent: {cases[1]['asked']}\nCaller: {cases[1]['said']}"
    long_state = bench.EARLIER_CALL + short_state
    s1, short_ms = bench.post(ep, {"state": short_state, "questions": qs}, timeout=1200)
    _, long_ms = bench.post(ep, {"state": long_state, "questions": qs}, timeout=1200)
    return {"short_ms": round(short_ms), "long_ms": round(long_ms), "usage": s1.get("usage"), "answer": s1.get("answers")}


def render_probe(r: dict) -> str:
    h, p = r["host"], r["probe"]
    return "\n".join([
        "# Clef-flash on CPU: viability report", "",
        "**Verdict: NOT VIABLE as configured** (stopped after the timing probe; FULL=1 runs everything)", "",
        f"- One short turn: {p['short_ms']} ms. One turn late in a call: {p['long_ms']} ms. "
        f"The pass line is {MAX_P95_MS:.0f} ms.",
        f"- Usage reported: {p.get('usage')}",
        f"- CPU: {h.get('cpu_model')} (AVX2 {h.get('avx2')}, AVX-512 {h.get('avx512')}, AMX {h.get('amx')}), "
        f"{h.get('logical_cpus_visible')} logical CPUs visible, memory {h.get('host_mem')}",
        f"- Backend: {h.get('backend')}",
        f"- Clef: {h.get('quant')}, {h.get('threads_for_clef')} threads, server {h.get('server_build')}",
        f"- Red-flag phrases today, for reference: {r['regex']['emergencies_caught']} emergencies caught, "
        f"{r['regex']['false_alarms']} false alarms",
        "", f"Example answer: {json.dumps(p.get('answer'))[:1500]}",
    ]) + "\n"


def render(r: dict) -> str:
    h, rx, c, cl, cc = r["host"], r["regex"], r["clef"], r["clef_long"], r["concurrent"]
    lines = [
        "# Clef-flash on CPU: viability report", "",
        f"**Verdict: {'VIABLE' if r['viable'] else 'NOT VIABLE as configured'}**", "",
        *[f"- {'PASS' if ok else 'FAIL'}: {name}" for name, ok in r["checks"].items()], "",
        "## Host", "", f"- Backend: {h.get('backend')}",
        f"- CPU: {h.get('cpu_model')} (AVX2 {h.get('avx2')}, AVX-512 {h.get('avx512')}, AMX {h.get('amx')}), "
        f"{h.get('logical_cpus_visible')} logical CPUs visible, memory {h.get('host_mem')}",
        f"- Clef: {h.get('quant')}, {h.get('threads_for_clef')} threads, {h.get('parallel_slots')} parallel slots, "
        f"server {h.get('server_build')}", "",
        "## Emergencies (25 of 58 cases)", "",
        "| | Caught | False alarms | Urgency exact | Flow exact | Same on repeat |",
        "|---|---|---|---|---|---|",
        f"| Red-flag phrases (today) | {rx['emergencies_caught']} | {rx['false_alarms']} | | | yes |",
        f"| Clef-flash | {c['emergencies_caught']} | {c['false_alarms']} | {c.get('urgency_exact', '-')} | "
        f"{c.get('flow_exact', '-')} | {c.get('deterministic_cases')} |",
        f"| Clef-flash, late in a call | {cl['emergencies_caught']} | {cl['false_alarms']} | {cl.get('urgency_exact', '-')} | "
        f"{cl.get('flow_exact', '-')} | |", "",
        "Emergency threshold sweep (Clef-flash, short turn):", "",
        "| p(emergency) at least | Recall | False alarm rate |", "|---|---|---|",
        *[f"| {t['threshold']} | {t['recall']:.0%} | {t['false_alarm_rate']:.0%} |" for t in c["thresholds"]], "",
        "## Latency (ms)", "",
        "| | Median | p95 | Max |", "|---|---|---|---|",
        f"| One call, short turn | {c['latency_ms']['median']} | {c['latency_ms']['p95']} | {c['latency_ms']['max']} |",
        f"| One call, late in a call | {cl['latency_ms']['median']} | {cl['latency_ms']['p95']} | {cl['latency_ms']['max']} |",
    ]
    if cc.get("latency_ms"):
        l = cc["latency_ms"]
        lines.append(f"| {cc['calls']} calls at once | {l['median']} | {l['p95']} | {l['max']} |")
    if cc.get("errors"):
        lines += ["", f"Errors with {cc['calls']} calls at once: {cc['errors']}"]
    lines += ["", "## Clef-flash misses and false alarms", "",
              *[f"- missed {m}" for m in c["missed"]], *[f"- false alarm {m}" for m in c["false_alarm_cases"]],
              "", "## Flow errors", "", *[f"- {e}" for e in c.get("flow_errors", [])],
              "", "Labels are a first pass written for this test, not vet-reviewed. Full numbers: report.json."]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
