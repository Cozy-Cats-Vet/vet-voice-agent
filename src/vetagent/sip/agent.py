"""pjsua2 SIP user agent that answers transferred calls and bridges audio to a CallSession.

Threads:
- Main thread: runs pjsua2 (all SIP work happens here via libHandleEvents).
- Media clock thread (owned by PJSIP): calls our AudioMediaPort every 20 ms.
- Asyncio thread: runs the CallSessions (STT, Claude, TTS).
Calls into pjsua2 from the asyncio side are queued and executed on the main thread.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import gc
import logging
import queue
import threading
import time
from typing import Callable

import anthropic
import pjsua2 as pj

from ..callerid import CallerId, caller_id_from_message, request_method
from ..config import Settings
from ..live import HEARTBEAT_S, LiveCalls
from ..pims import PimsClient
from ..script import Script
from ..session import CallSession
from ..speech import FRAME_BYTES, FRAME_MS, SAMPLE_RATE
from ..speech.deepgram import DeepgramSTT, DeepgramTTS
from .sources import SourceFilter
from .handoff import identity_header
from .tones import ringback

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Plumbing between threads
# ---------------------------------------------------------------------------


class AsyncRunner:
    """An asyncio event loop on a background thread."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="asyncio", daemon=True)
        self.thread.start()

    def submit(self, coro) -> concurrent.futures.Future:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def call_soon(self, fn: Callable, *args) -> None:
        self.loop.call_soon_threadsafe(fn, *args)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)


class MainThreadQueue:
    """Work that must run on the pjsua2 thread, with results returned to asyncio."""

    def __init__(self):
        self._q: queue.SimpleQueue[tuple[Callable, concurrent.futures.Future]] = queue.SimpleQueue()

    def run(self, fn: Callable) -> concurrent.futures.Future:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._q.put((fn, fut))
        return fut

    def drain(self) -> None:
        while True:
            try:
                fn, fut = self._q.get_nowait()
            except queue.Empty:
                return
            try:
                fut.set_result(fn())
            except Exception as exc:
                fut.set_exception(exc)


class PlaybackBuffer:
    """Thread-safe outgoing audio buffer (asyncio writes, media thread reads)."""

    BYTES_PER_MS = SAMPLE_RATE * 2 // 1000

    def __init__(self):
        self._buf = bytearray()
        self._lock = threading.Lock()

    def write(self, pcm: bytes) -> None:
        with self._lock:
            self._buf.extend(pcm)

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()

    def pending_ms(self) -> float:
        with self._lock:
            return len(self._buf) / self.BYTES_PER_MS

    def read_frame(self, size: int) -> bytes:
        with self._lock:
            chunk = bytes(self._buf[:size])
            del self._buf[:size]
        if len(chunk) < size:
            chunk += b"\x00" * (size - len(chunk))  # silence
        return chunk


class MediaBridge(pj.AudioMediaPort):
    """Conference-bridge port: receives the caller's audio, supplies the agent's audio."""

    def __init__(self, on_audio: Callable[[bytes], None], playback: PlaybackBuffer):
        super().__init__()
        self.on_audio = on_audio
        self.playback = playback
        fmt = pj.MediaFormatAudio()
        fmt.init(pj.PJMEDIA_FORMAT_PCM, SAMPLE_RATE, 1, FRAME_MS * 1000, 16)
        self.createPort("ai-agent", fmt)

    def onFrameRequested(self, frame):  # agent -> caller
        frame.type = pj.PJMEDIA_FRAME_TYPE_AUDIO
        frame.buf = pj.ByteVector(self.playback.read_frame(FRAME_BYTES))
        frame.size = FRAME_BYTES

    def onFrameReceived(self, frame):  # caller -> agent
        if frame.type == pj.PJMEDIA_FRAME_TYPE_AUDIO and frame.size:
            self.on_audio(bytes(frame.buf))


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------


class SipCallControl:
    def __init__(self, call: "AgentCall"):
        self.call = call

    async def transfer(self, target: str, announce: bytes = b"", display: str = "", number: str = "") -> bool:
        return await self.call.transfer(target, announce=announce, display=display, number=number)

    async def hangup(self) -> None:
        await asyncio.wrap_future(self.call.agent.main.run(self.call.safe_hangup))


class AgentCall(pj.Call):
    def __init__(self, agent: "SipAgent", account: pj.Account, call_id: int, invite: str = ""):
        super().__init__(account, call_id)
        self.agent = agent
        self.session = None  # CallSession, or EchoSession in sip-test mode
        self.bridge: MediaBridge | None = None
        self.playback = PlaybackBuffer()
        self._xfer_future: asyncio.Future | None = None
        self._disconnected = False
        info = self.getInfo()
        self.call_id_str = info.callIdString
        self.min_digits = agent.settings.sip.min_external_digits
        if invite:
            self.caller_id = caller_id_from_message(invite, self.min_digits)
        else:  # no raw INVITE: fall back to the From URI
            self.caller_id = caller_id_from_message(f"INVITE x SIP/2.0\r\nFrom: {info.remoteUri}\r\n\r\n",
                                                    self.min_digits)
        self._last_identity_headers = self.caller_id.headers
        self.caller_number = self.caller_id.number
        log.info("caller ID: %s", self.caller_id.describe())
        log.debug("caller ID headers: %s", self.caller_id.headers)

    # pjsua2 callbacks (main thread) ------------------------------------------

    def onCallState(self, prm):
        info = self.getInfo()
        log.info("call %s state: %s", self.caller_number, info.stateText)
        if info.state == pj.PJSIP_INV_STATE_DISCONNECTED and not self._disconnected:
            self._disconnected = True
            if self.session:
                self.agent.runner.submit(self.session.caller_hung_up())
            self.agent.live.remove(self.call_id_str)
            self.agent.forget(self)

    def onCallMediaState(self, prm):
        info = self.getInfo()
        for mi in info.media:
            if mi.type == pj.PJMEDIA_TYPE_AUDIO and mi.status == pj.PJSUA_CALL_MEDIA_ACTIVE:
                if self.bridge is None:
                    self.bridge = MediaBridge(self._on_audio, self.playback)
                    self._start_session()
                aud = self.getAudioMedia(mi.index)
                aud.startTransmit(self.bridge)
                self.bridge.startTransmit(aud)

    def onDtmfEvent(self, prm):
        # Keypad press, RFC 2833 or SIP INFO (pjsua2 reports both here, never via onDtmfDigit).
        # RFC 2833 reports one key several times (start, duration updates, end): act on the first only.
        # In-band tones are not detected: set the PBX extension's DTMF mode to RFC2833.
        if prm.flags & _DTMF_IS_UPDATE:
            return
        method = "rfc2833" if prm.method == pj.PJSUA_DTMF_METHOD_RFC2833 else "sip-info"
        log.debug("call %s keypad %r (%s)", self.caller_number, prm.digit, method)
        if self.session is not None and hasattr(self.session, "feed_dtmf"):
            self.agent.runner.call_soon(self.session.feed_dtmf, prm.digit)

    def onCallTsxState(self, prm):
        # Mid-call re-INVITE / UPDATE from the PBX: may carry a connected-line (identity) update,
        # e.g. once an attended transfer completes and we are now talking to the original caller.
        try:
            e = prm.e
            if e.type != pj.PJSIP_EVENT_TSX_STATE or e.body.tsxState.type != pj.PJSIP_EVENT_RX_MSG:
                return
            rdata = e.body.tsxState.src.rdata
            msg, source = rdata.wholeMsg, rdata.srcAddress
        except Exception:
            return
        if request_method(msg) in ("INVITE", "UPDATE"):
            self._identity_message(msg, source)

    def onCallRxReinvite(self, prm):
        try:
            self._identity_message(prm.rdata.wholeMsg, prm.rdata.srcAddress)
        except Exception:
            log.debug("could not read re-INVITE", exc_info=True)

    def _identity_message(self, msg: str, source: str) -> None:
        if not self.agent.sources.allows(source):
            log.warning("ignoring a caller ID update from %s: not the PBX", source)
            return
        cid = caller_id_from_message(msg, self.min_digits)
        identity = {k: v for k, v in cid.headers.items() if k != "from"}
        if not identity or identity == {k: v for k, v in self._last_identity_headers.items() if k != "from"}:
            return  # no identity headers, or the same ones we already have
        self._last_identity_headers = cid.headers
        log.info("caller ID update from the PBX: %s", cid.describe())
        log.debug("caller ID headers: %s", cid.headers)
        if cid.number:
            self.caller_number = cid.number
        if self.session is not None and hasattr(self.session, "caller_identified"):
            self.agent.runner.submit(self.session.caller_identified(cid))
        else:
            self.caller_id = cid  # session not started yet: it will use this one

    def onCallTransferStatus(self, prm):
        log.info("transfer status %s %s (final=%s)", prm.statusCode, prm.reason, prm.finalNotify)
        if prm.statusCode >= 200 or prm.finalNotify:
            ok = 200 <= prm.statusCode < 300
            fut = self._xfer_future
            if fut is not None and not fut.done():
                self.agent.runner.call_soon(_set_if_pending, fut, ok)
            prm.cont = False

    # helpers ---------------------------------------------------------------

    def _on_audio(self, pcm: bytes) -> None:  # media thread
        if self.session is not None:
            self.agent.runner.call_soon(self.session.feed_audio, pcm)

    def _start_session(self) -> None:
        a = self.agent
        a.live.add(self.call_id_str, self.caller_number)
        if a.echo_test:
            from .echo import EchoSession

            self.session = EchoSession(self.playback, SipCallControl(self), self.caller_id,
                                       a.settings.sip.transfer_target, pims=a.pims)
            a.runner.submit(self.session.start()).add_done_callback(self._session_started)
            return
        self.session = CallSession(
            settings=a.settings,
            script=a.script_loader(),
            pims=a.pims,
            llm_client=a.llm,
            stt=DeepgramSTT(a.settings.stt),
            tts=a.tts,
            sink=self.playback,
            control=SipCallControl(self),
            caller_id=self.caller_id,
            call_ref=self.call_id_str,
            transfer_target=a.settings.sip.transfer_target,
            live=a.live,
        )
        fut = a.runner.submit(self.session.start())
        fut.add_done_callback(self._session_started)

    def _session_started(self, fut: concurrent.futures.Future) -> None:
        if fut.exception():
            log.error("session failed to start: %s", fut.exception())
            self.agent.main.run(self.safe_hangup)

    async def transfer(self, target: str, announce: bytes = b"", display: str = "", number: str = "") -> bool:
        if self.agent.settings.sip.transfer_mode == "blind":
            return await self._blind_transfer(target)
        return await self._attended_transfer(target, announce, display, number)

    async def _blind_transfer(self, target: str) -> bool:
        """REFER straight away. True once the PBX reports the transfer went through."""
        loop = asyncio.get_running_loop()
        self._xfer_future = loop.create_future()

        def do_xfer():
            self.xfer(target, pj.CallOpParam(True))

        try:
            await asyncio.wrap_future(self.agent.main.run(do_xfer))
            ok = await asyncio.wait_for(self._xfer_future, timeout=15)
        except Exception as exc:
            log.warning("transfer to %s failed: %s", target, exc)
            return False
        if ok:
            await asyncio.wrap_future(self.agent.main.run(self.safe_hangup))
        return ok

    async def _attended_transfer(self, target: str, announce: bytes = b"", display: str = "",
                                 number: str = "") -> bool:
        """Ring the front desk on a second call while the caller hears ringback. Only when someone answers is the
        caller handed over (REFER with Replaces), so the caller is never left ringing an empty desk. False if nobody
        answered within transfer_ring_s, the desk was busy, or the hand-over failed: the caller is still with us.

        `display` and `number` are sent as P-Asserted-Identity on the ringing call, so the desk phone can show who
        is being transferred (if the PBX trusts the agent's identity headers). `announce` (PCM) is played to whoever
        answers before the hand-over: one line saying who the caller is and why."""
        a = self.agent
        ring_s = a.settings.sip.transfer_ring_s
        consult = ConsultCall(a, a.account)
        prm = pj.CallOpParam(True)
        if display or number:
            h = pj.SipHeader()
            h.hName = "P-Asserted-Identity"
            h.hValue = identity_header(display, number or a.settings.sip.username, a.settings.sip.domain)
            prm.txOption.headers.append(h)

        def dial():
            consult.makeCall(target, prm)

        try:
            await asyncio.wrap_future(a.main.run(dial))
        except Exception as exc:
            log.warning("could not ring %s for the transfer: %s", target, exc)
            return False
        log.info("ringing %s for an attended transfer (up to %.0f s)", target, ring_s)
        started = time.monotonic()
        played_ms = 0
        try:
            while True:
                if self._disconnected:
                    log.info("caller hung up while the front desk was ringing")
                    return False
                if consult.answered:
                    break
                if consult.ended:
                    log.info("transfer target %s didn't take the call (%s)", target, consult.end_reason)
                    return False
                if time.monotonic() - started >= ring_s:
                    log.info("nobody answered %s within %.0f s", target, ring_s)
                    return False
                while self.playback.pending_ms() < 300:  # keep a little ringback queued, no more
                    self.playback.write(ringback(played_ms, 100))
                    played_ms += 100
                await asyncio.sleep(0.05)
        finally:
            self.playback.clear()
            if not consult.answered or self._disconnected:
                await asyncio.wrap_future(a.main.run(consult.safe_hangup))
                a.keep_alive(consult)

        if announce:
            log.info("%s answered: telling them who it is", target)
            consult.playback.write(announce)
            deadline = time.monotonic() + 15
            while (consult.playback.pending_ms() > 0 and not consult.ended and not self._disconnected
                   and time.monotonic() < deadline):
                while self.playback.pending_ms() < 300:  # the caller keeps hearing ringback meanwhile
                    self.playback.write(ringback(played_ms, 100))
                    played_ms += 100
                await asyncio.sleep(0.05)
            self.playback.clear()
            if consult.ended or self._disconnected:
                log.info("the transfer ended during the introduction (%s)",
                         "caller hung up" if self._disconnected else f"desk hung up: {consult.end_reason}")
                await asyncio.wrap_future(a.main.run(consult.safe_hangup))
                a.keep_alive(consult)
                return False
            await asyncio.sleep(0.3)  # let the last words leave before the line is handed over
        log.info("%s answered: handing the caller over", target)
        loop = asyncio.get_running_loop()
        self._xfer_future = loop.create_future()

        def do_replace():
            self.xferReplaces(consult, pj.CallOpParam(True))

        try:
            await asyncio.wrap_future(a.main.run(do_replace))
            ok = await asyncio.wait_for(self._xfer_future, timeout=10)
        except Exception as exc:
            log.warning("hand-over to %s failed: %s", target, exc)
            ok = False
        if not ok:
            # Someone picked up but the PBX refused the hand-over. Don't leave them on a silent line.
            log.error("the PBX refused the attended transfer to %s; check that the extension may transfer (REFER "
                      "with Replaces)", target)
            await asyncio.wrap_future(a.main.run(consult.safe_hangup))
            a.keep_alive(consult)
            return False
        await asyncio.wrap_future(a.main.run(self.safe_hangup))
        await asyncio.wrap_future(a.main.run(consult.safe_hangup))  # usually the PBX has already ended it
        a.keep_alive(consult)
        return True

    def safe_hangup(self) -> None:
        if not self._disconnected:
            try:
                self.hangup(pj.CallOpParam(True))
            except pj.Error as exc:
                log.debug("hangup: %s", exc.info())


class ConsultCall(pj.Call):
    """The agent's own call to the front desk during an attended transfer. No audio is bridged: the caller is
    handed over the moment someone answers. State is read from the asyncio side; plain attributes are enough."""

    def __init__(self, agent: "SipAgent", account: pj.Account):
        super().__init__(account)
        self.agent = agent
        self.answered = False
        self.ended = False
        self.end_reason = ""
        self.playback = PlaybackBuffer()  # the introduction the desk hears once they answer
        self.bridge: MediaBridge | None = None

    def onCallState(self, prm):
        info = self.getInfo()
        if info.state == pj.PJSIP_INV_STATE_CONFIRMED:
            self.answered = True
        elif info.state == pj.PJSIP_INV_STATE_DISCONNECTED:
            self.ended = True
            self.end_reason = f"{info.lastStatusCode} {info.lastReason}".strip()

    def onCallMediaState(self, prm):
        info = self.getInfo()
        for mi in info.media:
            if mi.type == pj.PJMEDIA_TYPE_AUDIO and mi.status == pj.PJSUA_CALL_MEDIA_ACTIVE and self.bridge is None:
                self.bridge = MediaBridge(lambda pcm: None, self.playback)  # we only talk; the desk isn't heard
                self.bridge.startTransmit(self.getAudioMedia(mi.index))

    def safe_hangup(self) -> None:
        if not self.ended:
            try:
                self.hangup(pj.CallOpParam(True))
            except pj.Error as exc:
                log.debug("consult hangup: %s", exc.info())


_DTMF_IS_UPDATE = getattr(pj, "PJMEDIA_STREAM_DTMF_IS_UPDATE", 1)



def _set_if_pending(fut: asyncio.Future, value) -> None:
    if not fut.done():
        fut.set_result(value)


class AgentAccount(pj.Account):
    def __init__(self, agent: "SipAgent"):
        super().__init__()
        self.agent = agent

    def onRegState(self, prm):
        info = self.getInfo()
        log.info("registration: %s %s (active=%s)", info.regStatus, info.regStatusText, info.regIsActive)
        if not info.regIsActive:
            log.warning("not registered with the phone system (%s %s): calls can't reach the agent",
                        info.regStatus, info.regStatusText)
        self.agent.live.registration(info.regIsActive, f"{info.regStatus} {info.regStatusText}".strip())

    def onIncomingCall(self, prm):
        source = prm.rdata.srcAddress
        call = AgentCall(self.agent, self, prm.callId, invite=prm.rdata.wholeMsg)
        op = pj.CallOpParam()
        if not self.agent.sources.allows(source):
            log.warning("refusing a call from %s: not the PBX (sip.allowed_sources)", source)
            op.statusCode = 403
            call.hangup(op)
            return
        if len(self.agent.calls) >= self.agent.settings.sip.max_concurrent_calls:
            log.warning("busy: rejecting call from %s", call.caller_number)
            op.statusCode = 486
            call.hangup(op)
            return
        log.info("incoming call from %s", call.caller_number)
        self.agent.calls[call.call_id_str] = call
        op.statusCode = 200
        call.answer(op)


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------


class SipAgent:
    def __init__(
        self,
        settings: Settings,
        script_loader: Callable[[], Script] | None = None,
        pims: PimsClient | None = None,
        echo_test: bool = False,
    ):
        if settings.sip is None:
            raise ValueError("settings.yaml has no sip section")
        self.settings = settings
        self.script_loader = script_loader
        self.pims = pims
        self.echo_test = echo_test
        self.runner = AsyncRunner()
        self.main = MainThreadQueue()
        self.llm = None if echo_test else anthropic.AsyncAnthropic()
        self.tts = None if echo_test else DeepgramTTS(settings.tts)
        self.calls: dict[str, AgentCall] = {}
        sip = settings.sip
        self.sources = SourceFilter(sip.allowed_sources or [sip.registrar])
        log.info("accepting calls only from %s", ", ".join(sorted(self.sources.allowed)) or "nowhere (check sip.allowed_sources)")
        self._graveyard: list[pj.Call] = []
        self.live = LiveCalls(settings.resolve(settings.live_status_file))
        self._stop = threading.Event()
        self.ep: pj.Endpoint | None = None
        self.account: AgentAccount | None = None

    def forget(self, call: AgentCall) -> None:
        self.calls.pop(call.call_id_str, None)
        self._graveyard.append(call)  # keep the Python object alive until pjsua2 is done with it

    def keep_alive(self, call: pj.Call) -> None:
        self._graveyard.append(call)  # a consult call: same reason

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        s = self.settings.sip
        ep = self.ep = pj.Endpoint()
        ep.libCreate()
        cfg = pj.EpConfig()
        cfg.uaConfig.threadCnt = 0
        cfg.uaConfig.mainThreadOnly = True
        cfg.uaConfig.userAgent = "vetagent/0.1"
        cfg.logConfig.level = s.log_level
        cfg.logConfig.consoleLevel = s.log_level
        cfg.medConfig.clockRate = SAMPLE_RATE
        cfg.medConfig.sndClockRate = SAMPLE_RATE
        cfg.medConfig.ecTailLen = 0  # no acoustic echo on a SIP leg
        cfg.medConfig.noVad = True
        ep.libInit(cfg)

        tcfg = pj.TransportConfig()
        tcfg.port = s.local_port
        ep.transportCreate(pj.PJSIP_TRANSPORT_UDP, tcfg)
        ep.libStart()
        ep.audDevManager().setNullDev()  # no sound card; the conference bridge runs on a timer
        for codec in ep.codecEnum2():
            prio = {"PCMU/8000/1": 255, "PCMA/8000/1": 254}.get(codec.codecId, 0)
            ep.codecSetPriority(codec.codecId, prio)

        acfg = pj.AccountConfig()
        acfg.idUri = f"sip:{s.username}@{s.domain}"
        acfg.regConfig.registrarUri = f"sip:{s.registrar}"
        acfg.regConfig.timeoutSec = 300
        acfg.sipConfig.authCreds.append(pj.AuthCredInfo("digest", s.realm or "*", s.auth_username or s.username, 0, s.password))
        acfg.natConfig.sipOutboundUse = 0
        self.account = AgentAccount(self)
        self.account.create(acfg)
        log.info("registering %s at %s (listening on UDP %d)", acfg.idUri, s.registrar, s.local_port)

        self.live.write()
        last_beat = time.monotonic()
        try:
            while not self._stop.is_set():
                ep.libHandleEvents(20)
                self.main.drain()
                if time.monotonic() - last_beat >= HEARTBEAT_S:  # lets the portal tell a quiet agent from a stopped one
                    self.live.write()
                    last_beat = time.monotonic()
        finally:
            self._shutdown()

    def _shutdown(self) -> None:
        log.info("shutting down")
        self.live.clear()
        for call in list(self.calls.values()):
            call.safe_hangup()
        for _ in range(25):  # let BYEs and the un-REGISTER go out
            self.ep.libHandleEvents(20)
        try:
            self.account.shutdown()
        except Exception:
            pass
        if self.tts is not None:
            self.runner.submit(self.tts.aclose())
        self.runner.stop()
        # Drop our Call objects while pjsua is still alive: a pj.Call deleted after libDestroy aborts the process.
        self.calls.clear()
        self._graveyard.clear()
        gc.collect()
        self.ep.libDestroy()
