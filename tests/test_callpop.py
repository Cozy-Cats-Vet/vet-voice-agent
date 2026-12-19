"""Call pop: which AMI events pop up, the AMI client against a fake UCM, the lookup, and the portal page."""

from __future__ import annotations

import asyncio
import json
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

from vetagent.callpop.ami import AmiClient, AmiError
from vetagent.callpop.events import CallMatcher, IncomingCall, caller_name, channel_name
from vetagent.callpop.hub import CallHub
from vetagent.web.app import create_app

TZ = ZoneInfo("America/New_York")

# A ring-group call as the clinic's UCM sends it (DialBegin, newer Asterisk shape).
RING_GROUP = [
    {"Event": "DialBegin", "Channel": "PJSIP/trunk_5-000011a2", "DestChannel": f"PJSIP/{ext}-000011a{i}",
     "CallerIDNum": "4105550142", "CallerIDName": "MORALES DANA"}
    for i, ext in enumerate(("101", "102", "105"), start=3)
]


# ---- matching ---------------------------------------------------------------


def test_channel_and_name_parsing():
    assert channel_name("PJSIP/105-00000012") == "105"
    assert channel_name("PJSIP/trunk_3-00000045") == "trunk_3"
    assert channel_name("") is None
    assert caller_name({"CallerIDName": "<unknown>"}) is None
    assert caller_name({"CallerIDName": " Dana "}) == "Dana"


def test_trunk_watch_pops_a_ring_group_call_once():
    m = CallMatcher(watch_trunks={"trunk_5"})
    pops = [c for e in RING_GROUP for c in m.match(e)]
    assert pops == [IncomingCall("4105550142", "MORALES DANA", "trunk:trunk_5", "PJSIP/trunk_5-000011a2")]


def test_a_call_pops_once_until_it_hangs_up():
    now = [0.0]
    m = CallMatcher(watch_trunks={"trunk_5"}, watch_extension="105", clock=lambda: now[0])
    ring = dict(RING_GROUP[0], Linkedid="1700.1", DestChannel="PJSIP/105-000011a3")
    assert len(m.match(ring)) == 2  # both rules
    now[0] = 45  # still ringing, rolled over to another group, or transferred: same call, no new pop
    assert m.match(dict(ring, DestChannel="PJSIP/105-000011b0")) == []
    assert m.match({"Event": "Hangup", "Channel": "PJSIP/105-000011b0", "Linkedid": "1700.1"}) == []
    assert m.match(dict(ring, DestChannel="PJSIP/105-000011b1")) == []  # a phone hanging up isn't the call ending
    m.match({"Event": "Hangup", "Channel": ring["Channel"], "Linkedid": "1700.1"})
    assert len(m.match(ring)) == 2  # the caller hung up: the same ids again would be a new call


def test_a_missed_hangup_is_forgotten_eventually():
    now = [0.0]
    m = CallMatcher(watch_trunks={"trunk_5"}, clock=lambda: now[0])
    assert m.match(RING_GROUP[0])
    now[0] = 60
    assert m.match(RING_GROUP[0]) == []
    now[0] = m.max_call_s + 1
    assert m.match(RING_GROUP[0])


def test_outbound_call_through_a_trunk_never_pops():
    m = CallMatcher(watch_trunks={"trunk_5"})
    outbound = {"Event": "DialBegin", "Channel": "PJSIP/105-00000020", "DestChannel": "PJSIP/trunk_5-00000021",
                "CallerIDNum": "105"}
    assert m.match(outbound) == []


def test_extension_watch_both_event_shapes():
    m = CallMatcher(watch_extension="105")
    assert [c.source for e in RING_GROUP for c in m.match(e)] == ["extension:105"]
    old = {"Event": "Dial", "SubEvent": "Begin", "Channel": "SIP/trunk-1", "Destination": "SIP/105-0001",
           "CallerID": "4105550142"}
    assert m.match(old)[0].number == "4105550142"
    assert m.match({**old, "SubEvent": "End"}) == []
    assert m.match({"Event": "DialEnd", "DestChannel": "PJSIP/105-1"}) == []
    assert m.match({"Event": "Newchannel", "Channel": "PJSIP/105-1"}) == []


# ---- AMI client against a fake UCM ------------------------------------------


async def fake_ucm(script):
    """A TCP server speaking just enough AMI. `script(reader, writer)` runs per connection."""
    server = await asyncio.start_server(script, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def read_action(reader):
    lines = []
    while (line := (await reader.readline()).decode().rstrip("\r\n")):
        lines.append(line)
    return dict(l.split(": ", 1) for l in lines)


async def test_ami_logs_in_and_delivers_events():
    got = []
    seen_login = {}

    async def ucm(reader, writer):
        writer.write(b"Asterisk Call Manager/5.0.1\r\n")
        seen_login.update(await read_action(reader))
        writer.write(b"Response: Success\r\nMessage: Authentication accepted\r\n\r\n")
        for e in RING_GROUP[:2]:
            writer.write("".join(f"{k}: {v}\r\n" for k, v in e.items()).encode() + b"\r\n")
        await writer.drain()
        writer.close()

    server, port = await fake_ucm(ucm)
    async with server:
        client = AmiClient("127.0.0.1", port, "callpop", "s3cret", got.append)
        with pytest.raises(AmiError, match="closed"):
            await client.run_once()
    assert seen_login["Action"] == "Login" and seen_login["Username"] == "callpop" and seen_login["Secret"] == "s3cret"
    assert [e["DestChannel"] for e in got] == ["PJSIP/101-000011a3", "PJSIP/102-000011a4"]
    assert client.connected is False


async def test_ami_bad_login_is_reported():
    async def ucm(reader, writer):
        writer.write(b"Asterisk Call Manager/5.0.1\r\n")
        await read_action(reader)
        writer.write(b"Response: Error\r\nMessage: Authentication failed\r\n\r\n")
        await writer.drain()

    server, port = await fake_ucm(ucm)
    async with server:
        with pytest.raises(AmiError, match="Authentication failed"):
            await AmiClient("127.0.0.1", port, "u", "wrong", lambda e: None).run_once()


async def test_ami_silent_connection_is_dropped():
    """A UCM that stops answering (pings included) is noticed and reconnected, not waited on forever."""
    async def ucm(reader, writer):
        writer.write(b"Asterisk Call Manager/5.0.1\r\n")
        await read_action(reader)
        writer.write(b"Response: Success\r\n\r\n")
        await writer.drain()
        await asyncio.sleep(5)

    server, port = await fake_ucm(ucm)
    async with server:
        client = AmiClient("127.0.0.1", port, "u", "p", lambda e: None, ping_interval_s=0.05, idle_timeout_s=0.2)
        with pytest.raises(AmiError, match="nothing from the UCM"):
            await client.run_once()


async def test_ami_handler_error_does_not_drop_connection():
    got = []

    def handler(e):
        got.append(e)
        raise ValueError("boom")

    async def ucm(reader, writer):
        writer.write(b"Asterisk Call Manager/5.0.1\r\n")
        await read_action(reader)
        writer.write(b"Response: Success\r\n\r\nEvent: DialBegin\r\n\r\nEvent: DialBegin\r\n\r\n")
        await writer.drain()
        writer.close()

    server, port = await fake_ucm(ucm)
    async with server:
        with pytest.raises(AmiError):
            await AmiClient("127.0.0.1", port, "u", "p", handler).run_once()
    assert len(got) == 2


# ---- hub: pop first, look up after ------------------------------------------


async def test_hub_pops_then_looks_up(pims):
    hub = CallHub(pims, record_url_template="https://app.nectarvet.com/clients/{client_id}")
    q = hub.subscribe()
    hub.incoming(IncomingCall("+1 (410) 555-0142", None, "trunk:trunk_5"))
    first = await asyncio.wait_for(q.get(), 1)
    assert first["type"] == "incoming_call" and first["lookup"] == "pending" and first["clients"] == []
    second = await asyncio.wait_for(q.get(), 1)
    assert second["type"] == "caller_lookup" and second["call_id"] == first["call_id"]
    (dana,) = second["clients"]
    assert dana["name"] == "Dana Morales" and dana["url"] == "https://app.nectarvet.com/clients/C1001"
    assert [p["name"] for p in dana["pets"]] == ["Biscuit", "Miso"]
    assert hub.recent[0]["lookup"] == "done" and hub.recent[0]["clients"] == second["clients"]


async def test_hub_skips_lookup_for_internal_and_survives_failure(pims):
    hub = CallHub(pims)
    assert hub.incoming(IncomingCall("105", None, "extension:105"))["lookup"] is None

    class Broken:
        async def find_clients_by_phone(self, phone):
            raise RuntimeError("NectarVet down")

    hub = CallHub(Broken())
    q = hub.subscribe()
    hub.incoming(IncomingCall("4105550142", None, "test"))
    await q.get()
    result = await asyncio.wait_for(q.get(), 1)
    assert result["error"] == "The client lookup failed." and result["clients"] == []


async def test_hub_drops_a_stuck_subscriber():
    hub = CallHub()
    q = hub.subscribe()
    for _ in range(101):
        hub.incoming(IncomingCall("105", None, "test"))
    assert q not in hub.subscribers
    assert len(hub.recent) == 10


# ---- portal page --------------------------------------------------------------


@pytest.fixture
def cp_settings(settings, tmp_path):
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    settings.callpop.enabled = True
    settings.callpop.test_button = True
    return settings


def test_callpop_off_by_default(settings, tmp_path):
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    client = TestClient(create_app(settings, TZ))
    assert client.get("/callpop").status_code == 404
    assert "Call pop" not in client.get("/").text


def test_callpop_page_and_script_policy(cp_settings, pims):
    with TestClient(create_app(cp_settings, TZ, pims=pims)) as client:
        page = client.get("/callpop")
        assert page.status_code == 200 and "callpop.js" in page.text
        assert "script-src 'self'" in page.headers["content-security-policy"]
        # every other page still runs no script at all
        assert "script-src 'none'" in client.get("/").headers["content-security-policy"]
        assert 'href="/callpop"' in client.get("/").text
        assert client.get("/static/callpop.js").status_code == 200


def test_test_button_needs_same_origin_and_setting(cp_settings, pims):
    app = create_app(cp_settings, TZ, pims=pims)
    with TestClient(app) as client:
        assert client.post("/callpop/test", headers={"sec-fetch-site": "cross-site"}).status_code == 403
        assert client.post("/callpop/test").json()["ok"] is True
        assert app.state.callpop.hub.recent[0]["name"] == "TEST CALL"
    cp_settings.callpop.test_button = False
    with TestClient(create_app(cp_settings, TZ, pims=pims)) as client:
        assert client.post("/callpop/test").status_code == 404


async def test_event_stream_sends_recent_calls_and_status(cp_settings, pims):
    app = create_app(cp_settings, TZ, pims=pims)
    cp = app.state.callpop
    cp.hub.incoming(IncomingCall("4105550142", None, "test"))
    route = next(r for r in app.routes if getattr(r, "path", "") == "/callpop/events")
    response = await route.endpoint(None)
    body = response.body_iterator
    hello = json.loads((await body.__anext__()).decode().removeprefix("data: "))
    assert hello["type"] == "hello" and hello["ami"] == "off" and hello["recent"][0]["number"] == "4105550142"
    cp.hub.incoming(IncomingCall("105", "Front desk", "extension:105"))
    live = json.loads((await asyncio.wait_for(body.__anext__(), 1)).decode().removeprefix("data: "))
    assert live["type"] == "incoming_call" and live["number"] == "105"
    await body.aclose()
    assert not cp.hub.subscribers
    await cp.stop()


async def test_a_dropped_tab_stream_ends_so_the_page_reconnects(cp_settings, pims):
    app = create_app(cp_settings, TZ, pims=pims)
    cp = app.state.callpop
    route = next(r for r in app.routes if getattr(r, "path", "") == "/callpop/events")
    body = (await route.endpoint(None)).body_iterator
    await body.__anext__()  # hello
    for _ in range(101):  # the tab isn't reading: its queue overflows and it is dropped
        cp.hub.incoming(IncomingCall("105", None, "test"))
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(body.__anext__(), 1)
    await cp.stop()


async def test_ami_events_reach_the_page(cp_settings, pims):
    cp_settings.callpop.watch_trunks = ["trunk_5"]
    cp = create_app(cp_settings, TZ, pims=pims).state.callpop
    for e in RING_GROUP:
        cp.on_event(e)
    assert len(cp.hub.recent) == 1 and cp.hub.recent[0]["source"] == "trunk:trunk_5"
    await cp.stop()
