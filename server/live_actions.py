"""Finalized GPT Live microphone turns for the authenticated iPhone action handlers."""
import asyncio
import secrets
import time
from array import array
from collections import deque

from aiohttp import ClientError

from voice_actions import timezone


class Recording:
    """One continuous 24 kHz mono turn. Never trim speech to fit the buffer."""
    def __init__(self):
        self.sequence = 0
        self.revision = 0
        self.reset()

    def reset(self):
        self.pcm = bytearray()
        self.quiet = 0
        self.voiced = 0
        self.invalid = False
        self.revision += 1

    def append(self, pcm, sequence):
        if type(sequence) is not int or sequence != self.sequence + 1:
            self.invalid = True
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
        self.pcm.extend(pcm)
        if not self.voiced:
            del self.pcm[:-24000]
        elif len(self.pcm) > 30*48000:
            self.invalid = True
            self.revision += 1

    async def finish(self):
        for _ in range(40):
            if self.invalid:
                break
            if self.quiet >= 26400 and self.voiced >= 4800:
                return bytes(self.pcm), self.revision
            await asyncio.sleep(.05)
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
            text = await asyncio.wait_for(finalize(pcm), 8)
        except (ValueError, ClientError, asyncio.TimeoutError, KeyError, TypeError):
            return "I couldn't verify the full request. Please say it again."
        if revision != recording.revision:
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
        if self.active != digest or revision != recording.revision:
            self.superseded = revision != recording.revision
            self.invalidate()
            return ''
        self.history.append(turn)
        kind = verdict['intent']
        self.live_tool = verdict.get('live_tool')
        self.search = verdict.get('search', {})
        self.trial.report(self.sid, digest, {
            'pipeline': self.pipeline, 'path': self.live_tool or kind,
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
