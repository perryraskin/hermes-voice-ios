"""Carry wrist microphone and speaker PCM through the selected Fish agent session."""
import asyncio
import base64
import json

from aiohttp import web, WSMsgType
from livekit import rtc


async def stream(request):
    trial = request.app['fish_trial']
    if not trial.ready:
        raise web.HTTPServiceUnavailable(text='Fish voice is unavailable')
    voice = request.query.get('voice_id')
    response = await trial.open_session(request, {'voice_id': voice})
    credentials = json.loads(response.body)
    ws = web.WebSocketResponse(max_msg_size=128 * 1024, heartbeat=20)
    room = rtc.Room()
    source = rtc.AudioSource(16000, 1)
    readers = set()

    async def playback(track):
        output = rtc.AudioStream(track, sample_rate=24000, num_channels=1, frame_size_ms=40)
        try:
            async for event in output:
                await ws.send_json({'type': 'pcm_audio', 'audio': base64.b64encode(event.frame.data).decode()})
        finally:
            await output.aclose()

    @room.on('track_subscribed')
    def subscribed(track, publication, participant):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            readers.add(asyncio.create_task(playback(track)))

    @room.on('disconnected')
    def disconnected(reason):
        if not ws.closed:
            readers.add(asyncio.create_task(ws.close()))

    try:
        await ws.prepare(request)
        await room.connect(credentials['livekit_url'], credentials['token'])
        track = rtc.LocalAudioTrack.create_audio_track('Wrist microphone', source)
        await room.local_participant.publish_track(track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
        await ws.send_json({'type': 'ready'})
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                break
            event = json.loads(message.data)
            if event.get('type') == 'audio':
                pcm = base64.b64decode(event['audio'], validate=True)
                if pcm and len(pcm) % 2 == 0:
                    await source.capture_frame(rtc.AudioFrame(pcm, 16000, 1, len(pcm) // 2))
    finally:
        try:
            await ws.close()
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            await room.disconnect()
            await source.aclose()
        finally:
            await trial.close_session(request, credentials['session_id'])
    return ws
