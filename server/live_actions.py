"""Finalized GPT Live microphone turns for the authenticated iPhone action handlers."""
import asyncio
import logging
import secrets
import time
from array import array
from collections import deque

from aiohttp import ClientError, ClientConnectionError, ClientResponseError

from live_context import READS
from voice_actions import timezone


LOG = logging.getLogger('hermes.voice.requests')


class Recording:
    """One continuous 24 kHz mono turn. Never trim speech to fit the buffer."""
    def __init__(self):
        self.sequence = 0
        self.revision = 0
        self.turn_revision = 0
        self.reset()

    def reset(self):
        self.turn_revision += 1
        self.pcm = bytearray()
        self.quiet = 0
        self.quiet_turn = None
        self.voiced = 0
        self.invalid = False
        self.failure = None
        self.revision += 1

    def append(self, pcm, sequence):
        if type(sequence) is not int or sequence != self.sequence + 1:
            self.invalid = True
            self.failure = 'sequence_gap'
            self.revision += 1
        self.sequence = sequence if type(sequence) is int else 0
        if self.invalid:
            return
        samples = array('h', pcm)
        if sum(x*x for x in samples) > len(samples)*220**2:
            self.quiet = 0
            self.voiced += len(pcm)
            self.revision += 1
        else:
            self.quiet += len(pcm)
            if self.quiet >= 26400 and self.voiced >= 4800:
                self.quiet_turn = self.turn_revision
        self.pcm.extend(pcm)
        if not self.voiced:
            del self.pcm[:-24000]
        elif len(self.pcm) > 30*48000:
            self.invalid = True
            self.failure = 'too_long'
            self.revision += 1

    async def finish(self):
        for _ in range(40):
            if self.invalid:
                break
            if self.quiet >= 26400 and self.voiced >= 4800:
                return bytes(self.pcm), self.revision
            if self.quiet_turn == self.turn_revision:
                # A complete pause was observed while the upstream model was
                # deciding. Keep the entire recording, including later noise.
                # The sentinel prevents this capture authorizing any write.
                return bytes(self.pcm), None
            await asyncio.sleep(.05)
        self.failure = self.failure or ('too_short' if self.voiced < 4800 else 'no_quiet_end')
        raise ValueError('Incomplete microphone turn')


class LiveActions:
    def __init__(self, trial, zone, *, pipeline="jarvis"):
        self.pipeline = pipeline
        local = timezone(zone)
        if not local:
            raise ValueError('Missing device time zone')
        self.zone = local
        self.live_tool = None
        self.search = {}
        self.trial = trial
        self.sid = secrets.token_urlsafe(32)
        self.device_id = secrets.token_hex(24)
        self.recording = Recording()
        self.history = deque(maxlen=6)
        self.number = 0
        self.followup_until = 0
        self.active = None
        self.lights = trial.lights.ready
        with trial.db:
            # Standalone Live users may never open a regular Fish conversation
            # (which normally prunes expired sessions).
            for table in ('fish_runs', 'fish_deferred', 'fish_owner_turns', 'fish_navigation',
                          'fish_navigation_options'):
                trial.db.execute(f"DELETE FROM {table} WHERE session IN "
                                 "(SELECT id FROM fish_sessions WHERE native_id LIKE 'live-%' AND expires<?)",
                                 (time.time()-3600,))
            trial.db.execute("DELETE FROM fish_sessions WHERE native_id LIKE 'live-%' AND expires<?",
                             (time.time()-3600,))
            trial.db.execute(
                'INSERT INTO fish_sessions(id,native_id,fish_id,expires,navigation_version,'
                'weather_version,reminder_version,lights_version,timezone,final_only) '
                'VALUES(?,?,?,?,2,2,2,?,?,1)',
                (self.sid, 'live-'+self.sid, self.device_id, time.time()+1800,
                 2 if self.lights else 0, local.key))

    def invalidate(self):
        if self.active:
            with self.trial.db:
                self.trial.db.execute("UPDATE fish_navigation SET state='superseded' "
                                      "WHERE session=? AND digest=? AND state IN ('waiting','pending')",
                                      (self.sid, self.active))
            self.active = None

    def close(self):
        self.invalidate()
        self.recording.reset()
        with self.trial.db:
            self.trial.db.execute('UPDATE fish_sessions SET ended=1 WHERE id=?', (self.sid,))

    async def handle(self, device, finalize):
        """None means a conversational turn. Empty means the phone owns the response."""
        started = time.monotonic()
        self.superseded = False
        recording = self.recording
        try:
            pcm, revision = await recording.finish()
        except ValueError:
            LOG.info('live verification failed voice=%s stage=capture reason=%s voiced_ms=%d quiet_ms=%d',
                     self.pipeline, recording.failure, recording.voiced // 48, recording.quiet // 48)
            if recording.failure == 'no_quiet_end':
                return "I couldn't tell where you stopped speaking. Please repeat that and pause at the end."
            return "I couldn't verify the complete recording. Could you repeat that?"
        turn_revision = recording.turn_revision
        captured = time.monotonic()
        for attempt in range(2):
            try:
                text = await asyncio.wait_for(finalize(pcm), 8 - (time.monotonic() - captured))
                break
            except (ValueError, ClientError, asyncio.TimeoutError, KeyError, TypeError, OSError) as error:
                status = error.status if isinstance(error, ClientResponseError) else None
                transient = isinstance(error, ClientConnectionError) or status in (500, 502, 503, 504)
                retry = (attempt == 0 and transient and recording.revision == revision
                         and time.monotonic() - captured < 4)
                LOG.info('live verification failed voice=%s stage=transcription error=%s status=%s retry=%s',
                         self.pipeline, type(error).__name__, status, retry)
                if not retry:
                    return "I couldn't transcribe that reliably. Could you repeat it?"
        if recording.invalid or turn_revision != recording.turn_revision:
            self.superseded = True
            return ''
        transcribed = time.monotonic()
        digest = secrets.token_hex(32)
        self.number += 1
        if not self.trial.note_owner_turn(self.sid, digest, self.number, time.time()):
            return ''
        self.active = digest
        turn = {'role': 'user', 'content': text}
        verdict = await self.trial.navigation_turn(self.sid, digest, [*self.history, turn],
                                                   weather_enabled=True, reminder_enabled=True,
                                                   lights_enabled=self.lights, contextual=True)
        # The microphone stays open during the network round trip. A loud
        # frame alone cannot distinguish background noise from a correction.
        # Only finalized, read-only requests can tolerate that ambiguity.
        kind = verdict['intent']
        read_only = (kind == 'weather' or
                     (kind == 'none' and verdict.get('live_tool') in (*READS, 'analysis', None)))
        changed = (recording.invalid or turn_revision != recording.turn_revision or
                   (not read_only and revision != recording.revision))
        if revision != recording.revision or changed:
            LOG.info('live verification voice=%s kind=%s invalid=%s new_words_or_reset=%s energy_only_accepted=%s',
                     self.pipeline, kind, recording.invalid, turn_revision != recording.turn_revision,
                     read_only and not changed and self.active == digest)
        if self.active != digest or changed:
            self.superseded = changed
            self.invalidate()
            return ''
        self.history.append(turn)
        self.live_tool = verdict.get('live_tool')
        self.search = verdict.get('search', {})
        self.trial.report(self.sid, digest, {
            'pipeline': self.pipeline, 'path': self.live_tool or kind,
            'capture_ms': round((captured-started)*1000),
            'transcribe_ms': round((transcribed-captured)*1000),
            'final_ms': round((transcribed-started)*1000),
            'route_ms': round((time.monotonic()-transcribed)*1000)
        })
        if kind == 'none':
            self.followup_until = 0
            return None
        self.followup_until = time.monotonic() + 45
        if kind == 'clarify':
            return verdict['question']
        if kind == 'unavailable':
            return "I couldn't verify that request. Please try again."
        offer = self.trial.offered_phone_verdict(self.sid)
        if not offer or offer['id'] != digest or offer.get('owner_turn') != text:
            self.invalidate()
            return "I couldn't verify that request."
        await device.send_json({'type': 'action.final', 'id': digest, 'text': text})
        failure = await self.trial.navigation_delivery(self.sid, digest,
                                                       "I couldn't reach the phone for that request.")
        if failure or kind in ('directions', 'choice', 'cancel'):
            return failure
        deadline = time.monotonic() + (25 if kind == 'weather' else 10)
        while self.active == digest and time.monotonic() < deadline:
            result = self.trial.db.execute('SELECT status,response FROM fish_runs WHERE session=? AND digest=?',
                                           (self.sid, digest)).fetchone()
            if result and result[0] in ('done', 'failed'):
                with self.trial.db:
                    self.trial.db.execute('UPDATE fish_deferred SET claimed=1 WHERE session=? AND digest=?',
                                          (self.sid, digest))
                return result[1]
            await asyncio.sleep(.08)
        return "I couldn't confirm the result. Please check before trying again." if self.active == digest else ''
