# Voice provider integration

Hermes owns reasoning and tools. Speech providers own speech recognition/output or the realtime audio session. The iPhone, CarPlay, CallKit and Live Activities share one `VoiceSession` regardless of provider.

## Current boundaries

- `Sources/VoiceProvider.swift`: provider IDs, display names, preference and capability selection. The persisted `fish_live3` ID is retained for compatibility; the user-facing name is Fish Audio.
- `Sources/FishVoiceTransport.swift`: native Fish/LiveKit session, microphone, transcript events and CallKit audio gating.
- `Sources/HermesApp.swift`: shared session state plus the current host WebSocket/PCM transport used by ElevenLabs. This transport has not yet been extracted into a generic adapter protocol.
- `server/fish_trial.py`: Fish session minting and scoped custom-LLM callback (filename retained for compatibility).
- `server/speech.py` and the `/v1/stream` route in `server/app.py`: ElevenLabs synthesis and realtime recognition.
- `/v1/capabilities`: `voice_providers` lists configured provider IDs. Readiness requires Hermes credentials and at least one provider. Legacy `fish_available` remains for older clients.

Provider readiness means configuration is present, not a successful provider health check. An explicitly advertised empty or unknown-only provider list must not start an unsupported transport. Older hosts without the list retain the previous capability behavior.

## Adding support

1. Add a stable ID and display name to `VoiceProvider`; choose an intentional fallback order. Never rename saved IDs to follow a model release.
2. Implement the provider transport and wire its selection into `VoiceSession.start`. Feed the existing state, transcript and mute properties; preserve generation guards so ended sessions cannot deliver late events.
3. Add host configuration/session routes and advertise the ID only when its required configuration is present. Keep long-lived credentials on the host. A new realtime provider may need its own protocol rather than the existing PCM transport.
4. Preserve CallKit activation/deactivation, mute/hold, cancellation and the attention broker's fixed-origin, read-back/confirmation rules. Provider switching must not create a second shared session or bypass decision authorization.
5. Test configuration absence, unknown providers, legacy compatibility, start/end, cancellation, reconnect ambiguity, audio interruption and incoming-call behavior. Validate physical iPhone/CarPlay routing separately.

This is explicit provider integration, not a claim that arbitrary voice APIs can be plugged in without code. Extract a shared transport protocol when a third integration establishes which lifecycle operations are actually common.

## Slow Fish turns

Fish's custom-LLM endpoint has a ten-second request deadline. The host waits up to five seconds for a complete Hermes answer. Longer turns receive a short acknowledgement while the original execution continues once in the background. Provider retries reuse the persisted execution rather than repeating tools.

During an active session, the updated app checks the private, device-authenticated `/v1/fish/sessions/{session}/results` route every two seconds. When the session is listening and recent user speech has stopped, it sends an opaque result marker through Fish's reliable `client-event` channel. The callback returns the stored answer for speech without starting another Hermes turn. Markers are scoped to the live session and cannot count as owner speech or decision confirmation. Polling stops when the session ends; this is not a scheduled agent task.

Deploy the host and updated app together: older apps can hear the acknowledgement but cannot retrieve the deferred answer. Results are not a durable inbox after hangup. An interrupted or uncertain execution is reported without automatically repeating a potentially completed action. This avoids the provider timeout; it does not make a slow specialist consultation finish faster.


### Fish on-device actions

Manual Fish sessions negotiate directions, weather and reminders with the host. Directions use MapKit and the shared CarPlay scene. Weather and reminders additionally match the latest owner transcript against finalized LiveKit transcription before the app acknowledges a verdict. Forecasts come from Apple Weather on the phone. Reminder dates resolve in the phone’s time zone and EventKit saves to the default Reminders list only after a one-time host claim. The phone supplies the receipt after the save and Fish speaks it through deferred result delivery.

Deploy compatible app and host revisions together. Enable WeatherKit in the App ID’s App Services and sign with the WeatherKit entitlement for live forecasts. Local weather and nearby directions need location access. Grant Reminders Full Access from Hermes Settings on the iPhone before using spoken reminders, including from CarPlay. For setup steps and current device verification limits, see [Hands-free actions](../README.md#hands-free-actions).

### Home Assistant lighting on the Fish host

Set `FISH_LIGHTS_HA_URL` and `FISH_LIGHTS_HA_TOKEN` in the private host service configuration. Give the host a reachable Home Assistant origin and an existing credential authorized to read entity, area and device registries and operate lights. Keep the credential on the host. Set `FISH_LIGHTS_LAMP_SWITCHES` to the entity IDs of switches you have verified operate lamps. Plug-in lamp switches are discovered live and must also be in that list. Keep general Home Assistant tools out of the native voice API's toolsets.

The Fish model interprets the latest turn with recent conversation, verified lighting changes, and a live Home Assistant snapshot of eligible IDs, friendly names, areas, device types, group memberships, state and brightness. It resolves natural phrasing and corrections and can ask a short follow-up. Scheduled lighting changes get a spoken refusal. No command template or device name list is used to interpret speech.

The phone acknowledges the verdict only when it matches the finalized owner transcript. The private host claims it once, validates structured entity IDs and supported values against refreshed discovery, and checks the turn before writing. It can send only explicit on, off, brightness or RGB color operations to lights and approved lamp switches. Groups inform interpretation, and only individual eligible entities can be service targets. Adding a native light needs no app update. Plug-in switches still require verified lamp membership in the private allowlist. This host update retains the lights-enabled iPhone and CarPlay transport protocol.
