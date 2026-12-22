"""One phone call: caller audio -> STT -> safety check / Claude -> TTS -> caller.

The session doesn't know about SIP. It talks to the phone side through two small
interfaces (AudioSink, CallControl), so the same code runs under the SIP agent,
the text simulator, and tests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import wave
import hashlib
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import AsyncIterator, Protocol

import anthropic

from .alerts import GoogleChatAlerts
from .clef import ClefChecker, ClefVerdict, is_closing_line
from .callerid import CallerId, caller_id_from_number, identity_changed
from .config import Settings
from .llm import ConversationEngine
from .pims import Communication, PimsClient
from .pims.base import normalize_phone
from .safety import RedFlagDetector
from .script import Script, _parse_hours
from .sip.handoff import desk_display, introduction
from .live import RECORDING, RINGING, TALKING, TRANSFERRED, LiveCalls
from .speech import SAMPLE_RATE, SpeechToText, TextToSpeech
from .tools import CallState, ToolExecutor, describe_clients

log = logging.getLogger(__name__)



class AudioSink(Protocol):
    def write(self, pcm: bytes) -> None: ...

    def clear(self) -> None: ...

    def pending_ms(self) -> float: ...


class CallControl(Protocol):
    async def transfer(self, target: str, announce: bytes = b"", display: str = "", number: str = "") -> bool: ...

    async def hangup(self) -> None: ...


class CallSession:
    def __init__(
        self,
        *,
        settings: Settings,
        script: Script,
        pims: PimsClient,
        llm_client: anthropic.AsyncAnthropic,
        stt: SpeechToText,
        tts: TextToSpeech,
        sink: AudioSink,
        control: CallControl,
        caller_number: str = "",
        transfer_target: str = "",
        barge_in: bool = True,
        caller_id: CallerId | None = None,
        call_ref: str = "",
        live: LiveCalls | None = None,
    ):
        self.settings = settings
        self.live = live  # the portal's Live page (None in simulate and tests)
        self._transfer_attempts = 0
        self.call_ref = call_ref  # SIP Call-ID, to match this record with the PBX's call records
        self.script = script
        self.pims = pims
        self.stt = stt
        self.tts = tts
        self.sink = sink
        self.control = control
        self.transfer_target = transfer_target
        self.barge_in = barge_in
        min_digits = settings.sip.min_external_digits if settings.sip else 10
        self.caller_id = caller_id or caller_id_from_number(caller_number, min_digits)
        self.state = CallState(caller_number=self.caller_id.number, caller_internal=self.caller_id.internal)
        self._record_caller_id("call start", self.caller_id)
        self.engine = ConversationEngine(llm_client, settings.llm, script, ToolExecutor(pims, self.state, script))
        self.detector = RedFlagDetector(script.red_flags)
        self.clef = ClefChecker(settings.clef, script) if ClefChecker.usable(settings.clef) else None
        self._clef_started = 0.0
        self.alerts = GoogleChatAlerts(settings.alerts, script, settings.web.public_url)
        self._utterances: asyncio.Queue[str | CallerId | KeyedEntry | OperatorRequest | VoiceMessageDone] = asyncio.Queue()  # words, identity, keys
        self._pending_note: str | None = None
        self._digits = ""  # keypad digits collected so far
        self._digit_timer: asyncio.TimerHandle | None = None
        self._speaking = False
        self._protected = False  # the current line can't be interrupted (emergency lines, read-backs)
        self._degraded = False  # the assistant can't continue (service down or it declined): fixed lines only
        self._interrupted = False
        self._worker: asyncio.Task | None = None
        self._finished = asyncio.Event()
        self._idle = asyncio.Event()  # set while waiting for the caller (used by tests and the consistency check)
        self._finishing = False
        self.outcome = ""
        self._handing_off = False
        self._remote_gone = False
        self.playback_settle_s = 0.3  # time for the last audio frames to reach the caller
        # Voice message (voicemail-style) recording
        self._dictating = False
        self._dict_parts: list[str] = []
        self._dict_started = 0.0
        self._dict_at_s = 0.0
        self._dict_timer: asyncio.TimerHandle | None = None
        self._dict_limit: asyncio.TimerHandle | None = None
        # Silence and call length
        self._last_heard = 0.0  # loop time the caller last started talking
        self._wrap_up_sent = False

    # ---- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        self.stt.on_utterance = self._on_utterance
        self.stt.on_speech_started = self._on_speech_started
        await self.stt.start()

        matches = await self._lookup_caller()
        greeting = self._greeting()
        self.engine.seed(self._call_context(matches), greeting)
        self._worker = asyncio.create_task(self._turn_loop(), name="turns")
        await self._speak_text(greeting)

    def feed_audio(self, pcm: bytes) -> None:
        self.stt.feed(pcm)
        if self._dictating and self.script.messages.record_audio:
            self.state.voice_audio.extend(pcm)

    async def caller_identified(self, new: CallerId) -> None:
        """The PBX sent a new caller identity mid-call (usually: an attended transfer just completed)."""
        self._record_caller_id("mid-call update", new)
        if self._finishing or not identity_changed(self.caller_id, new):
            return
        log.info("caller ID changed: %s -> %s", self.caller_id.describe(), new.describe())
        self.state.add_action("caller_id_change", old=self.caller_id.number, new=new.number, source=new.source)
        if new.external and not self.caller_id.external and self._speaking:
            # Staff handed the call over: whatever we were saying was meant for them.
            self._interrupted = True
            self.sink.clear()
        self._idle.clear()
        await self._utterances.put(new)

    async def caller_hung_up(self) -> None:
        self._remote_gone = True
        if self._handing_off:
            return  # the PBX drops our leg when a transfer succeeds; the transfer path finishes up
        if not self.outcome:
            self.outcome = "caller hung up"
        await self.finish()

    async def wait_idle(self) -> None:
        """Wait until the agent has finished its turn and is listening (or the call has ended)."""
        await asyncio.sleep(0)  # let a just-queued utterance reach the turn loop
        idle = asyncio.ensure_future(self._idle.wait())
        done = asyncio.ensure_future(self._finished.wait())
        try:
            await asyncio.wait({idle, done}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            idle.cancel()
            done.cancel()

    async def wait_finished(self) -> None:
        await self._finished.wait()

    async def finish(self) -> None:
        if self._finishing:
            return
        self._finishing = True
        if self._digit_timer:
            self._digit_timer.cancel()
        if self._worker and self._worker is not asyncio.current_task():
            self._worker.cancel()
        try:
            await self.stt.close()  # may deliver the caller's last words
        except Exception:
            log.exception("closing STT")
        if self._dictating:
            self._end_voice_message("caller hung up")
        if self.clef:
            try:
                await self.clef.aclose()
            except Exception:
                log.exception("closing the Clef client")
        await self._write_records()
        self._finished.set()

    # ---- keypad (DTMF) -----------------------------------------------------

    def feed_dtmf(self, digit: str) -> None:
        """A key the caller pressed. Collects a number; '#' ends it, '*' starts over. The operator key (0) pressed
        on its own, not inside a number, asks for a person."""
        kp = self.script.keypad
        operator = bool(kp.operator_key) and digit == kp.operator_key and not self._digits
        if self._finishing or not (kp.enabled or operator):
            return
        log.debug("keypad: %s", digit)
        if self._dictating:
            if digit == "#":
                self._end_voice_message("caller pressed #")
            return  # other keys are ignored while the caller is leaving a message
        if self.barge_in and self._speaking and not self._protected:
            self._interrupted = True  # a key press means the caller is answering; stop talking
            self.sink.clear()
        if operator:
            if self._digit_timer:
                self._digit_timer.cancel()
                self._digit_timer = None
            self._idle.clear()
            self._utterances.put_nowait(OperatorRequest())
            return
        if self._digit_timer:
            self._digit_timer.cancel()
            self._digit_timer = None
        if digit == "*":
            had, self._digits = self._digits, ""
            if had and kp.restart_say:
                asyncio.get_running_loop().create_task(self._speak_text(kp.restart_say))
            return
        if digit == "#":
            self._flush_digits()
            return
        if digit.isdigit():
            self._digits += digit
        full = len(self._digits) >= kp.max_digits or (len(self._digits) == 10 and not self._digits.startswith("1"))
        if full:
            self._flush_digits()
        else:
            self._digit_timer = asyncio.get_running_loop().call_later(kp.digit_timeout_s, self._flush_digits)

    def _flush_digits(self) -> None:
        self._digit_timer = None
        digits, self._digits = self._digits, ""
        if digits and not self._finishing:
            log.debug("caller keyed in %s", digits)
            self._idle.clear()
            self._utterances.put_nowait(KeyedEntry(digits))

    # ---- events from STT ---------------------------------------------------

    async def _on_utterance(self, text: str) -> None:
        log.debug("caller: %s", text)
        if self._dictating:
            self._voice_words(text)
            return
        self._idle.clear()
        await self._utterances.put(text)

    async def _on_speech_started(self) -> None:
        self._last_heard = asyncio.get_running_loop().time()
        if self.barge_in and self._speaking and not self._protected and self.sink.pending_ms() > 300:
            log.info("barge-in: caller started talking, stopping playback")
            self._interrupted = True
            self.sink.clear()

    # ---- conversation ------------------------------------------------------

    async def _turn_loop(self) -> None:
        while not self._finishing:
            if self._utterances.empty():
                self._idle.set()
            first = await self._next_item()
            if first is None:  # the caller went silent; the goodbye has been said
                await self._act_on_terminal()
                return
            batch = [first]
            self._idle.clear()
            while not self._utterances.empty():
                batch.append(self._utterances.get_nowait())
            try:
                for item in _merge_utterances(batch):
                    if isinstance(item, CallerId):
                        await self._apply_caller_id(item)
                    elif isinstance(item, KeyedEntry):
                        await self._handle_keyed(item.digits)
                    elif isinstance(item, OperatorRequest):
                        await self._handle_operator()
                    elif isinstance(item, VoiceMessageDone):
                        await self._handle_voice_message(item)
                    else:
                        await self._handle_turn(item)
            except asyncio.CancelledError:
                raise
            except anthropic.APIError as exc:
                log.error("Claude API error: %s", exc)
                await self._fallback("trouble")
            except Exception:
                log.exception("turn failed")
                await self._fallback("trouble")
            if self.state.model_refused:
                self.state.model_refused = False
                await self._fallback("cant_help")
            if not self.state.end and not self.state.transfer:
                await self._call_too_long()
            self._live()  # the caller may have been identified this turn
            if await self._act_on_terminal():
                return
            if self.state.listen_requested:
                await self._start_voice_message()

    async def _next_item(self):
        """The next thing from the caller. If they say nothing, ask once whether they're still there; if there's
        still nothing, say goodbye, set the call to end and return None."""
        lim = self.script.call_limits
        loop = asyncio.get_running_loop()
        asked = False
        while True:
            wait = lim.goodbye_after_s if asked else lim.reprompt_after_s
            wait += self.sink.pending_ms() / 1000  # count from when the caller has heard us out
            try:
                return await asyncio.wait_for(self._utterances.get(), timeout=wait)
            except TimeoutError:
                pass
            busy = (self._dictating or self._digits or self._finishing or self.sink.pending_ms() > 0
                    or loop.time() - self._last_heard < wait)  # still talking, keying, or leaving a message
            if busy:
                continue
            if not asked:
                asked = True
                self.state.add_action("silence", reprompted=True)
                await self._speak_text(self.script.say(lim.reprompt_say))
                continue
            self.state.add_action("silence", ended_call=True)
            await self._speak_text(self.script.say(lim.goodbye_say), protected=True)
            self.state.end = {"outcome": "caller stopped responding", "urgency": self.state.urgency,
                              "summary": "The caller stopped responding, so the call was ended."}
            return None

    async def _call_too_long(self) -> bool:
        """Past the wrap-up time the model is told to finish; past the limit the call ends with a fixed line."""
        lim = self.script.call_limits
        minutes = self.state.elapsed() / 60
        if minutes >= lim.max_call_min:
            self.state.add_action("call_limit", minutes=round(minutes, 1))
            await self._speak_text(self.script.say(lim.max_call_say), protected=True)
            self.state.end = {"outcome": "call time limit reached", "urgency": self.state.urgency,
                              "summary": "The call reached the time limit and was ended."}
            return True
        if minutes >= lim.wrap_up_after_min and not self._wrap_up_sent:
            self._wrap_up_sent = True
            self._pending_note = ("This call has gone on a long time. Wrap up now: take a message with what you have "
                                  "(or transfer if the clinic is open and they need staff), then end the call.")
        return False

    async def _fallback(self, kind: str) -> None:
        """The assistant can't go on. Open: fixed line, then transfer. Closed: fixed line, then a voice message
        recorded by code, then goodbye. If a transfer then fails, the caller still gets the voice message."""
        if self._finishing:
            return
        self._degraded = True
        fb = self.script.fallbacks
        open_now = self.script.is_open()
        lunch = open_now and self.script.at_lunch()
        self.state.add_action("fallback", reason=kind, clinic_open=open_now, lunch=lunch)
        if lunch:  # nobody takes ordinary transfers at lunch: a fixed line, then a voice message
            await self._speak_text(self.script.say(getattr(fb, f"{kind}_lunch")), protected=True)
            await self._start_voice_message()
        elif open_now:
            await self._speak_text(self.script.say(getattr(fb, f"{kind}_open")), protected=True)
            reason = "Assistant error" if kind == "trouble" else "Assistant could not handle the request"
            self.state.transfer = {"reason": reason, "urgency": self.state.urgency}
        else:
            await self._speak_text(self.script.say(getattr(fb, f"{kind}_closed")), protected=True)
            await self._start_voice_message()

    async def _handle_turn(self, text: str, heard: bool = False) -> None:
        if not heard:
            self.state.add_line("caller", text)
        hit = self.detector.check(text)
        if hit:
            log.warning("red flag %s matched %r", hit.flag_id, hit.matched_text)
            self.state.red_flags.append(hit.flag_id)
            self.state.add_action("red_flag", flag=hit.flag_id, matched=hit.matched_text)
            self.state.note_urgency("emergency")
            self._live()  # show it on the Live page before the emergency lines play
            await self._emergency(text)
            return
        note, self._pending_note = self._pending_note, None
        clef_wanted = heard is False and self.state.urgency != "emergency" and not is_closing_line(text)
        check = self._start_clef_check() if clef_wanted else None
        if check is None:
            await self._speak(self.engine.respond(text, note=note))
            return
        try:
            held = await self._speak_unless_clef(self.engine.respond(text, note=note), check)
        except BaseException:
            check.cancel()
            raise
        if held:  # flagged before Claude said anything: the reply is dropped, the emergency line goes instead
            await self._clef_emergency(text, held, replied=False)
            return
        if self.state.transfer and self.state.transfer.get("urgency") == "emergency":
            check.cancel()
            return
        if check.done() and (check.cancelled() or check.exception()):
            return  # already logged while the reply was held
        verdict = await self._clef_result(check, final=True)
        if verdict:  # every vote is kept in the call record, so false alarms and near misses can be reviewed
            self.state.add_action("clef_check", p_emergency=round(verdict.p_emergency, 3), urgency=verdict.urgency,
                                  ms=round(verdict.ms), flagged=self._clef_flags(verdict))
        if verdict and self._clef_flags(verdict):  # flagged after the reply started: emergency line next
            self.state.end = None
            await self._clef_emergency(text, verdict, replied=True)

    # ---- second emergency check (Clef on Cloudflare) -----------------------

    def _start_clef_check(self) -> asyncio.Task | None:
        if not self.clef:
            return None
        self._clef_started = asyncio.get_running_loop().time()
        return asyncio.create_task(self.clef.check(list(self.state.transcript)), name="clef")

    def _clef_flags(self, v: ClefVerdict) -> bool:
        c = self.settings.clef
        return v.is_emergency(c.threshold, c.use_urgency_choice, c.threshold_when_urgency_disagrees,
                              c.threshold_when_urgency_routine)

    async def _clef_result(self, task: asyncio.Task, final: bool) -> ClefVerdict | None:
        """The check's verdict, waiting until hold_reply_ms (final=False: then it's left running) or timeout_s
        (final=True: then it's dropped) after the check started. None if it isn't there by then or failed."""
        c = self.settings.clef
        limit = c.timeout_s if final else c.hold_reply_ms / 1000
        wait_s = max(0.0, self._clef_started + limit - asyncio.get_running_loop().time())
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=wait_s)
        except TimeoutError:
            if final:
                task.cancel()
                self.state.add_action("clef_check", error="timeout")
            return None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Clef check failed: %s", exc)
            self.state.add_action("clef_check", error=str(exc)[:200])
            return None

    async def _speak_unless_clef(self, pieces: AsyncIterator[str], check: asyncio.Task) -> ClefVerdict | None:
        """Speak Claude's reply, but before its first sentence wait (briefly) for the check. Returns the verdict if
        it flagged an emergency in time, in which case nothing of the reply was spoken."""
        hit: ClefVerdict | None = None

        async def guarded() -> AsyncIterator[str]:
            nonlocal hit
            first = True
            try:
                async for piece in pieces:
                    if first:
                        first = False
                        v = await self._clef_result(check, final=False)
                        if v and self._clef_flags(v):
                            hit = v
                            return
                    yield piece
            finally:
                await pieces.aclose()

        await self._speak(guarded())
        return hit

    async def _clef_emergency(self, caller_text: str, v: ClefVerdict, replied: bool) -> None:
        log.warning("Clef flagged an emergency (p=%.2f, urgency=%s, %.0f ms)", v.p_emergency, v.urgency, v.ms)
        self.state.red_flags.append("clef")
        self._live()
        self.state.add_action("red_flag", flag="clef", p_emergency=round(v.p_emergency, 3), urgency=v.urgency,
                              ms=round(v.ms), after_reply=replied)
        self.state.note_urgency("emergency")
        await self._emergency(caller_text, in_history=True)

    # ---- voice messages (voicemail replacement) ----------------------------

    async def _start_voice_message(self) -> None:
        self.state.listen_requested = False
        m = self.script.messages
        loop = asyncio.get_running_loop()
        self._dictating = True  # before the prompt, so words spoken over it are kept
        self._dict_parts = []
        self._dict_started = loop.time()
        self._dict_at_s = self.state.elapsed()
        self._dict_limit = loop.call_later(m.max_seconds, self._end_voice_message, "time limit reached")
        self.state.add_action("voice_message_started")
        self._live(RECORDING)
        await self._speak_text(m.start_say)
        await self._wait_playback()
        if self._dictating and self._dict_timer is None:  # they haven't started talking over the prompt
            self._arm_voice_timer(m.no_speech_s, "caller said nothing")

    def _arm_voice_timer(self, delay: float, reason: str) -> None:
        if self._dict_timer:
            self._dict_timer.cancel()
        self._dict_timer = asyncio.get_running_loop().call_later(delay, self._end_voice_message, reason)

    def _voice_words(self, text: str) -> None:
        self.state.add_line("caller", text)
        if self.detector.check(text):
            self._dict_parts.append(text)
            self._end_voice_message("emergency words")  # handled right away, not left in a mailbox
            return
        words, done = self.script.messages.strip_end_phrase(text)
        if words:
            self._dict_parts.append(words)
        if done:
            self._end_voice_message("caller said they were done")
        else:
            self._arm_voice_timer(self.script.messages.end_silence_s, "caller paused")

    def _end_voice_message(self, reason: str) -> None:
        if not self._dictating:
            return
        self._dictating = False
        for t in (self._dict_timer, self._dict_limit):
            if t:
                t.cancel()
        self._dict_timer = self._dict_limit = None
        text = " ".join(self._dict_parts).strip()
        seconds = round(asyncio.get_running_loop().time() - self._dict_started, 1)
        vm = self.state.voice_message
        if vm:  # the caller added to a message they already left
            vm["text"] = f"{vm['text']} {text}".strip()
            vm["duration_s"] = round(vm["duration_s"] + seconds, 1)
            vm["ended_by"] = reason
        elif text or self.state.voice_audio:
            self.state.voice_message = {"text": text, "duration_s": seconds, "ended_by": reason, "at_s": self._dict_at_s}
        self.state.add_action("voice_message", ended_by=reason, seconds=seconds, words=len(text.split()))
        log.info("voice message ended (%s): %d words, %.0f s", reason, len(text.split()), seconds)
        if not self._finishing:
            self._idle.clear()
            self._utterances.put_nowait(VoiceMessageDone(text, reason))

    async def _handle_voice_message(self, done: "VoiceMessageDone") -> None:
        self._live(TALKING)
        if self.detector.check(done.text):
            # Emergencies are handled now, not left in a mailbox; the words stay in the transcript.
            self.state.voice_message, self.state.voice_audio = None, bytearray()
            await self._handle_turn(done.text, heard=True)  # emergency path, same as if they'd said it to us
            return
        if self._degraded:  # no assistant: file the message as it is and end the call
            fb, s = self.script.fallbacks, self.state
            if s.voice_message:
                ToolExecutor(self.pims, s, self.script).attach_voice_message({
                    "topic": "Voice message", "mailbox": self.script.messages.default_id(),
                    "message": s.voice_message["text"], "urgency": s.urgency, "callback_number": s.callback_number,
                    "callback_confirmed": False, "taken_without_assistant": True,
                })
                await self._speak_text(self.script.say(fb.message_saved), protected=True)
                outcome = "message taken (assistant unavailable)"
            else:
                await self._speak_text(self.script.say(fb.no_message), protected=True)
                outcome = "no message left (assistant unavailable)"
            s.end = {"outcome": outcome, "urgency": s.urgency,
                     "summary": f"The assistant was unavailable; {outcome.split(' (')[0]}."}
            return
        if done.text:
            said = f'[Voice message finished ({done.reason}). The caller said: "{done.text}"]'
        else:
            said = f"[Voice message finished ({done.reason}). The caller didn't say anything.]"
        await self._speak(self.engine.respond(said))

    def _save_unattached_messages(self) -> None:
        """Before the records are written: keep a voice message the caller left without finishing, and
        (if set) what a caller said before hanging up without leaving any message or request."""
        s, m = self.state, self.script.messages
        if s.voice_message:
            ex = ToolExecutor(self.pims, s, self.script)
            ex.attach_voice_message({
                "topic": "Voice message", "mailbox": m.default_id(), "message": s.voice_message["text"],
                "urgency": s.urgency, "callback_number": s.callback_number, "callback_confirmed": False,
                "saved_on_hangup": True,
            })
        transferred = self.outcome.startswith("transferred")
        if m.unfinished_calls and not s.requests and not transferred and not s.end:
            words = " ".join(t for who, t in s.transcript if who == "caller").strip()
            if len(words.split()) >= m.unfinished_min_words:
                s.requests.append({
                    "type": "unfinished", "topic": "Call ended before a message was taken", "mailbox": m.default_id(),
                    "message": words, "urgency": s.urgency, "callback_number": s.callback_number,
                })

    async def _handle_keyed(self, digits: str) -> None:
        text = f"[caller keyed in: {digits}]"
        kp = self.script.keypad
        if not kp.confirm:
            await self._handle_turn(text)
            return
        # Read it back straight away (no model round trip); Claude handles the caller's yes or no.
        self.state.add_line("caller", text)
        self.state.add_action("keypad", digits=digits)
        line, complete = kp.readback(digits)
        if complete:
            self.state.read_back.add(normalize_phone(digits))
        self._add_context(text)
        self.engine.messages.append({"role": "assistant", "content": line})
        await self._speak_text(line, protected=True)

    async def _handle_operator(self) -> None:
        """The caller pressed the operator key. Open (not lunch): a fixed line, then straight to the front desk,
        with no model round trip. Lunch or closed: the same rules as a spoken request for a person, so the model
        gets the request and transfer_to_staff says what to tell them."""
        if self.state.transfer or self.state.end:
            return
        kp = self.script.keypad
        text = f"[caller pressed {kp.operator_key} to reach a person]"
        open_now = self.script.is_open()
        lunch = open_now and self.script.at_lunch()
        self.state.add_action("operator_key", clinic_open=open_now, lunch=lunch)
        if not open_now or lunch or not self.transfer_target:
            await self._handle_turn(text)
            return
        self.state.add_line("caller", text)
        line = self.script.say(kp.operator_say)
        self._add_context(text)
        self.engine.messages.append({"role": "assistant", "content": line})
        await self._speak_text(line, protected=True)
        self.state.transfer = {"reason": f"Caller pressed {kp.operator_key} to reach a person",
                               "urgency": self.state.urgency}

    # ---- caller identity ---------------------------------------------------

    def _record_caller_id(self, event: str, cid: CallerId) -> None:
        self.state.caller_id_events.append(
            {"event": event, "at": datetime.now(timezone.utc).isoformat(), **cid.as_dict()}
        )

    async def _lookup_caller(self) -> list:
        """Look the caller up by caller ID. Internal extensions are never looked up."""
        self.state.client, self.state.candidates = None, []
        if not self.caller_id.external:
            return []
        try:
            matches = await self.pims.find_clients_by_phone(self.caller_id.number)
        except Exception:
            log.exception("PIMS lookup failed")
            matches = []
        if len(matches) == 1:
            self.state.client = matches[0]
            self.state.identified_by = "caller ID"
        else:
            self.state.candidates = matches
        return matches

    def _greeting(self) -> str:
        g = self.script.greeting
        open_now = self.script.is_open() and not self.script.at_lunch()
        option = " " + g.person_option.strip() if open_now and g.person_option.strip() else ""
        return self.script.fill(
            g.known_caller if self.state.client else g.unknown_caller,
            client_first_name=self.state.client.first_name if self.state.client else "",
            person_option=option,
        )

    async def _apply_caller_id(self, new: CallerId) -> None:
        old = self.caller_id
        if not identity_changed(old, new):
            return
        new_party = new.external and not old.external
        if not new.external and old.external:
            # A known caller turning into an extension (e.g. a staff member picked up): keep the caller's number.
            self.state.add_line("system", f"PBX reported caller ID {new.describe()}; kept {old.number}")
            return
        self.caller_id = new
        self.state.caller_number, self.state.caller_internal = new.number, new.internal
        matches = await self._lookup_caller()
        records = describe_clients(matches) if matches else "No client on file matches this caller ID."
        self.state.add_line("system", f"caller ID changed from {old.describe()} to {new.describe()}")
        if not new_party:
            self._pending_note = (
                f"The phone system updated the caller ID to {new.describe()}. Records: {records}"
            )
            return
        greeting = self._greeting()
        who = f"staff extension {old.number}" if old.number else "a staff member"
        self._add_context(
            "[Phone system update. This is not the caller speaking.]\n"
            f"The call has just been transferred to you by {who}. You are now talking with a different person.\n"
            f"Caller ID: {new.describe()}\n"
            f"Records: {records}\n"
            "Anything said before this point was with the staff member; use it only as background "
            "(they may have told you the caller's name or reason for calling). Requests already recorded still stand.\n"
            "The greeting that follows has already been spoken to the new caller."
        )
        self.engine.messages.append({"role": "assistant", "content": greeting})
        await self._speak_text(greeting)

    def _add_context(self, text: str) -> None:
        msgs = self.engine.messages
        if msgs and msgs[-1]["role"] == "user":
            content = msgs[-1]["content"]
            if isinstance(content, str):
                msgs[-1]["content"] = content + "\n\n" + text
            else:
                msgs[-1]["content"] = [*content, {"type": "text", "text": text}]
        else:
            msgs.append({"role": "user", "content": text})

    async def _emergency(self, caller_text: str, in_history: bool = False) -> None:
        er = self.script.emergency_response
        open_now = self.script.is_open()
        action = er.action_when_open if open_now else er.action_when_closed
        line = self.script.say(er.say_when_open if open_now else er.say_when_closed)
        self.state.add_action("emergency_response", clinic_open=open_now, action=action)
        # Keep the model's history consistent with what was said, in case the call continues.
        msgs = self.engine.messages
        if not in_history:
            msgs.append({"role": "user", "content": caller_text})
        elif msgs and msgs[-1]["role"] == "assistant":  # Claude had already answered: explain the switch
            msgs.append({"role": "user", "content": "[Clinic system note, not the caller: the automatic emergency "
                                                    "check flagged what the caller said, so the emergency line was spoken.]"})
        msgs.append({"role": "assistant", "content": line})
        await self._speak_text(line, protected=True)
        if action == "transfer":
            self.state.transfer = {"reason": f"Possible emergency ({caller_text[:120]})", "urgency": "emergency"}

    async def _handoff_details(self) -> dict:
        """For an attended transfer: what the desk phone shows while it rings, and the line staff hear when they
        answer (synthesized now, so there's no pause once they pick up). Empty when turned off or on failure."""
        sip = self.settings.sip
        if sip is None or sip.transfer_mode != "attended" or not sip.transfer_announce:
            return {}
        c = self.state.client
        name = f"{c.first_name} {c.last_name}".strip() if c else ""
        urgency = self.state.transfer.get("urgency") or self.state.urgency
        agent = self.script.clinic.agent_name
        details = {"display": desk_display(agent, name, self.state.caller_number, urgency),
                   "number": self.state.caller_number}
        text = introduction(agent, name, urgency, self.state.transfer.get("reason", ""))
        try:
            pcm = bytearray()
            async for chunk in self.tts.synthesize(self.script.for_voice(text)):
                pcm += chunk
            details["announce"] = bytes(pcm)
        except Exception:
            log.exception("could not prepare the transfer introduction; transferring without it")
        self.state.add_action("transfer_introduction", text=text, display=details["display"])
        return details

    def _live(self, status: str | None = None) -> None:
        """Tell the Live page what this call is doing now (and who the caller is, once known)."""
        if self.live is None or not self.call_ref:
            return
        c = self.state.client
        self.live.update(self.call_ref, status=status, transfer_attempts=self._transfer_attempts,
                         urgency=self.state.urgency, red_flags=len(self.state.red_flags),
                         caller_number=self.state.caller_number or None,
                         client_name=f"{c.first_name} {c.last_name}".strip() if c else None)

    async def _act_on_terminal(self) -> bool:
        """Carry out a transfer or hang-up the model (or safety net) requested. True if the call is over."""
        if self.state.transfer:
            await self._wait_playback()
            ok = False
            if self.transfer_target:
                self._handing_off = True
                self._transfer_attempts += 1
                self._live(RINGING)
                try:
                    ok = await self.control.transfer(self.transfer_target, **(await self._handoff_details()))
                except Exception:
                    log.exception("transfer failed")
                finally:
                    self._handing_off = False
            self.state.add_action("transfer", target=self.transfer_target, ok=ok,
                                  reason=self.state.transfer.get("reason", ""), urgency=self.state.transfer.get("urgency", ""))
            self._live(TRANSFERRED if ok else TALKING)
            if ok:
                self.outcome = f"transferred to staff: {self.state.transfer.get('reason', '')}"
                await self.finish()
                return True
            if self._remote_gone:
                self.outcome = "caller hung up during transfer"
                await self.finish()
                return True
            urgency = self.state.transfer.get("urgency")
            self.state.transfer = None
            self.state.transfer_failed = True
            fb = self.script.fallbacks
            lunch = self.script.at_lunch()
            if self._degraded:
                log.warning("transfer did not go through and the assistant is unavailable; taking a voice message")
                line = fb.nobody_available_lunch if lunch else fb.nobody_available
                await self._speak_text(self.script.say(line), protected=True)
                await self._start_voice_message()
                return False
            if urgency == "emergency" and lunch:
                # The clinic doesn't send callers to an emergency hospital at lunch: an urgent message instead.
                log.warning("emergency transfer did not go through at lunch; taking an urgent message")
                line = self.script.say(self.script.emergency_response.say_when_transfer_fails_lunch)
                await self._speak_text(line, protected=True)
                self._pending_note = (f"The emergency transfer did not go through, and the team is on their lunch "
                                      f"break. The caller has already been told: \"{line}\" Take the urgent message "
                                      "now with take_message: urgency emergency, mailbox medical, what is happening "
                                      "in the caller's words, the cat's name and a confirmed callback number. Do "
                                      "not tell them to go to an emergency hospital or give the emergency website "
                                      "(the clinic's rule at lunch). Then end the call.")
                return False
            if urgency == "emergency":
                # Fixed words, not the model's: where to go and the number, read twice.
                log.warning("emergency transfer did not go through; giving the emergency referral")
                line = self.script.say(self.script.emergency_response.say_when_transfer_fails)
                await self._speak_text(line, protected=True)
                # On a live run the model then repeated the referral and never ended the call, so the note says
                # exactly when to end it.
                self._pending_note = (f"The emergency transfer did not go through. The caller has already been "
                                      f"told: \"{line}\" Don't repeat it unless they ask. If they say they're "
                                      "going, or have nothing else, say a one-line goodbye (\"Please go now. I hope "
                                      "your cat is okay.\") and call end_call with urgency emergency in this same turn. "
                                      "Otherwise help with anything else briefly; don't keep them on the line.")
                return False
            log.warning("transfer did not go through; continuing with the assistant")
            try:
                await self._speak(
                    self.engine.respond(
                        None,
                        note=("Nobody at the front desk answered the transfer, so the caller is still with you. "
                              "Tell them briefly that the team didn't pick up, then offer two choices: leave a "
                              "message for a callback, or try the team again. If they want to try again, say the "
                              "transfer sentence and call transfer_to_staff again (as many times as they ask). If "
                              "they'd rather leave a message, take it with the request details."
                              if self.state.transfer_failed and self._transfer_attempts == 1 else
                              f"The team still didn't answer (tried {self._transfer_attempts} times). Tell the "
                              "caller, and again offer to take a message or to try once more."),
                    )
                )
            except Exception:
                log.exception("assistant unavailable after a failed transfer")
                self._degraded = True
                await self._speak_text(self.script.say(fb.nobody_available), protected=True)
                await self._start_voice_message()
                return False
            return await self._act_on_terminal() if (self.state.end or self.state.transfer) else False
        if self.state.end:
            await self._wait_playback()
            self.outcome = self.state.end.get("outcome", "completed")
            try:
                await self.control.hangup()
            finally:
                await self.finish()
            return True
        return False

    # ---- speech output -----------------------------------------------------

    async def _speak_text(self, text: str, protected: bool = False) -> None:
        async def one() -> AsyncIterator[str]:
            yield text

        await self._speak(one(), protected=protected)

    async def _speak(self, pieces: AsyncIterator[str], protected: bool = False) -> None:
        self._interrupted = False
        self._speaking = True
        self._protected = protected
        said: list[str] = []
        try:
            async for piece in pieces:
                if self._interrupted:
                    continue  # let the model finish its turn, but stop talking
                said.append(piece)
                async for pcm in self.tts.synthesize(self.script.for_voice(piece)):
                    if self._interrupted:
                        break
                    self.sink.write(pcm)
        finally:
            if said:
                text = " ".join(said) + (" [interrupted]" if self._interrupted else "")
                self.state.add_line("agent", text)
                log.debug("agent: %s", text)
            asyncio.get_running_loop().call_later(0.0, self._mark_idle)

    def _mark_idle(self) -> None:
        self._speaking = self.sink.pending_ms() > 0

    async def _wait_playback(self, timeout_s: float = 30.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while self.sink.pending_ms() > 0 and loop.time() < deadline:
            await asyncio.sleep(0.05)
        await asyncio.sleep(self.playback_settle_s)

    # ---- context and records -----------------------------------------------

    def _call_context(self, matches) -> str:
        now = self.script.now()
        open_now = self.script.is_open(now)
        hours_today = self.script.clinic.hours.get(now.strftime("%A").lower(), "Closed")
        holiday = self.script.holiday(now)
        status = f"open (today's hours {hours_today})" if open_now else f"closed (today's hours: {hours_today})"
        if _parse_hours(hours_today) is None:
            status = "closed today"
        if holiday is not None:
            status = f"closed all day today for {holiday.name or 'a holiday'}"
        elif open_now and self.script.at_lunch(now):
            m = self.script.messages
            status = (f"open, but the team is on their lunch break until "
                      f"{self.script.fill('{lunch_end}')}. Only emergencies are transferred now. For anything "
                      "else (same-day problems, asking for a person), take a message and say the team will call "
                      f"back \"{self.script.fill(m.callback_at_lunch)}\". Never tell the caller to go to an emergency "
                      "hospital during lunch")
        if not open_now:
            status += ". Nobody is there to take a transfer; offer to take a message instead"
        records = describe_clients(matches) if matches else "No client on file matches this caller ID."
        return (
            "[Call context from the clinic system. This is not the caller speaking.]\n"
            f"Current time: {now.strftime('%A, %B %-d, %Y, %-I:%M %p')}\n"
            f"Clinic status: {status}\n"
            + ("" if open_now else f"The clinic next opens: {self.script.next_open_phrase(now)}\n")
            + f"Caller ID: {self.caller_id.describe()}\n"
            f"Records: {records}\n"
            f"{self._caller_id_guidance()}"
            "The greeting that follows has already been spoken to the caller."
        )

    def _caller_id_guidance(self) -> str:
        if self.caller_id.internal:
            return (
                "Note: this caller ID is an internal extension, so a staff member transferred the call (or is "
                "calling themselves). It says nothing about the caller. Ask for the phone number on their account "
                "(they can say it or key it in) and use lookup_client, and ask for a callback number before taking a "
                "message.\n"
            )
        if not self.caller_id.number:
            return "Note: the caller ID is withheld. Ask for the phone number on their account and use lookup_client.\n"
        return ""

    async def _write_records(self) -> None:
        self._save_unattached_messages()
        s = self.state
        end = s.end or {}
        summary = end.get("summary") or self._fallback_summary()
        patient_ids = list(dict.fromkeys(r.get("patient_id") for r in s.requests if r.get("patient_id")))
        comm = Communication(
            agent_name=self.script.clinic.agent_name,
            client_id=s.client.id if s.client else None,
            patient_ids=patient_ids,
            caller_number=s.caller_number,
            started_at=s.started_at,
            ended_at=datetime.now(timezone.utc),
            summary=summary,
            urgency=end.get("urgency", s.urgency),
            reason=end.get("flow", ""),
            outcome=self.outcome,
            transcript=s.transcript_text(),
            requests=s.requests,
        )
        record_id = ""
        try:
            record_id = await self.pims.log_communication(comm)
        except Exception:
            log.exception("could not log the communication to the PIMS")

        log_dir = self.settings.resolve(self.settings.call_log_dir)
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            # A short tag from the SIP Call-ID keeps two calls in the same second (or from the same number) apart.
            tag = hashlib.sha256((self.call_ref or os.urandom(8).hex()).encode()).hexdigest()[:6]
            stem = f"{s.started_at.strftime('%Y%m%dT%H%M%S')}_{s.caller_number or 'unknown'}_{tag}"
            name = f"{stem}.json"
            requests = [dict(r) for r in s.requests]
            for i, pcm in s.message_audio.items():
                audio_name = f"{stem}_msg{i + 1}.wav"
                _write_wav(Path(log_dir) / audio_name, pcm)
                requests[i]["audio"] = audio_name
            payload = {
                **json.loads(comm.model_dump_json()),
                "pims_record_id": record_id,
                "red_flags": s.red_flags,
                "answers": end.get("answers", []),
                "call_ref": self.call_ref,
                "duration_s": round((comm.ended_at - comm.started_at).total_seconds(), 1),
                "client": {"id": s.client.id, "name": f"{s.client.first_name} {s.client.last_name}",
                           "identified_by": s.identified_by} if s.client else None,
                "pets": [{"id": p.id, "name": p.name, "species": p.species} for p in (s.client.patients if s.client else [])],
                "transfer": s.transfer,
                "actions": s.actions,
                "transcript_lines": [
                    {"at_s": at, "speaker": who, "text": text}
                    for (who, text), at in zip(s.transcript, s.transcript_at)
                ],
                "caller_id": self.state.caller_id_events,
                "requests": requests,
                "llm_usage": self.engine.usage,
            }
            (Path(log_dir) / name).write_text(json.dumps(payload, indent=2))
        except Exception:
            log.exception("could not write the call log")
            return
        try:
            started_local = s.started_at.astimezone(ZoneInfo(self.script.clinic.timezone))
            sent = await self.alerts.call_finished(payload, stem, self.script.is_open(started_local))
            if sent:
                payload["alerts"] = sent
                (Path(log_dir) / name).write_text(json.dumps(payload, indent=2))
        except Exception:
            log.exception("could not send alerts")

    def _fallback_summary(self) -> str:
        if self.state.transfer or self.outcome.startswith("transferred"):
            return f"Call transferred to staff. {self.outcome}"
        last = " / ".join(t for who, t in self.state.transcript[-4:] if who == "caller")
        return f"Call ended before the assistant finished ({self.outcome or 'no outcome'}). Last caller words: {last}"


def _write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)


@dataclass
class VoiceMessageDone:
    """The caller finished leaving a voice message."""

    text: str
    reason: str


@dataclass
class KeyedEntry:
    """A number the caller entered on the keypad."""

    digits: str


@dataclass
class OperatorRequest:
    """The caller pressed the operator key (0) to reach a person."""


def _merge_utterances(batch: list) -> list:
    """Join consecutive caller utterances that arrived while we were busy; keep identity updates in order."""
    out: list = []
    for item in batch:
        if isinstance(item, str) and out and isinstance(out[-1], str):
            out[-1] += " " + item
        else:
            out.append(item)
    return out
