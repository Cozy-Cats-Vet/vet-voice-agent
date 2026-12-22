"""Command line: `python -m vetagent {run,simulate,prompt} --settings config/settings.yaml`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys

from .config import load_settings
from .script import load_script


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vetagent", description=__doc__)
    parser.add_argument("--settings", default="config/settings.yaml")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="register to the PBX and answer calls")
    sub.add_parser("sip-test", help="register and answer with a beep + echo, then transfer (no cloud services)")
    sim = sub.add_parser("simulate", help="type as the caller in this terminal")
    sim.add_argument("--caller", default="4105550142", help="caller ID to simulate ('' for unknown)")
    sim.add_argument("--transfer-fails", action="store_true", help="simulate nobody picking up a transfer")
    sub.add_parser("prompt", help="print the system prompt rendered from the script")
    sub.add_parser("check-script", help="check script.yaml for mistakes without starting anything")
    ms = sub.add_parser("merge-settings", help="add settings that are new in settings.example.yaml to settings.yaml")
    ms.add_argument("--example", default=None, help="default: settings.example.yaml next to settings.yaml")
    ms.add_argument("--check", action="store_true", help="only show what is missing (exit code 1 if anything is)")
    ms.add_argument("--yes", action="store_true", help="write without asking")
    con = sub.add_parser("consistency", help="replay scripted calls through Claude several times and compare decisions")
    con.add_argument("--scenarios", default="config/scenarios.yaml")
    con.add_argument("--runs", type=int, default=5, help="runs per scenario")
    con.add_argument("--only", action="append", default=[], help="scenario id to run (repeatable)")
    con.add_argument("--tag", action="append", default=[], help="run only scenarios with this tag (repeatable)")
    con.add_argument("--parallel", type=int, default=3, help="runs in flight at once")
    con.add_argument("--fail-on", choices=["any", "expected"], default="any",
                     help="exit non-zero when a scenario varies or misses expectations (any), or only when it "
                          "misses expectations (expected)")
    rv = sub.add_parser("review", help="review the agent's past calls: checks in code, plus Claude unless --no-claude")
    rv.add_argument("--days", type=float, default=7, help="records from the last this many days")
    rv.add_argument("--force", action="store_true", help="review again records that already have a review")
    rv.add_argument("--no-claude", action="store_true", help="only the free checks in code")
    dr = sub.add_parser("draft-scenarios", help="scenario drafts (personal details removed) from calls marked as wrong")
    dr.add_argument("--days", type=float, default=None, help="only calls marked in the last this many days")
    sub.add_parser("web", help="serve the call-records page (put it behind the reverse proxy)")
    sub.add_parser("nectarvet-note-types", help="list the clinic's NectarVet communication note types")
    sub.add_parser("nectarvet-appointment-types", help="list NectarVet appointment types (ids for booking.types)")
    sub.add_parser("nectarvet-mcp-login", help="sign in to NectarVet's MCP server with the agent's own account (once, in a browser)")
    mt = sub.add_parser("nectarvet-mcp-tools", help="list the tools NectarVet's MCP server offers (calls none of them)")
    mt.add_argument("--json", action="store_true", help="print the full definitions as JSON")
    ta = sub.add_parser("test-alert", help="post a test message to a Google Chat alert space")
    ta.add_argument("route", choices=["open_hours", "after_hours"])
    cl = sub.add_parser("calllog", help="staff calls: queue status, requeue, import the old call-log database")
    cl_sub = cl.add_subparsers(dest="calllog_cmd", required=True)
    cl_sub.add_parser("status", help="how many recordings are waiting, failed or done")
    rq = cl_sub.add_parser("requeue", help="try a failed recording again")
    rq.add_argument("job_id", type=int)
    imp = cl_sub.add_parser("import", help="copy finished transcripts from the old call-log database")
    imp.add_argument("old_db", help="the old transcripts.db")
    imp.add_argument("--old-transcripts", default="/data/transcripts", help="where the old container kept .txt files")
    imp.add_argument("--transcripts", default=None, help="where those .txt files are now (default: same path)")
    imp.add_argument("--old-recordings", default="/mnt/nas/recordings", help="the old container's NAS path")
    imp.add_argument("--summarize", action="store_true", help="also have Claude summarize every imported call")
    look = sub.add_parser("lookup", help="look up a caller in the configured PIMS")
    look.add_argument("phone")
    args = parser.parse_args(argv)
    os.umask(0o077)  # call records, recordings and the inbox database are readable by this user only

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.cmd == "simulate" and not args.verbose:
        logging.getLogger().setLevel(logging.WARNING)
    for noisy in ("httpx", "httpcore", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if args.cmd == "merge-settings":  # before loading: an out-of-date settings.yaml may not load
        from . import settings_merge

        return settings_merge.run(args.settings, args.example, check=args.check, yes=args.yes)

    settings = load_settings(args.settings)
    script_path = settings.resolve(settings.script)
    if args.cmd == "check-script":
        from . import script_edit

        result = script_edit.check(script_path.read_text())
        for e in result.errors:
            print(f"ERROR: {e}")
        for w in result.warnings:
            print(f"warning: {w}")
        print("OK" if result.ok else "The script has errors; the agent would refuse to start with it.")
        return 0 if result.ok else 1

    if args.cmd == "prompt":
        print(load_script(script_path).render_system_prompt())
        return 0

    if args.cmd in ("nectarvet-note-types", "nectarvet-appointment-types", "lookup"):
        return asyncio.run(_pims_command(settings, args))

    if args.cmd in ("nectarvet-mcp-login", "nectarvet-mcp-tools"):
        return _nectar_mcp_command(settings, args)

    if args.cmd == "consistency":
        return asyncio.run(_consistency_command(settings, args))
    if args.cmd == "review":
        return asyncio.run(_review_command(settings, args))
    if args.cmd == "draft-scenarios":
        from zoneinfo import ZoneInfo

        from .drafts import write_drafts

        tz = ZoneInfo(load_script(settings.resolve(settings.script)).clinic.timezone)
        log_dir = settings.resolve(settings.call_log_dir)
        path, n = write_drafts(log_dir, log_dir.parent / "scenario-drafts", tz, args.days)
        if not n:
            print("no calls are marked as handled wrong")
            return 0
        print(f"{n} scenario drafts written to {path}\nRead every line before copying one into config/scenarios.yaml: "
              "names and details the redaction can't recognise may remain.")
        return 0

    if args.cmd == "calllog":
        return _calllog_command(settings, args)

    if args.cmd == "test-alert":
        from .alerts import GoogleChatAlerts

        alerts = GoogleChatAlerts(settings.alerts, load_script(script_path), settings.web.public_url)
        route = getattr(settings.alerts, args.route)
        if not route.google_chat_webhook_url:
            print(f"No webhook set for {args.route} (see alerts in settings and .env).", file=sys.stderr)
            return 2
        label = "office hours" if args.route == "open_hours" else "after hours"
        sent, error = asyncio.run(alerts.send(route, f"\u2705 Test alert from the phone agent ({label} route)."))
        print("Sent." if sent else f"Not sent: {error}")
        return 0 if sent else 1

    if args.cmd == "web":
        from zoneinfo import ZoneInfo

        from .web.app import serve

        script = load_script(script_path)
        serve(settings, ZoneInfo(script.clinic.timezone), script.messages)
        return 0

    if args.cmd == "simulate":
        from .simulate import simulate

        asyncio.run(simulate(settings, args.caller, transfer_ok=not args.transfer_fails))
        return 0

    from .pims import create_pims
    from .sip.agent import SipAgent

    if args.cmd == "sip-test":
        agent = SipAgent(settings, pims=create_pims(settings), echo_test=True)
        signal.signal(signal.SIGINT, lambda *_: agent.stop())
        signal.signal(signal.SIGTERM, lambda *_: agent.stop())
        agent.run()
        return 0

    for warning in load_script(script_path).placeholder_warnings():  # also fails fast on a broken script
        logging.getLogger("vetagent").error("CHECK THE SCRIPT: %s", warning)
    # The script is re-read for every call, so edits apply without a restart.
    agent = SipAgent(settings, lambda: load_script(script_path), create_pims(settings))
    signal.signal(signal.SIGINT, lambda *_: agent.stop())
    signal.signal(signal.SIGTERM, lambda *_: agent.stop())
    agent.run()
    return 0


def _calllog_command(settings, args) -> int:
    from .calllog.importer import import_old
    from .calllog.store import CallLogStore

    store = CallLogStore(settings.resolve(settings.calllog.db))
    try:
        if args.calllog_cmd == "status":
            counts, jobs = store.pending(limit=20)
            print("waiting:", counts["counts"], f"- {counts['queued_seconds'] / 60:.0f} min of audio queued,",
                  counts["summaries"], "call(s) waiting for a summary")
            for j in jobs:
                print(f"  {j['id']:>6} {j['state']:<12} {j['source_filename']}  {j['last_error'] or ''}")
        elif args.calllog_cmd == "requeue":
            ok = store.requeue(args.job_id)
            print("Queued again." if ok else "Not requeued (no such recording, or it isn't failed or stuck).")
            return 0 if ok else 1
        else:
            counts = import_old(store, args.old_db, old_recordings=args.old_recordings,
                                recordings=settings.calllog.recordings_dir, old_transcripts=args.old_transcripts,
                                transcripts=args.transcripts, summarize=args.summarize)
            print(counts)
    finally:
        store.close()
    return 0


async def _pims_command(settings, args) -> int:
    from .pims import create_pims
    from .tools import describe_clients

    pims = create_pims(settings)
    if args.cmd == "lookup":
        print(describe_clients(await pims.find_clients_by_phone(args.phone)))
    elif not hasattr(pims, "communication_note_types"):
        print("pims.provider is not nectarvet")
        return 1
    elif args.cmd == "nectarvet-appointment-types":
        for t in await pims.appointment_types():
            flags = [f for f, on in (("online", t.get("directOnlineEnabled")), ("DEPOSIT", t.get("depositRequired"))) if on]
            print(f"{t['id']:<26} {t['name']:<32} {t.get('defaultMinutes') or '?':>4} min  {t.get('category') or ''} {' '.join(flags)}")
    else:
        for t in await pims.communication_note_types():
            print(f"{t['key']:<24} {t['name']:<30} client={t['isClientCommunication']} enabled={t['enabled']}")
    if hasattr(pims, "aclose"):
        await pims.aclose()
    return 0


def _nectar_mcp_command(settings, args) -> int:
    import json

    import httpx

    from .pims.nectar_mcp import McpError, NectarMcpAuth, NectarMcpClient, describe_tools

    async def list_tools(auth) -> list[dict]:
        client = NectarMcpClient(auth)
        try:
            await client.connect()
            return await client.list_tools()
        finally:
            await client.aclose()

    cfg = settings.pims.nectarvet_mcp
    auth = None
    try:
        auth = NectarMcpAuth(cfg.url, cfg.client_id, cfg.redirect_uri, settings.resolve(cfg.token_file))
        if args.cmd == "nectarvet-mcp-tools":
            tools = asyncio.run(list_tools(auth))
            print(json.dumps(tools, indent=2) if args.json else describe_tools(tools))
            return 0
        pending = auth.start()
        print("1. Open this address in a private browser window and sign in with the AGENT's NectarVet account, not your own:\n\n"
              f"{pending.authorize_url}\n\n"
              f"2. The browser then fails to load a page at {cfg.redirect_uri}. That is expected.\n"
              "3. Copy the whole address from the address bar and paste it here (don't share it with anyone):\n")
        saved = auth.finish(pending, input("> "))
        print(f"\nSigned in as {saved['account'] or '(NectarVet did not say who)'}. Saved to {auth.tokens.path}")
        if not saved["refresh_token"]:
            print("WARNING: NectarVet sent no refresh token, so this sign-in can't renew itself and will stop working "
                  "when it expires. Ask NectarVet to allow refresh tokens (offline_access) for this client.")
        return 0
    except (McpError, httpx.HTTPError, EOFError) as exc:
        print(f"Failed: {exc or type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if auth:
            auth.close()


async def _consistency_command(settings, args) -> int:
    import json
    from datetime import datetime

    from .consistency import check, format_report, load_scenarios, usage_totals

    scenarios = load_scenarios(settings.resolve(args.scenarios))
    if args.only:
        scenarios = [s for s in scenarios if s.id in args.only]
    if args.tag:
        scenarios = [s for s in scenarios if set(s.tags) & set(args.tag)]
    if not scenarios:
        print("no scenarios to run")
        return 2
    if settings.pims.provider != "mock":
        print("note: the consistency check always uses the mock PIMS; nothing is written to NectarVet")
    print(f"running {len(scenarios)} scenarios x {args.runs} runs against {settings.llm.model} "
          f"(effort {settings.llm.effort}); each run is billed like a short call")
    summaries, raw = await check(scenarios, settings, args.runs, parallel=args.parallel)
    print(format_report(summaries))
    usage = usage_totals(raw)
    print(f"tokens: {usage}")
    out_dir = settings.resolve(settings.call_log_dir).parent / "consistency"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{datetime.now().strftime('%Y%m%dT%H%M%S')}.json"
    out.write_text(json.dumps({"model": settings.llm.model, "effort": settings.llm.effort, "runs": args.runs,
                               "summaries": summaries, "runs_detail": raw, "usage": usage}, indent=2, default=str))
    print(f"full report with transcripts: {out}")
    if args.fail_on == "expected":
        return 0 if all(s["as_expected"] for s in summaries) else 1
    return 0 if all(s["consistent"] and s["as_expected"] for s in summaries) else 1


async def _review_command(settings, args) -> int:
    from .review import pending, review_record
    from .script import load_script

    script = load_script(settings.resolve(settings.script))
    client = None
    if not args.no_claude:
        import anthropic

        client = anthropic.AsyncAnthropic(max_retries=2, timeout=120)
    paths = pending(settings.resolve(settings.call_log_dir), min_age_s=60, days=args.days, force=args.force)
    print(f"reviewing {len(paths)} call records" + ("" if client else " (checks in code only)"))
    flagged = 0
    for p in paths:
        r = await review_record(p, script, client, settings.review.model, settings.review.effort)
        if r["needs_review"]:
            flagged += 1
            print(f"\n{p.stem}: NEEDS REVIEW")
            for f in r["findings"]:
                print(f"  [{f['severity']}] {f['rule']}: {f['explanation']}")
    print(f"\n{flagged} of {len(paths)} calls need a look; details are on each call's page in the portal.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
