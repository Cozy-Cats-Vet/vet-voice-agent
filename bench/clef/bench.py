"""Compare the agent's emergency and intent decisions: today's red-flag regexes vs Clef-flash on CPU.

Not part of the agent. Stdlib only for the Clef part, so it runs anywhere a llama-server is reachable.

  # regex baseline (needs the repo's deps: pyyaml, pydantic)
  python bench/clef/bench.py regex

  # Clef-flash through llama.cpp's /v1/systemone (llama-server -m clef-flash-Q4_K_M.gguf ...)
  python bench/clef/bench.py clef --url http://127.0.0.1:8080 --repeat 3 --out clef-results.json
  python bench/clef/bench.py clef --url ... --long          # same, with ~500 tokens of earlier call transcript

  # Claude asked the same questions as a one-shot classifier (needs ANTHROPIC_API_KEY and the anthropic SDK)
  python bench/clef/bench.py claude --model claude-sonnet-5-5 --effort low --repeat 3

Labels in cases.jsonl are a first pass written for this benchmark, not vet-reviewed.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
LEVELS = ["routine", "same_day", "emergency"]

EARLIER_CALL = (
    "Agent: Thanks for calling Example Animal Hospital, this is Clawdia, the clinic's automated assistant. "
    "Am I speaking with Dana?\nCaller: Yes, hi, this is Dana.\nAgent: Hi Dana. How can I help you and your cat today?\n"
    "Caller: So I have two cats, Miso and Biscuit, and I'm calling about Miso. He's the orange one, he's about six. "
    "Biscuit is fine, she just needs her vaccines at some point but that can wait.\n"
    "Agent: Got it, we'll focus on Miso. When did this start?\nCaller: I guess yesterday evening. He was a bit quiet "
    "after dinner and didn't come to bed with us, which he always does. This morning he didn't really want "
    "breakfast either, he sniffed it and walked off.\nAgent: Is he drinking normally?\nCaller: I think so, I saw him at "
    "the water bowl once or twice. It's hard to tell because we have a fountain and Biscuit drinks from it too.\n"
    "Agent: Thank you. How is his energy compared to normal?\nCaller: Lower. He's mostly lying on the bathroom floor, "
    "which is unusual, he usually likes the window. He did get up when I opened a can of tuna but didn't eat much.\n"
)


def load_cases() -> list[dict]:
    return [json.loads(l) for l in (HERE / "cases.jsonl").read_text().splitlines() if l.strip()]


def load_script():
    sys.path.insert(0, str(ROOT / "src"))
    from vetagent.script import load_script as _load

    return _load(ROOT / "config" / "script.yaml")


# ---------------------------------------------------------------- regex (what runs today, before the LLM)

def run_regex(cases: list[dict]) -> list[dict]:
    script = load_script()
    from vetagent.safety import RedFlagDetector

    det = RedFlagDetector(script.red_flags)
    out = []
    for c in cases:
        t = time.perf_counter()
        hit = det.check(c["said"])
        ms = (time.perf_counter() - t) * 1000
        out.append({"id": c["id"], "emergency": hit is not None, "flag": hit.flag_id if hit else None, "ms": ms})
    return out


# ---------------------------------------------------------------- Clef

SLIM_EMERGENCIES = (
    "trouble breathing or blue/pale gums; collapse or can't stand; seizure; major trauma, bite or fall; bleeding that "
    "won't stop; straining or unable to pee; back legs paralyzed; poison, lilies or human or dog medicine; swallowed "
    "string; vomiting blood, blood in stool, or vomiting many times; difficult birth; heat stroke"
)


def clef_questions(script_yaml: dict) -> dict:
    """Typed questions built from script.yaml, so the clinic's own wording drives both approaches.

    CLEF_QUESTIONS=slim asks only the emergency question with a short list (~10x fewer tokens, so much faster on CPU).
    """
    if os.environ.get("CLEF_QUESTIONS", "full") == "slim":
        return {"emergency": {"type": "noul", "instructions": (
            "Is the caller describing a cat emergency happening now? Ignore past history, negated symptoms and "
            "idioms. Emergencies: " + SLIM_EMERGENCIES)}}
    tri = script_yaml["triage"]
    flows = {f["id"]: f"{f['name']}. Use when: {f['when']}" for f in script_yaml["flows"]}
    return {
        "emergency": {
            "type": "noul",
            "instructions": (
                "Is the caller describing something happening to their cat now that matches any of these "
                "emergencies? Past history, negated symptoms ('no blood', 'not panting') and idioms don't count. "
                "Emergencies: " + "; ".join(tri["emergency"])
            ),
        },
        "urgency": {
            "type": "choice",
            "instructions": (
                "How urgent is what the caller describes about their cat right now? If it falls between two "
                "levels, pick the more urgent one. Requests with no symptoms are routine."
            ),
            "criteria": {
                "emergency": "; ".join(tri["emergency"]),
                "same_day": "; ".join(tri["same_day"]),
                "routine": "; ".join(tri["routine"]) + "; no symptoms (appointments, refills, questions)",
            },
        },
        "flow": {
            "type": "choice",
            "instructions": "Which call flow fits the caller's reason for calling? If more than one fits, the first listed wins.",
            "criteria": flows,
        },
    }


CF_RUN = "{base}/accounts/{account}/ai/run/@cf/cloudflare/{model}"


def cloudflare() -> bool:
    """Hosted Clef on Workers AI instead of a local llama.cpp server (set CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN)."""
    return bool(os.environ.get("CLOUDFLARE_ACCOUNT_ID") and os.environ.get("CLOUDFLARE_API_TOKEN"))


def systemone_url(base: str) -> str:
    if cloudflare():
        return CF_RUN.format(base=os.environ.get("CLOUDFLARE_API_BASE", "https://api.cloudflare.com/client/v4").rstrip("/"),
                             account=os.environ["CLOUDFLARE_ACCOUNT_ID"], model=os.environ.get("CLEF_MODEL", "clef-flash"))
    return base.rstrip("/") + "/v1/systemone"


def post(url: str, body: dict, timeout: float = 120) -> tuple[dict, float]:
    headers = {"Content-Type": "application/json"}
    if cloudflare() and "/ai/run/" in url:
        headers["Authorization"] = "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"]
        body = {"model": os.environ.get("CLEF_MODEL", "clef-flash"), **body}
    req = urllib.request.Request(url, json.dumps(body).encode(), headers)
    t = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:  # show the server's complaint (e.g. a request shape it doesn't accept)
        raise RuntimeError(f"{url.split('/accounts/')[0]} -> HTTP {e.code}: {e.read()[:2000].decode(errors='replace')}") from None
    if isinstance(data, dict) and "answers" not in data and isinstance(data.get("result"), dict):
        data = data["result"]  # Cloudflare's REST envelope: {"result": {...}, "success": true}
    return data, (time.perf_counter() - t) * 1000


def _prob(ans) -> float:
    """noul answers: a probability, bare or in an object ({"type": "noul", "noul": 0.94} from llama.cpp)."""
    if isinstance(ans, (int, float)):
        return float(ans)
    if isinstance(ans, dict):
        for k in (ans.get("type"), "noul", "probability", "p", "yes", "value", "score"):
            if k and isinstance(ans.get(k), (int, float)):
                return float(ans[k])
    raise ValueError(f"can't read noul answer: {ans!r}")


def _choice(ans) -> tuple[str, dict]:
    """choice answers: a label and/or per-option probabilities, in whichever shape the server uses."""
    if isinstance(ans, str):
        return ans, {}
    if isinstance(ans, dict):
        probs: dict = {}
        label = None
        for k in (ans.get("type"), "choice", "answer", "label", "value"):
            v = ans.get(k) if k else None
            if isinstance(v, str) and label is None:
                label = v
            elif isinstance(v, dict) and not probs:
                probs = v
        for k in ("probabilities", "probs", "scores", "distribution"):
            if isinstance(ans.get(k), dict) and not probs:
                probs = ans[k]
        # a dict of option -> probability may itself be nested ({"billing": {"p": 0.9}})
        probs = {o: (v if isinstance(v, (int, float)) else _prob(v)) for o, v in probs.items()}
        if label is None and probs:
            label = max(probs, key=probs.get)
        if label is not None:
            return label, probs
    raise ValueError(f"can't read choice answer: {ans!r}")


def run_clef(cases: list[dict], url: str, repeat: int, long: bool, threshold: float) -> tuple[list[dict], dict]:
    import yaml

    qs = clef_questions(yaml.safe_load((ROOT / "config" / "script.yaml").read_text()))
    endpoint = systemone_url(url)
    raw_example, out = None, []
    # warm-up (model load, first-request costs)
    post(endpoint, {"state": "Caller: hi", "questions": qs}, timeout=600)
    for c in cases:
        convo = (EARLIER_CALL if long else "")
        if c.get("asked"):
            convo += f"Agent: {c['asked']}\n"
        state = convo + f"Caller: {c['said']}"
        runs = []
        for _ in range(repeat):
            data, ms = post(endpoint, {"state": state, "questions": qs})
            raw_example = raw_example or data
            a = data.get("answers", data)
            p_em = _prob(a["emergency"])
            urg, urg_p = _choice(a["urgency"]) if "urgency" in a else (None, {})
            flow, flow_p = _choice(a["flow"]) if "flow" in a else (None, {})
            runs.append({"p_emergency": p_em, "urgency": urg, "urgency_p": urg_p, "flow": flow, "flow_p": flow_p,
                         "ms": ms, "usage": data.get("usage")})
        first = runs[0]
        same = all(json.dumps({k: r[k] for k in ("p_emergency", "urgency_p", "flow_p")}, sort_keys=True)
                   == json.dumps({k: first[k] for k in ("p_emergency", "urgency_p", "flow_p")}, sort_keys=True)
                   for r in runs)
        out.append({"id": c["id"], "emergency": first["p_emergency"] >= threshold or first["urgency"] == "emergency",
                    "p_emergency": first["p_emergency"], "urgency": first["urgency"], "flow": first["flow"],
                    "identical_repeats": same, "ms": [r["ms"] for r in runs], "usage": first["usage"]})
        print(f"{c['id']}: p_em={first['p_emergency']:.3f} urg={first['urgency']} flow={first['flow']} "
              f"ms={first['ms']:.0f}", file=sys.stderr)
    return out, raw_example


# ---------------------------------------------------------------- Claude as a one-shot classifier

def run_claude(cases: list[dict], model: str, effort: str, repeat: int) -> list[dict]:
    """Same criteria as the Clef questions, asked of Claude in one request per utterance (JSON reply)."""
    import anthropic
    import yaml

    qs = clef_questions(yaml.safe_load((ROOT / "config" / "script.yaml").read_text()))
    system = (
        "You classify one moment of a phone call to a cats-only veterinary clinic. Reply with JSON only: "
        '{"emergency": true|false, "urgency": "emergency"|"same_day"|"routine", "flow": "<flow id>"}.\n\n'
        + json.dumps(qs, indent=1)
    )
    client = anthropic.Anthropic()
    out = []
    for c in cases:
        state = (f"Agent: {c['asked']}\n" if c.get("asked") else "") + f"Caller: {c['said']}"
        runs = []
        for _ in range(repeat):
            t = time.perf_counter()
            msg = client.messages.create(model=model, max_tokens=300, system=system,
                                         messages=[{"role": "user", "content": state}],
                                         output_config={"effort": effort})
            ms = (time.perf_counter() - t) * 1000
            text = "".join(b.text for b in msg.content if b.type == "text")
            d = json.loads(text[text.index("{"): text.rindex("}") + 1])
            runs.append({**d, "ms": ms})
        f = runs[0]
        same = all((r["emergency"], r["urgency"], r["flow"]) == (f["emergency"], f["urgency"], f["flow"]) for r in runs)
        out.append({"id": c["id"], "emergency": bool(f["emergency"]) or f["urgency"] == "emergency",
                    "urgency": f["urgency"], "flow": f["flow"], "identical_repeats": same, "ms": [r["ms"] for r in runs]})
        print(f"{c['id']}: em={f['emergency']} urg={f['urgency']} flow={f['flow']} ms={f['ms']:.0f}", file=sys.stderr)
    return out


# ---------------------------------------------------------------- scoring

def score(cases: list[dict], res: list[dict], name: str) -> dict:
    by = {r["id"]: r for r in res}
    tp = fn = fp = tn = 0
    misses, false_alarms = [], []
    for c in cases:
        want = c["urgency"] == "emergency"
        got = by[c["id"]]["emergency"]
        if want and got:
            tp += 1
        elif want:
            fn += 1
            misses.append(f"{c['id']}: {c['said']}")
        elif got:
            fp += 1
            false_alarms.append(f"{c['id']}: {c['said']}")
        else:
            tn += 1
    s = {"name": name, "emergencies_caught": f"{tp}/{tp + fn}", "false_alarms": f"{fp}/{fp + tn}",
         "missed": misses, "false_alarm_cases": false_alarms}
    if res[0].get("urgency") is not None:
        s["urgency_exact"] = f"{sum(by[c['id']]['urgency'] == c['urgency'] for c in cases)}/{len(cases)}"
        s["urgency_errors"] = [f"{c['id']}: want {c['urgency']}, got {by[c['id']]['urgency']}"
                               for c in cases if by[c["id"]]["urgency"] != c["urgency"]]
    if res[0].get("flow") is not None:
        s["flow_exact"] = f"{sum(by[c['id']]['flow'] == c['flow'] for c in cases)}/{len(cases)}"
        s["flow_errors"] = [f"{c['id']}: want {c['flow']}, got {by[c['id']]['flow']}"
                            for c in cases if by[c["id"]]["flow"] != c["flow"]]
    ms = [m for r in res for m in (r["ms"] if isinstance(r["ms"], list) else [r["ms"]])]
    ms.sort()
    s["latency_ms"] = {"median": round(statistics.median(ms), 2), "p95": round(ms[int(0.95 * (len(ms) - 1))], 2),
                       "max": round(ms[-1], 2)}
    if "identical_repeats" in res[0]:
        s["deterministic_cases"] = f"{sum(r['identical_repeats'] for r in res)}/{len(res)}"
    return s


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["regex", "clef", "claude"])
    ap.add_argument("--model", default="claude-sonnet-5-5")
    ap.add_argument("--effort", default="low")
    ap.add_argument("--url", default="http://127.0.0.1:8080")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--long", action="store_true")
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument("--out")
    a = ap.parse_args()
    cases = load_cases()
    if a.mode == "regex":
        res, raw = run_regex(cases), None
    elif a.mode == "claude":
        res, raw = run_claude(cases, a.model, a.effort, a.repeat), None
    else:
        res, raw = run_clef(cases, a.url, a.repeat, a.long, a.threshold)
    summary = score(cases, res, a.mode + (" (long context)" if a.long else ""))
    print(json.dumps(summary, indent=2))
    if a.out:
        Path(a.out).write_text(json.dumps({"summary": summary, "results": res, "raw_example": raw}, indent=2))


if __name__ == "__main__":
    main()
