"""Fan incoming calls out to every open call-pop page, and look each caller up in the practice system.

Each browser tab on /callpop holds one subscription (a queue). A call goes out at once as `incoming_call`;
the client lookup follows as `caller_lookup` with the same call id, so a slow or failing lookup never delays
the pop. The last few calls are kept in memory so a page opened mid-morning shows what already rang.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from datetime import datetime, timezone

from ..pims.base import Client, PimsClient, normalize_phone
from .events import IncomingCall

log = logging.getLogger("vetagent.callpop")


def record_url(template: str, client_id: str) -> str:
    return template.replace("{client_id}", client_id) if template and client_id else ""


def describe_client(c: Client, url_template: str) -> dict:
    return {
        "id": c.id,
        "name": f"{c.first_name} {c.last_name}".strip(),
        "pets": [{"name": p.name, "species": p.species, "alerts": p.alerts[:3]} for p in c.patients[:6]],
        "url": record_url(url_template, c.id),
    }


class CallHub:
    def __init__(self, pims: PimsClient | None = None, *, record_url_template: str = "", keep: int = 10,
                 min_external_digits: int = 10, lookup_timeout_s: float = 5):
        self.pims = pims
        self.record_url_template = record_url_template
        self.min_external_digits = min_external_digits
        self.lookup_timeout_s = lookup_timeout_s
        self.recent: deque[dict] = deque(maxlen=keep)
        self.subscribers: set[asyncio.Queue] = set()
        self._tasks: set[asyncio.Task] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self.subscribers.add(q)
        return q

    def is_subscribed(self, q: asyncio.Queue) -> bool:
        return q in self.subscribers

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    def publish(self, message: dict) -> None:
        for q in list(self.subscribers):
            try:
                q.put_nowait(message)
            except asyncio.QueueFull:  # a stuck tab: drop it; its stream ends, and the page reconnects and gets the recent list
                self.subscribers.discard(q)

    def incoming(self, call: IncomingCall) -> dict:
        """Announce a call now and start its lookup. Returns the message sent."""
        now = time.time()
        msg = {
            "type": "incoming_call",
            "call_id": f"{int(now * 1000)}-{re.sub(r'[^0-9A-Za-z]', '', call.number)}",
            "number": call.number,
            "name": call.name,
            "source": call.source,
            "at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "lookup": "pending" if self._should_look_up(call.number) else None,
            "clients": [],
        }
        self.recent.appendleft(msg)
        self.publish(msg)
        log.info("Incoming call from %s (%s)", call.number, call.source)
        if msg["lookup"]:
            task = asyncio.get_running_loop().create_task(self._look_up(msg))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return msg

    def _should_look_up(self, number: str) -> bool:
        return self.pims is not None and len(normalize_phone(number)) >= self.min_external_digits

    async def _look_up(self, msg: dict) -> None:
        error = None
        clients: list[dict] = []
        try:
            found = await asyncio.wait_for(self.pims.find_clients_by_phone(msg["number"]), self.lookup_timeout_s)
            clients = [describe_client(c, self.record_url_template) for c in found[:5]]
        except asyncio.TimeoutError:
            error = "The client lookup took too long."
        except Exception as exc:
            log.warning("Call-pop lookup for %s failed: %s", msg["number"], exc)
            error = "The client lookup failed."
        msg.update(lookup="done", clients=clients, error=error)  # the copy in `recent` too
        self.publish({"type": "caller_lookup", "call_id": msg["call_id"], "clients": clients, "error": error})

    async def aclose(self) -> None:
        for t in list(self._tasks):
            t.cancel()
