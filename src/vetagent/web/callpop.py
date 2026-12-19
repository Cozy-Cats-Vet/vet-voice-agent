"""The portal's call-pop page: /callpop, fed by Server-Sent Events from the AMI watcher.

The page keeps one EventSource open (it reconnects by itself) and raises a desktop notification for each
call. Like the rest of the portal it has no sign-in: the reverse proxy limits it to clinic computers.
The proxy must not buffer /callpop/events (nginx: `proxy_buffering off`, or rely on X-Accel-Buffering below).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from ..callpop.ami import AmiClient
from ..callpop.events import CallMatcher, IncomingCall
from ..callpop.hub import CallHub
from ..config import Settings

log = logging.getLogger("vetagent.callpop")

STATUS_EVERY_S = 15  # also keeps proxies from closing an idle stream


class CallPop:
    """Everything the call-pop page needs, created with the app and started in its lifespan."""

    def __init__(self, settings: Settings, pims=None):
        cp = settings.callpop
        self.settings = cp
        self.hub = CallHub(pims if cp.lookup else None, record_url_template=cp.record_url, keep=cp.keep_recent,
                           min_external_digits=settings.sip.min_external_digits if settings.sip else 10,
                           lookup_timeout_s=cp.lookup_timeout_s)
        self.matcher = CallMatcher(cp.watch_extension.strip() or None, {t.strip() for t in cp.watch_trunks if t.strip()})
        self.ami: AmiClient | None = None
        if cp.ami_host:
            self.ami = AmiClient(cp.ami_host, cp.ami_port, cp.ami_username, cp.ami_secret, self.on_event)
        self._task: asyncio.Task | None = None
        self.listeners: list = []  # other users of the same AMI events (staff-call grouping)

    def on_event(self, event: dict) -> None:
        if self.settings.log_events:
            log.debug("AMI event: %s", event)
        for listener in self.listeners:
            try:
                listener(event)
            except Exception:
                log.exception("AMI listener failed on %s", event.get("Event"))
        for call in self.matcher.match(event):
            self.hub.incoming(call)

    def status(self) -> dict:
        if self.ami is None:
            return {"ami": "off", "detail": "No AMI address is set (callpop.ami_host)."}
        if self.ami.connected:
            return {"ami": "connected", "detail": ""}
        return {"ami": "disconnected", "detail": self.ami.last_error or "Connecting to the phone system..."}

    async def start(self) -> None:
        if self.ami is None:
            log.warning("Call pop is on but callpop.ami_host is blank: only the test button will pop calls")
            return
        if not (self.matcher.watch_extension or self.matcher.watch_trunks):
            log.error("Call pop: set callpop.watch_extension or callpop.watch_trunks, or no call will ever pop up")
        if self.matcher.watch_extension and self.matcher.watch_trunks:
            log.warning("Call pop: both watch_extension and watch_trunks are set; a call matching both pops twice")
        self._task = asyncio.create_task(self.ami.run_forever())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self.hub.aclose()


def _sse(message: dict) -> bytes:
    return f"data: {json.dumps(message)}\n\n".encode()


def routes(callpop: CallPop, render, same_origin) -> list[Route]:
    async def page(request: Request) -> Response:
        return render(request, "callpop.html", test_button=callpop.settings.test_button)

    async def events(request: Request) -> Response:
        queue = callpop.hub.subscribe()

        async def stream():
            try:
                yield _sse({"type": "hello", "recent": list(callpop.hub.recent), **callpop.status()})
                while True:
                    try:
                        message = await asyncio.wait_for(queue.get(), STATUS_EVERY_S)
                    except asyncio.TimeoutError:
                        message = {"type": "status", **callpop.status()}
                    if not callpop.hub.is_subscribed(queue):
                        return  # dropped for falling behind: end the stream so the page reconnects afresh
                    yield _sse(message)
            finally:
                callpop.hub.unsubscribe(queue)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"x-accel-buffering": "no"})

    async def test(request: Request) -> Response:
        if not callpop.settings.test_button:
            return PlainTextResponse("The test button is off (callpop.test_button)", status_code=404)
        if not same_origin(request):
            return PlainTextResponse("Cross-site request refused", status_code=403)
        msg = callpop.hub.incoming(IncomingCall("4105550142", "TEST CALL", "test"))
        return JSONResponse({"ok": True, "call_id": msg["call_id"]})

    return [
        Route("/callpop", page),
        Route("/callpop/events", events),
        Route("/callpop/test", test, methods=["POST"]),
    ]
