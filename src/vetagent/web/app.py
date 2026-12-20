"""Call-records web page: a list of calls with summaries and actions, and a page per call.

Read-only, with no sign-in of its own: it is meant to sit behind the clinic's reverse proxy, which does TLS
and allows clinic IP addresses only. Don't expose its port any other way.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import script_edit
from ..config import Settings
from ..script import Messages
from .store import AUDIO_TYPES, ITEM_RE, KIND_LABELS, CallStore, ReadState

HERE = Path(__file__).parent
_CSP = ("default-src 'self'; media-src 'self'; img-src 'self' data:; style-src 'self'; script-src {scripts}; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
SECURITY_HEADERS = [
    (b"cache-control", b"no-store"),  # client and pet details: don't keep copies in browser caches
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
]
CSP_NO_SCRIPTS = (b"content-security-policy", _CSP.format(scripts="'none'").encode())
# Only the call-pop page runs script (its own file, for the live feed and notifications).
CSP_OWN_SCRIPTS = (b"content-security-policy", _CSP.format(scripts="'self'").encode())
SCRIPT_PAGES = {"/callpop", "/live"}


class SecurityHeadersMiddleware:
    """Adds no-store, no-framing and a strict content policy to every response."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        csp = CSP_OWN_SCRIPTS if scope.get("path") in SCRIPT_PAGES else CSP_NO_SCRIPTS

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = list(message.get("headers", [])) + SECURITY_HEADERS + [csp]
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _parse_day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _same_origin(request: Request) -> bool:
    """Refuse state changes started by another website (the page has no sign-in to stop them)."""
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        return False
    origin = request.headers.get("origin")
    if origin and origin != "null":
        hosts = {request.headers.get("host"), request.headers.get("x-forwarded-host")}
        return urlsplit(origin).netloc in hosts
    return True


def _safe_next(value: str, default: str) -> str:
    return value if value.startswith("/") and not value.startswith("//") and "\\" not in value else default


def create_app(settings: Settings, tz: ZoneInfo, messages: Messages | None = None, pims=None,
               calllog=None) -> Starlette:
    """`calllog`: a CallLogService to use instead of the one settings.calllog would create (tests)."""
    web = settings.web
    messages = messages or Messages()
    store = CallStore(settings.resolve(settings.call_log_dir), tz, messages.default_id())
    read_state = ReadState(settings.resolve(web.inbox_db))
    mailbox_names = {m.id: m.name for m in messages.mailboxes}
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["phone"] = _phone_filter
    templates.env.filters["mailbox"] = lambda i: mailbox_names.get(i, (i or "").replace("_", " ").capitalize())

    def render(request: Request, name: str, read: dict, status_code: int = 200, **context) -> Response:
        unread, urgent = store.unread_counts(read)
        return templates.TemplateResponse(request, name, {"unread": unread, "urgent_unread": urgent, "read": read,
                                                          "script_editor": web.script_editor,
                                                          "callpop": settings.callpop.enabled,
                                                          "staff_calls": calllog is not None, **context},
                                          status_code=status_code)

    report_script = settings.resolve(settings.script)

    async def reports_page(request: Request) -> Response:
        from . import reports

        p = request.query_params
        today = datetime.now(tz).date()
        day_to = _parse_day(p.get("to")) or today
        day_from = _parse_day(p.get("from")) or day_to - timedelta(days=settings.reports.default_days - 1)
        if day_from > day_to:
            day_from, day_to = day_to, day_from
        day_from = max(day_from, day_to - timedelta(days=366))  # keep the page a sensible size

        def clinic_state_fn():
            try:
                from ..script import load_script

                sc = load_script(report_script)
            except Exception:
                return None
            return lambda at: "lunch" if sc.at_lunch(at) else ("open" if sc.is_open(at) else "closed")

        def compute():
            records = store.all()
            rep_ = reports.build(records, day_from, day_to, settings.reports, clinic_state_fn())
            if calllog is not None:
                from .staffcalls import staff_calls

                reports.add_staff(rep_, staff_calls(calllog, tz, records, day_from=day_from, day_to=day_to))
            return rep_

        rep_ = await asyncio.to_thread(compute)
        return render(request, "reports.html", read_state.all(), rep=rep_, r=reports,
                      day_from=day_from.isoformat(), day_to=day_to.isoformat(),
                      per_day_svg=reports.calls_per_day_svg(rep_), per_hour_svg=reports.calls_by_hour_svg(rep_),
                      all_days_svg=reports.all_calls_per_day_svg(rep_) if rep_.staff else "")
    live_file = settings.resolve(settings.live_status_file)

    async def live_page(request: Request) -> Response:
        return render(request, "live.html", read_state.all())

    async def live_json(request: Request) -> Response:
        from ..live import read_status

        return JSONResponse(await asyncio.to_thread(read_status, live_file))

    async def index(request: Request) -> Response:
        p = request.query_params
        filters = {
            "q": p.get("q", "").strip()[:100],
            "urgency": p.get("urgency", "") if p.get("urgency") in ("emergency", "same_day", "routine") else "",
            "outcome": p.get("outcome", "") if p.get("outcome") in ("transferred", "completed", "hung up", "staff",
                                                                    "agent", "review") else "",
            "from": p.get("from", ""),
            "to": p.get("to", ""),
        }
        day_from, day_to = _parse_day(filters["from"]), _parse_day(filters["to"])
        agent_outcome = "" if filters["outcome"] == "agent" else filters["outcome"]
        calls = [] if filters["outcome"] == "staff" else store.search(filters["q"], filters["urgency"], agent_outcome,
                                                                      day_from, day_to)
        if calllog is not None and filters["outcome"] in ("", "staff"):
            from .staffcalls import staff_calls

            # In a thread: a long history takes a moment to read, and call pop and the AMI share this event loop.
            staff = await asyncio.to_thread(staff_calls, calllog, tz, store.all(), q=filters["q"],
                                            urgency=filters["urgency"], day_from=day_from, day_to=day_to)
            calls = sorted(calls + staff, key=lambda c: c.started, reverse=True)
        pages = max(1, math.ceil(len(calls) / web.page_size))
        try:
            page = min(max(1, int(p.get("page", "1"))), pages)
        except ValueError:
            page = 1
        shown = calls[(page - 1) * web.page_size: page * web.page_size]
        base_query = {k: v for k, v in filters.items() if v}
        return render(request, "index.html", read_state.all(), **{
            "calls": shown, "total": len(calls), "page": page, "pages": pages, "filters": filters,
            "prev_url": "?" + urlencode({**base_query, "page": page - 1}) if page > 1 else "",
            "next_url": "?" + urlencode({**base_query, "page": page + 1}) if page < pages else "",
        })

    async def detail(request: Request) -> Response:
        rec = store.get(request.path_params["name"])
        if rec is None:
            return PlainTextResponse("Call not found", status_code=404)
        read = read_state.all()
        items = rec.inbox_items(store.default_mailbox)
        for item in items:
            item.read_at = read.get(item.id)
        return render(request, "detail.html", read, **{
            "call": rec, "items": items, "actions": rec.actions(), "transcript": rec.transcript(), "caller_ids": rec.caller_id(),
            "audio": rec.audio_file() is not None, "recording_link": rec.recording_link(web.recording_link),
        })

    async def inbox(request: Request) -> Response:
        p = request.query_params
        view = "all" if p.get("view") == "all" else "unread"
        filters = {
            "view": view,
            "mailbox": p.get("mailbox", "") if p.get("mailbox") in mailbox_names else "",
            "urgency": p.get("urgency", "") if p.get("urgency") in ("emergency", "same_day", "routine") else "",
            "kind": p.get("kind", "") if p.get("kind") in KIND_LABELS else "",
            "q": p.get("q", "").strip()[:100],
        }
        read = read_state.all()
        items = store.inbox(read, **filters)
        pages = max(1, math.ceil(len(items) / web.page_size))
        try:
            page_no = min(max(1, int(p.get("page", "1"))), pages)
        except ValueError:
            page_no = 1
        shown = items[(page_no - 1) * web.page_size: page_no * web.page_size]
        base_query = {k: v for k, v in filters.items() if v and not (k == "view" and v == "unread")}
        here = "/messages" + ("?" + urlencode({**base_query, "page": page_no}) if base_query or page_no > 1 else "")
        return render(request, "messages.html", read, **{
            "items": shown, "total": len(items), "page": page_no, "pages": pages, "filters": filters,
            "mailboxes": messages.mailboxes, "kinds": KIND_LABELS, "here": here,
            "prev_url": "?" + urlencode({**base_query, "page": page_no - 1}) if page_no > 1 else "",
            "next_url": "?" + urlencode({**base_query, "page": page_no + 1}) if page_no < pages else "",
        })

    async def mark(request: Request) -> Response:
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused", status_code=403)
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > 64_000:
            return PlainTextResponse("Too many items", status_code=413)
        body = await request.body()
        if len(body) > 64_000:
            return PlainTextResponse("Too many items", status_code=413)
        form = parse_qs(body.decode("utf-8", "replace"))
        ids = [i for i in form.get("id", []) if ITEM_RE.match(i)]
        state = (form.get("state") or [""])[0]
        if not ids or state not in ("read", "unread"):
            return PlainTextResponse("Nothing to mark", status_code=400)
        read_state.mark(ids, state == "read")
        return RedirectResponse(_safe_next((form.get("next") or [""])[0], "/messages"), status_code=303)

    async def correct(request: Request) -> Response:
        """Staff mark a call as handled wrong: the urgency it should have had and a note. Saved in the call record;
        `python -m vetagent draft-scenarios` turns marked calls into test scenarios with personal details removed."""
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused", status_code=403)
        rec = store.get(request.path_params["name"])
        if rec is None:
            return PlainTextResponse("Call not found", status_code=404)
        body = await request.body()
        if len(body) > 8_000:
            return PlainTextResponse("Note too long", status_code=413)
        form = parse_qs(body.decode("utf-8", "replace"))
        urgency = (form.get("urgency") or [""])[0]
        note = (form.get("note") or [""])[0].strip()[:1000]
        clear = (form.get("clear") or [""])[0] == "1"
        if not clear and urgency not in ("", "emergency", "same_day", "routine"):
            return PlainTextResponse("Unknown urgency", status_code=400)
        if not clear and not (urgency or note):
            return PlainTextResponse("Say what should have happened", status_code=400)
        data = json.loads(rec.path.read_text())
        if clear:
            data.pop("correction", None)
        else:
            data["correction"] = {"urgency": urgency, "note": note,
                                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        tmp = rec.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(rec.path)
        return RedirectResponse(f"/calls/{rec.name}", status_code=303)

    async def message_audio(request: Request) -> Response:
        rec = store.get(request.path_params["name"])
        f = rec.message_audio(request.path_params["index"]) if rec else None
        if f is None:
            return PlainTextResponse("No recording", status_code=404)
        return FileResponse(f, media_type="audio/wav")

    async def audio(request: Request) -> Response:
        rec = store.get(request.path_params["name"])
        f = rec.audio_file() if rec else None
        if f is None:
            return PlainTextResponse("No recording", status_code=404)
        return FileResponse(f, media_type=AUDIO_TYPES[f.suffix])

    script_path = settings.resolve(settings.script)
    history_dir = settings.resolve(web.script_history_dir)

    def script_page(request: Request, text: str, status: int = 200, **context) -> Response:
        current = script_path.read_text() if script_path.exists() else ""
        return render(request, "admin_script.html", read_state.all(), status_code=status, **{
            "text": text, "base": script_edit.fingerprint(current), "history": script_edit.history(history_dir)[:30],
            "path": settings.script, **context})

    async def admin_script(request: Request) -> Response:
        current = script_path.read_text() if script_path.exists() else ""
        version = request.query_params.get("version", "")
        if version:
            if not script_edit.HISTORY_RE.match(version) or not (history_dir / version).is_file():
                return PlainTextResponse("No such version", status_code=404)
            text = (history_dir / version).read_text()
            return script_page(request, text, loaded=version, diff=script_edit.diff(current, text),
                               result=script_edit.check(text))
        saved = request.query_params.get("saved", "")
        return script_page(request, current, saved=saved if script_edit.HISTORY_RE.match(saved) or saved == "1" else "",
                           result=script_edit.check(current))

    async def admin_script_post(request: Request) -> Response:
        if not _same_origin(request):
            return PlainTextResponse("Cross-site request refused", status_code=403)
        limit = script_edit.MAX_BYTES * 4  # form encoding can triple the size
        try:
            if int(request.headers.get("content-length") or 0) > limit:
                return PlainTextResponse("The script is too large", status_code=413)
        except ValueError:
            pass
        body = await request.body()
        if len(body) > limit:
            return PlainTextResponse("The script is too large", status_code=413)
        form = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        text = script_edit.normalize((form.get("text") or [""])[0])
        action = (form.get("action") or ["check"])[0]
        base = (form.get("base") or [""])[0]
        current = script_path.read_text() if script_path.exists() else ""
        result = script_edit.check(text)
        changes = script_edit.diff(current, text)
        if action != "save":
            return script_page(request, text, result=result, diff=changes, checked=True)
        if base != script_edit.fingerprint(current):
            return script_page(request, text, 409, result=result, diff=changes, conflict=True)
        if not result.ok:
            return script_page(request, text, 400, result=result, diff=changes, checked=True)
        if text == current:
            return RedirectResponse("/admin/script?saved=1", status_code=303)
        who = request.client.host if request.client else ""
        backup = script_edit.save(script_path, text, history_dir, who=who)
        # The inbox's mailbox names follow the new script straight away.
        mailbox_names.clear()
        mailbox_names.update({m.id: m.name for m in result.script.messages.mailboxes})
        store.default_mailbox = result.script.messages.default_id()
        return RedirectResponse(f"/admin/script?saved={backup.name if backup else '1'}", status_code=303)

    async def admin_history(request: Request) -> Response:
        name = request.path_params["name"]
        if not script_edit.HISTORY_RE.match(name) or not (history_dir / name).is_file():
            return PlainTextResponse("No such version", status_code=404)
        return PlainTextResponse((history_dir / name).read_text(),
                                 headers={"content-disposition": f'attachment; filename="{name}"'})

    async def raw(request: Request) -> Response:
        rec = store.get(request.path_params["name"])
        if rec is None:
            return PlainTextResponse("Call not found", status_code=404)
        return JSONResponse(rec.data, headers={"content-disposition": f'attachment; filename="{rec.name}.json"'})

    routes = [
        Route("/", index),
        Route("/calls/{name}", detail),
        Route("/calls/{name}/audio", audio),
        Route("/calls/{name}/messages/{index:int}/audio", message_audio),
        Route("/messages", inbox),
        Route("/reports", reports_page),
        Route("/live", live_page),
        Route("/live.json", live_json),
        Route("/messages/mark", mark, methods=["POST"]),
        Route("/calls/{name}/json", raw),
        Route("/calls/{name}/correction", correct, methods=["POST"]),
        Mount("/static", StaticFiles(directory=str(HERE / "static")), name="static"),
    ]
    if web.script_editor:
        routes += [
            Route("/admin", lambda request: RedirectResponse("/admin/script", status_code=303)),
            Route("/admin/script", admin_script),
            Route("/admin/script", admin_script_post, methods=["POST"]),
            Route("/admin/script/history/{name}", admin_history),
        ]
    callpop = None
    if settings.callpop.enabled:
        from .callpop import CallPop, routes as callpop_routes

        if pims is None and settings.callpop.lookup:
            from ..pims import create_pims

            pims = create_pims(settings)
        callpop = CallPop(settings, pims)
        routes += callpop_routes(callpop, lambda request, name, **ctx: render(request, name, read_state.all(), **ctx),
                                 _same_origin)

    own_calllog = False
    if calllog is None and settings.calllog.enabled:
        from ..calllog.service import CallLogService
        from ..script import load_script

        script_file = settings.resolve(settings.script)
        calllog = CallLogService(settings, tz, lambda: load_script(script_file))
        own_calllog = True
    staff_ami = None
    if calllog is not None:
        from .staffcalls import routes as staff_routes

        routes[:0] = staff_routes(calllog, tz, lambda request, name, **ctx: render(request, name, read_state.all(), **ctx),
                                  _same_origin, store)
        if callpop is not None and callpop.ami is not None:
            callpop.listeners.append(calllog.on_ami_event)  # one AMI login for call pop and call grouping
        elif settings.callpop.ami_host and own_calllog:
            from ..callpop.ami import AmiClient

            cp = settings.callpop
            staff_ami = AmiClient(cp.ami_host, cp.ami_port, cp.ami_username, cp.ami_secret, calllog.on_ami_event)

    reviewer = None
    if settings.review.enabled:
        from ..review import ReviewWorker
        from ..script import load_script as _load_script

        rv = settings.review
        review_client = None
        if rv.use_claude:
            import anthropic

            review_client = anthropic.AsyncAnthropic(max_retries=2, timeout=120)
        review_script = settings.resolve(settings.script)
        reviewer = ReviewWorker(settings.resolve(settings.call_log_dir), lambda: _load_script(review_script),
                                review_client, rv.model, rv.effort, rv.interval_s)

    async def retention_loop():
        # Once a day at prune_at (clinic time, overnight by default): nothing is deleted during the working day.
        from ..retention import parse_hhmm, prune, seconds_until

        at = parse_hhmm(settings.prune_at)
        while True:
            await asyncio.sleep(seconds_until(at, datetime.now(tz)))
            try:
                await asyncio.to_thread(prune, settings.resolve(settings.call_log_dir),
                                        settings.keep_call_records_days, None, settings.resolve(web.inbox_db))
                if calllog is not None:
                    await asyncio.to_thread(calllog.prune_old)
            except Exception:
                logging.getLogger("vetagent.web").exception("could not remove old call records")

    @contextlib.asynccontextmanager
    async def lifespan(app):
        ami_task = None
        retention_task = (asyncio.create_task(retention_loop()) if settings.keep_call_records_days > 0 else None)
        if reviewer is not None:
            reviewer.start()
        if callpop:
            await callpop.start()
        if own_calllog:
            await calllog.start()
        if staff_ami is not None:
            ami_task = asyncio.create_task(staff_ami.run_forever())
        try:
            yield
        finally:
            if retention_task:
                retention_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await retention_task
            if ami_task:
                ami_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await ami_task
            if own_calllog:
                await calllog.stop()
            if callpop:
                await callpop.stop()
            if reviewer is not None:
                await reviewer.stop()

    if not settings.web.allowed_hosts:
        # The page has no sign-in and shows transcripts; it also changes things (script edits, corrections, read
        # marks). Without a Host check, a site that rebinds its DNS name to the proxy can read and post through a
        # clinic browser.
        logging.getLogger("vetagent.web").warning(
            "web.allowed_hosts is empty: set it to the portal's own name (see docs/technical.md, Access)")
    middleware = [Middleware(SecurityHeadersMiddleware)]
    if settings.web.allowed_hosts:  # refuse requests for other host names (DNS rebinding, stray proxies)
        middleware.insert(0, Middleware(TrustedHostMiddleware, allowed_hosts=settings.web.allowed_hosts))
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.callpop = callpop
    app.state.calllog = calllog
    app.state.reviewer = reviewer
    return app


def _phone_filter(n: str) -> str:
    d = "".join(c for c in (n or "") if c.isdigit())[-10:]
    if len(d) == 10:
        return f"({d[:3]}) {d[3:6]}-{d[6:]}"
    return n or "Unknown caller"


def serve(settings: Settings, tz: ZoneInfo, messages: Messages | None = None) -> None:
    import uvicorn

    web = settings.web
    app = create_app(settings, tz, messages)
    uvicorn.run(app, host=web.host, port=web.port, log_level="info",
                proxy_headers=True, forwarded_allow_ips=web.forwarded_allow_ips)


__all__ = ["create_app", "serve"]
