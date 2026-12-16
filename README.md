# Hermes Voice iOS

A minimal native iPhone and CarPlay voice client for a dedicated [Hermes Agent](https://github.com/NousResearch/hermes-agent) profile. Connect to a private host over Tailscale and choose a supported speech provider. Incoming agent calls use CallKit and PushKit; no phone number is required.

## GPT Live with Alder, Meridian or Jarvis

In iPhone Settings inside Hermes, choose **Voice engine → GPT Live · Alder** for a custom British AI voice, **GPT Live · Meridian** for the standard native voice or **GPT Live · Jarvis** for the Fish Audio voice. All three use the same phone actions and task review. The private host needs GPT Live, the existing Fish agent and a configured `FISH_VOICE_ID` for Jarvis. New setups default to Jarvis. Existing engine choices are preserved. Update the private host and app together. The Watch uses Fish for Jarvis and Meridian for Alder. Incoming calls keep their existing routing.

OpenAI receives live microphone audio. Alder and Meridian stream GPT Live audio for playback and lip sync. A tool-free cloud check screens direct turns before releasing audio. If the request needs verification, the host suppresses the initial reply and routes the finalized audio through the same handlers as a delegated request. With Jarvis, the host discards Meridian audio and streams assistant caption text to Fish Audio for speech synthesis. Fish returns 24 kHz PCM for playback and lip sync. This uses both services and adds synthesis time. Interrupting with new speech stops queued Jarvis playback once Live reports your words.

Ask for directions, weather, reminders or home lighting in the same conversation. The phone keeps the Live microphone and transcript. For delegated requests and follow-ups the host submits a bounded recording to OpenAI for final transcription. A missing audio packet, incomplete turn or stale verdict blocks execution. Partial captions cannot authorize an action. The phone checks the current final turn and acknowledges the host verdict before acting. Alder or Meridian receives the verified result as a Live update. Jarvis synthesizes the result with Fish Audio. When Maps takes over, the voice session ends as before. Alder and Meridian use system speech for navigation prompts. Jarvis falls back to system speech if Fish is unavailable.

For Live turns that need the full assistant, the host can check for an explicit driving request in parallel. This extra tool-free OpenAI GPT-4.1 request uses the final transcript and up to five prior conversation entries with storage disabled. It can add API cost even when the full assistant wins. It skips pending destination choices and reminder clarifications. A shortcut requires a separate navigation instruction and a destination at the end of the transcript. Only a matching initialism can be expanded. The full assistant handles uncertain cases, omitted context and corrections. Both routes use the same microphone revision, validation, current-turn and device acknowledgment checks. Set `LIVE_DIRECT_ROUTE` to JSON `false` to use only the full assistant at this stage. Check `live final router` for model time and `route_ms` for time from transcription through routing. Neither includes the later Maps lookup.

After the phone acknowledges a Live directions request, repeated Maps results that share a word with the search can use a fast chain check. OpenAI GPT-4.1 receives the search and distinct candidate names with storage disabled. This check omits the town, distance and coordinate fields. A name may itself contain location information. The model must identify an unrestricted chain with no exceptions and the host must find the brand verbatim in the search and every name. The phone still chooses the nearest match. Other cases use the full Hermes matcher within the original time budget. Set `LIVE_COMPACT_LOOKUP` to JSON `false` to disable this check along with compact lookups.

Before driving, allow location while using Hermes for directions and local weather. Choose **Allow Reminders access** in Hermes Settings for Apple Reminders. Home lighting requires the existing host integration and a valid live inventory. You can still ask for weather in a named city without local location access.

At connection time the private host builds the list of supported operations from the session's enabled capabilities. The model selects an operation. Host code validates arguments, enforces write restrictions and checks phone receipts. Follow-ups use the conversation and previous operation instead of sending every question after a phone action through verification for a fixed interval.

The direct reply check classifies what the answer needs. Only a valid general conversation decision releases native audio directly. Requests that need evidence, an operation, or clarification go through verification. A new caption or delegation can interrupt a pending check. After a verdict is accepted, a new turn can stop the relay from waiting for the previous spoken result. This does not undo a phone action that was already claimed.

The relay can start one text-only routing check during a pause. New words invalidate that result. The relay never starts a phone action from partial text. Set `LIVE_PRECHECK` to JSON `false` to disable early checks while keeping the verification gate. Compare `live reply check` reuse and wait times with `last_caption_to_first_pcm_ms` and the action capture, transcription and routing timings. Caption timing excludes microphone upload, caption lag and phone playback buffering. The host also saves the first native audio timing for a verified turn in its existing fish_timing row. It measures the first non-silent audio packet, which can be an acknowledgment. Only the service entry points enable the rotating requests.log file. In-process tests and probes leave phone logs alone.

For action-enabled sessions the host sends a silent acknowledgment at delegation to keep automatic chatter out of the verified reply. On delegated and verified direct turns the host can classify the latest caption while transcribing the complete recording. Both passes get recent conversation for references. Only a validated read-only host search, phone lookup or tool-free analysis can reuse the prediction when the words match. Phone receipt identity comes from the final transcript. Corrections, proposals and changes such as reminders always use a fresh decision on final text. The default compact check sends the last caption, bounded conversational context and device clock to GPT-4.1 mini with storage disabled. It predicts T3 activity, weather and multi-step reasoning. An analysis prediction must explicitly require no tools and request delivery in the conversation. Only the final transcript can start the background model. Sentence punctuation at word boundaries may differ. Changes to words, decimals, internal hyphens or times still invalidate reuse. Analysis acknowledgments use the same overlap protection as results and are never retried. The host targets 1.5 seconds for transcription and prediction together, allowing 150–900 ms of extra wait after transcription for matching words. Other operations, mismatches and failures go through the regular Hermes router. Set `LIVE_COMPACT_LOOKUP` to JSON `false` to use the previous full classifier with a 1.5 second wait, or `LIVE_PARALLEL_LOOKUP` to JSON `false` to disable speculation. Timing fields `lookup_reuse` and `compact_lookup` describe the route without writing transcripts to the request log.

With prechecks enabled, after 400 ms of quiet the host can start a cloud transcription while GPT Live is still deciding whether to delegate. If the reply check already identified ordinary conversation, this skips the extra work. Only read-only requests with unchanged audio, matching final words and a validated operation may use the early transcript. Other requests still require the full recording. The compact router starts with the first available independent transcript or a post-pause caption after 200 ms without more words. A changed caption invalidates its predicted arguments. When a matching read prediction takes longer than the initial wait, it can still finish while the fallback transcription runs. Full audio wins ties. If the caption and full transcript differ, the compact router can classify the final transcript separately. Both routes must agree on the same read operation and only the final transcript supplies arguments. Changed operations and invalidated early recordings go through the full router on disagreement. This can add billable requests and extra latency on a miss. Set `LIVE_EARLY_READ` to JSON `false` to disable it. The `early_read_ms` field measures the head start on a hit, not the time saved.

For Live actions the host asks the cloud recognizer to preserve corrections and negation. It keeps the current recording’s caption fragments together across pauses and clears them when the recording resets. If the full transcription contains only the beginning or end of that caption, the host retries within the existing time budget. A persistent fragment is withheld from routing. This check cannot detect every substitution or omission.

If the speaker continues after a pause, Hermes can discard the first prediction and start over once with the complete recording. This requires new microphone activity, a changed caption and another pause. It also works while waiting for a correction to settle after premature delegation. Noise or punctuation alone cannot restart it. The restart can incur another cloud transcription and classification. Set `LIVE_RESTART_READ` to JSON `false` to disable restarts. The timing record includes `early_restarted`, and the speaker probe marks these turns with `restarted`. A restart alone does not mean the early result passed verification.

When an unsolicited native response is still streaming behind the playback gate as a verified result becomes ready, the host sends one [GPT Live interruption instruction](https://developers.openai.com/api/docs/guides/live-delegation). It still waits for quiet before submitting the result. The model may continue speaking, so this does not guarantee a latency bound. Set `LIVE_STOP_OVERLAP` to JSON `false` to retain passive waiting only.

The host keeps idle Live HTTP connections available for up to 60 seconds. Each call still opens its own session and WebSocket with separate authentication and cookies.

For a dedicated single-user host only, `LIVE_WEATHER_CONTINUITY` set to JSON `true` enables an experimental follow-up across consecutive calls. It defaults off. All paired clients share a profile, so this cannot identify an individual device. A successful single named weather lookup can supply a place hint for five minutes, in memory only. This cache excludes coordinates, device location, chat text and tool permissions. The next call consumes the hint, and a time zone change or overlapping call discards it. On the first compact lookup without conversation history, a separate cloud check must quote a location reference from the utterance before the lookup model can see the place. This can add cost and latency. The model can still misinterpret references. Normal finalized-turn and operation checks still apply.

For compact weather lookups the model extracts the location, time scope, units and measurements. The host compares those fields with the answers the installed phone can produce directly from Apple Weather. A single supported forecast, rain likelihood or jacket question can skip the extra model call. Specific hours, explicit units, comparisons, unsupported metrics or incomplete metadata use the detailed Apple readings and the resolved question. For requests for the measurements themselves the host can read current humidity, cloud cover, wind speed, visibility, UV, apparent temperature and dew point directly from the phone. It resolves sunrise and sunset for today and tomorrow using the location’s time zone. Invalid or stale current data, missing events and ambiguous dates fall back to interpretation. The host never selects a forecast by matching spoken phrases. For activity requests, a total and a list limit are contradictory and cannot be used together. The compact activity prediction also needs a coding source and a supporting excerpt from recent user speech. Status, project, the date bounds and grouping must each be explicit, including null for unused fields. A failed check defers to the full router. The result includes its filters and a count by latest run state for totals without a state filter.

When new speech invalidates a pending verdict, the relay keeps the recording and waits for a quiet pause and stable captions before retrying. Only fresh words can justify a third attempt. A receipt already claimed by a device cannot be retried by this mechanism. For native voices, the relay holds a verified result while earlier speech is still arriving behind the closed playback gate. It waits for 180 ms of quiet and skips the wait when there is no overlap. On overlap the relay buffers up to 256 output packets for up to 2.5 seconds. When the matching acknowledgment arrives, the relay resumes from the caption that touches or follows the estimated injection time, including its audio. Earlier packets are discarded. The acknowledgment confirms context injection only. A late or missing acknowledgment can still cost the start of a reply. During native search playback, a caption without any newly detected microphone speech cannot start a second lookup. Quiet speech below the detector threshold may need repeating. Continued output can delay the answer. New input, mute and disconnect can cancel the wait. This reduces clipped lead-ins without matching words. If the server sends a verified result and sees no non-silent audio within two seconds, it can send that evidence to GPT Live once more. It never re-executes a tool. New input, mute, a replacement result or disconnect suppresses recovery. This checks the start of audio delivery, not whether the user heard the whole answer.

Live uses WebRTC voice activity detection on the Mac to distinguish speech from steady background sound. Install the server requirements before restarting the relay. The detector uses 20 ms frames of an 8 kHz copy. Both cloud recognizers still receive their original 24 kHz audio. Sound above the volume threshold only restarts the pause timer when the detector also identifies speech. New words, detected speech during a write, or missing packets still block a stale action. A sudden noise can cause a retry. Nearby voices may still count as speech. The detector cannot identify the speaker. The relay logs speech, ambient sound and pause durations without logging the audio.

If the microphone stays noisy, a delegated turn with stable captions and an intact audio sequence can proceed for a read or a reply. The relay still transcribes the recording. A noisy endpoint cannot authorize a change, proposal or commitment. Once the relay accepts a verdict, it buffers new speech separately while waiting for a result.

To evaluate the gate with synthetic text, run `python3 server/live_routing_probe.py` in the host Python environment. It uses the configured OpenAI API key and makes up to 54 billable classification calls without invoking tools. The probe checks the provider first and aborts without a score on a missing or invalid response. In production the gate requires verification on failure. A `live routing unavailable` or `live session refused` log with reason `quota` indicates a provider billing or quota problem. The phone may display a generic connection error.

GPT Live answers ordinary questions. The host defaults to `GPT_LIVE_MODEL=gpt-live-1.1`. Set `LIVE_ALDER_FILE` to a private JSON file containing the original OpenAI custom voice's `id` and a `prompt` describing its delivery. Keep it outside Git. Alder requests quick, connected delivery and concise replies. Actual speed varies by reply. Alder requires a configured host and access to that voice. See [custom voices](https://developers.openai.com/api/docs/guides/custom-voices).

Optionally set `LIVE_PREFERENCES_FILE` to the dedicated voice profile's USER.md. This shares saved preferences with OpenAI at the start of each action-enabled Live session. The host prioritizes recent §-separated entries within 500 tokens. Omit the setting to disable startup sharing. A separate memory lookup can still answer explicit questions.

For complex comparisons and planning, the configured Hermes cloud model can work in the background on recent conversation text while Live keeps listening. Live proposal drafting independently checks whether the requested outcome is simply a conversational answer. If so, it returns the request to analysis without displaying or submitting a task. Manual capture is unchanged. This analysis has no tools. If an answer exceeds the speech budget, the same cloud model gets one attempt to summarize the answer alone. If that fails or still exceeds the budget, the relay reports failure. New analysis replaces the previous request. Ask to cancel it, mute, or end the call to discard pending results. External assignments still require review. All three Live voices use the same direct reply check. The host suppresses startup acknowledgments before the first user words. A full pause followed by noise can still qualify for a read-only answer if no new words arrived. After a complete recording, microphone energy alone no longer cancels a forecast, memory or activity lookup, ordinary reply or tool-free analysis. New words, missing packets and resets still invalidate the result. Writes, navigation and task proposals retain the stricter audio check. A changed recording can be finalized again once before any phone offer. A tool-blocked cloud model selects the tool and search criteria from the finalized request and conversation. With direct T3 enabled, the host searches a read-only connection to the local T3 index (`FISH_T3_PROJECT_DB`, default `~/.t3/userdata/statev2.sqlite`). It can filter non-deleted threads by project, title, latest run status and last update date in the phone’s timezone. Counts and groups use all matches. Updates are thread activity, not proof of what shipped. Only project names, thread titles, timestamps, statuses and aggregates are eligible for sharing with GPT Live. Thread messages are excluded.

Recent project questions use the T3 thread update order. The model can request a single latest match and use the thread title to suggest a concrete follow-up. An update timestamp and run state alone cannot prove which work the owner personally completed. The host labels omitted rows as additional results so the model can distinguish list size from microphone capture quality.

Memory search reads the voice profile’s MEMORY.md and USER.md and shares matching lines with GPT Live. The host fits results into the provider’s 500-token commentary allowance and flags partial responses. Install the server requirements and cache the tokenizer before running offline deployment checks with `.venv/bin/python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"`. Ordinary native playback does not require a quiet microphone. Phone actions still require a complete finalized recording. Live diagnostics log the selected voice and session counts for microphone packets, nonzero input, captions, upstream audio, native packets sent, delegations and routing attempts. Failed verification logs distinguish incomplete capture from transcription errors. Successful turn timings separate capture and transcription. Transient transcription failures can retry once within the original time budget before routing. These diagnostics contain no audio or transcript text. The host logs the interval from the last input caption to the first audio packet for each Live voice, which excludes earlier transcription time and phone playback delay.

Ask for background work in the conversation. For example, say “Have Hermes investigate slow startup and prepare a report.” Review the proposed task, then repeat the spoken confirmation challenge or choose Submit task. Discard cancels it. The idle Record task control is gone. No recording command or end phrase is required.

Verified phone actions wake their waiting turn immediately when a receipt arrives in the same process. SQLite still determines whether the result belongs to the current turn. A periodic check handles receipts from another process. For verified native replies the local timing row splits the wait after routing into `route_to_result_ms` (tool or phone), `result_gate_ms` (playback hold) and `result_to_pcm_ms` (submission to first non-silent audio at the host). These measurements do not include the phone speaker delay.

Saved-note searches use only the voice profile’s MEMORY.md and USER.md. Matching ignores case and accents, ranks lines by the number of distinct matching terms, and collapses identical entries. If one file is unavailable, the result is marked partial. A missing profile is reported as unavailable.

### Repeating the Live checks

- Run `python3 server/live_lookup_probe.py` in the host environment for 48 billable, synthetic classification requests. Add `--seed 729` for 16 reproducible variations across cities, corrections, projects and changes of topic. Change the seed to vary them. Use `--report /tmp/routes.json --max-p95-ms 1500` to save an aggregate result and fail a run over a chosen routing budget. It checks lookup arguments, which forecast details the phone can answer, and when to use the full route. A mismatch includes an unnecessary fallback. Cloud model results can vary between runs. It uses an in-memory database and never executes tools.
- For a physical test, start a fresh Alder or Meridian conversation on a dedicated phone near the Mac. Stop Device MCP mirroring after tapping Start. Three seconds of zero-valued microphone audio produce a diagnostic in the host log. Run `python3 scripts/live_speech_probe.py clip1.aiff clip2.aiff` on the host with reviewed, read-only questions. The clips play aloud and reach the live agent. Use `--player` with an executable accepting one audio path if the Mac routes sound to a virtual device. Add `--report /tmp/speech.json --max-ms 3000` to record timing by clip index and flag slow replies. The stages array includes available reply-check, early audio and lookup waits, speech drain time and result acknowledgment timeouts. A missing measurement is unknown. The head start overlaps other work, so do not sum all fields. Choose a fresh output path. Set `--gap` longer than the expected spoken response. Use one active session and keep the phone away from unrelated conversations. End the call, then inspect the conversation transcript against each clip and the source of truth. Timing alone does not establish a correct answer.
- For Apple Weather authentication failures verify both WeatherKit switches in [Apple Developer](https://developer.apple.com/help/account/services/weatherkit/). The App Services switch is separate from App Capabilities. The signed entitlement and provisioning profile alone cannot confirm service activation.

## Speaking avatar experiment

On this branch, start **Talk** on iPhone to see the avatar. Turn off **Settings → Speaking avatar** to restore the waveform. Reduce Motion also uses the waveform. CarPlay and Apple Watch are unchanged.

The phone sends only agent playback samples from LiveKit or the PCM output tap to a bundled WebKit view. The view runs [HeadAudio](https://github.com/met4citizen/HeadAudio) locally to estimate English speech shapes and renders them on [Visi](https://github.com/joshkim456/visi). No camera, new service, or extra permissions are required. The classifier can miss consonants. The legacy compressed audio path has no PCM tap and cannot animate speech. The avatar discards pending audio when speaking ends.

The app includes the generated HTML with both MIT notices. To regenerate after editing the renderer, run `bash Avatar/build.sh` with Git, Python 3, Node and npm installed. The script fetches pinned revisions and bundles the model and code. Normal Xcode builds use the checked-in file.

For a listening check, ask Hermes to say “Peter bought me five blue balloons” and interrupt mid-sentence. Look for closed lips on P and B, rounded vowels, and a prompt return to listening. Compare with the waveform on the same audio route.

<p align="center">
  <img src="docs/images/ready.png" width="30%" alt="Hermes ready to start a conversation" />
  <img src="docs/images/conversation.png" width="30%" alt="Hermes listening with waveform, transcript preview, mute and end controls" />
  <img src="docs/images/transcript.png" width="30%" alt="The native conversation transcript" />
</p>

*Actual SwiftUI app captures from the iPhone 15 simulator. Conversation text and listening state use a debug-only synthetic fixture; no microphone, provider call or private conversation is used. [Reproduce the screenshots](docs/screenshots.md).*

## Features

- Continuous conversation, live transcript, audio-reactive waveform, mute and interruption handling.
- A dedicated Hermes voice profile instead of a second conversational agent relaying each request.
- Native CarPlay with prominent Start/Mute/End controls, sage state animations and the iPhone's shared session.
- Lock Screen and Dynamic Island Live Activities with status, timer and session controls.
- CallKit integration: answer an incoming call and open Hermes to the ongoing session.
- A private attention queue for agents. Calls require owner opt-in, a fresh driving signal, an urgent decision due within 30 minutes, and push availability. Offers are deduplicated and rate limited.
- Apple Maps driving directions, spoken Apple Weather, new Apple Reminders and Home Assistant lighting in manual Fish conversations.
- A Shortcuts action, **Set Hermes Driving Status**, for CarPlay connect/disconnect automations.

## Requirements

- iOS 26.4 or later; Xcode with the corresponding SDK and XcodeGen.
- A Mac running Hermes Agent with a dedicated `voice` profile and its native API.
- Tailscale on the host and iPhone; HTTPS access through Tailscale Serve.
- Credentials for at least one supported provider: Fish Audio or ElevenLabs. See [voice providers](#voice-providers).
- Apple signing/provisioning supporting CarPlay Voice Based Conversation and push notifications. APNs credentials and a physical iPhone are required for incoming calls.

## Build

```sh
cp Local.xcconfig.example Local.xcconfig
# Set your Apple team in Local.xcconfig. The optional private URL stays local.
xcodegen generate
open HermesVoice.xcodeproj
```

The app's existing bundle identifier is `com.perryraskin.hermes.voice`. If you change it, update the Keychain service identifier, URL type, signing settings and APNs topic together.

Package a device update with Coot:

```sh
python3 scripts/package_release.py build /path/to/HermesVoice.ipa
```

This generates the Xcode project, builds `Release`, and checks the exported IPA for CarPlay and WeatherKit entitlements, the CarPlay scene, and the signed Watch app and complication. To check an existing IPA, run `python3 scripts/package_release.py verify /path/to/HermesVoice.ipa`. Share the checked IPA and verify that the install manifest targets the iPhone bundle identifier before sending the link.

### Simulator hot reload

Install the shared InjectionLite runtime on your Mac, regenerate with XcodeGen,
and run the HermesVoice scheme in Debug on an iOS simulator. Save a SwiftUI
layout or method-body edit to see it in the running app. Rebuild after changing
stored properties, signatures, or assets.

`SimulatorHotReload/config.yml` limits the compiler and linker settings and
build-log resource to Debug on the simulator. The Swift runtime loader also
requires `DEBUG && targetEnvironment(simulator)`. Device and Release builds
use the standard SwiftUI `WindowGroup`, including the Release build used by
`scripts/package_release.py`.

Simulator build:

```sh
xcodebuild -project HermesVoice.xcodeproj -scheme HermesVoice \
  -sdk iphonesimulator -derivedDataPath /tmp/hermes-voice-build \
  CODE_SIGN_IDENTITY=- CODE_SIGNING_ALLOWED=YES build
```

## Private voice service

```sh
python3 -m venv .venv
.venv/bin/pip install -r server/requirements.txt
mkdir -p ~/.config/hermes-voice
cp server/service.example.json ~/.config/hermes-voice/service.json
chmod 600 ~/.config/hermes-voice/service.json
# Fill in credentials privately, then:
.venv/bin/python server/run.py
```

The service binds to `127.0.0.1:12322`. Add a Tailscale Serve HTTPS mapping to that port without replacing unrelated mappings. In the app's Settings, enter your private `https://host.tailnet.ts.net:port` URL and device credential. `/health` is an unauthenticated connectivity check; private API routes require authentication. Pairing links require a one-time code and a configured private host.

`HERMES_URL` points to the native profile API, ending in `/p/voice/v1`; `HERMES_KEY` belongs to that profile. `ELEVENLABS_KEY` is used for Scribe v2 realtime recognition and Eleven v4 Turbo synthesis. The transport requests priority service and low reasoning from Hermes. Keep all credentials, APNs keys and production configuration outside this repository.

## Hands-free actions

On a fresh install, pair with the private host, select **Fish Audio** in Hermes Settings, and start a conversation from the iPhone or CarPlay. Use a host that supports the same features as the installed app. Set up permissions on the iPhone before driving. See the [spoken action audit](docs/spoken-action-audit.md) for provider and device coverage.

- **Directions.** Ask for a destination however you would say it, including a place mentioned earlier in the conversation or the closest place of a given kind. Allow location while using Hermes so it can search nearby and pick the closest matching branch. Hermes asks when distinct matches are plausible or when it needs your home or work address. It reads back the place after opening directions. It passes the selected place with its name to Apple Maps when available. In CarPlay it tries the native Maps handoff first, with the CarPlay driving link as a fallback.
- **Weather.** Ask about a specific time or place, compare two locations, or follow up about gusts, rain or temperature. Hermes uses the readings Apple Weather provides and explains gaps in coverage. It defaults to Fahrenheit. For local questions, choose **Allow location for local weather** in Hermes Settings. Named places work without location access. A signed build needs the WeatherKit entitlement and WeatherKit enabled in **App Services** for its Apple App ID. After enabling both switches, physical iPhone 15 tests returned current conditions, next-day rain probability for the same city and sunset for a different city. The earlier simulator authentication failure has not been retested.
- **Reminders.** While parked, open Hermes Settings, tap **Allow Reminders access**, and approve Full Access. If you previously declined, go to **iPhone Settings → Privacy & Security → Reminders → Hermes** and grant Full Access. Ask “Remind me to call the dentist tomorrow at 9 AM” or “Remind me to call Mom.” Hermes saves to your default Apple Reminders list and reads back the title and due date or time. The model uses your phone’s time zone by default and can ask about a genuinely ambiguous time. A day without a clock time is all-day. A reminder without scheduling is undated. You can correct the reminder just saved in the same conversation.
- **Lights.** Ask “Turn off the living room lights,” “Make it dimmer,” “Turn that back on,” or “Are the bedroom lights on?” Hermes uses current Home Assistant devices and the conversation to work out what you mean. It asks a short question if the target is unclear. Scheduling is unavailable. Lamp switches support on and off, while compatible lights also support brightness and color. This host update works with the existing lights-enabled app.

## Incoming calls while driving

Configure an APNs key authorized for the app and register the signed app on a physical iPhone. Enable **Allow urgent calls while driving** in **Settings → Calls & attention**. In Shortcuts create two automations with **Run Immediately**:

1. CarPlay connects → **Set Hermes Driving Status**, Driving **ON**.
2. CarPlay disconnects → the same action, Driving **OFF**.

Driving status expires after four hours. `scripts/attention --help` describes the local producer command; producers use scoped credentials in `~/.config/hermes-voice/producer-{hermes,t3}.json`, containing `url` and `token`. They can submit events, but cannot enable calls or impersonate the phone. A queued event or APNs acceptance does not establish that a call rang.

## Return a decision to T3

A T3 decision request binds to its exact existing thread. `scripts/attention` uses `T3CODE_THREAD_ID` automatically, or accepts `--thread-id`. The host validates that the thread exists. When the call is answered, the dedicated voice agent receives the question and can prepare the answer. It reads the answer back, asks whether to send it, and waits for a new explicit confirmation. The broker checks the confirmation heard by that same voice session before delivering it to T3. Corrections invalidate the previous proposal.

Delivery uses the local T3 CLI to queue a message in the originating thread; it does not create a new thread or restart a busy run. The target agent acknowledges with `scripts/attention acknowledge --source t3 --decision-id <uuid> --status accepted --note 'Received.'`, then continues within the confirmed scope. Use `needs_clarification` or `declined` when the original question is stale or unclear. A delivery receipt is distinct from an agent acknowledgment and from completion. Unknown delivery is persisted and never automatically retried.

Host setup requires `T3_CLI_PATH` in the private service configuration and a separate random `VOICE_TOOL_TOKEN`. Copy `hermes_plugin/voice_attention_return` into the dedicated `voice` profile's plugins, enable `voice_attention_return`, and add `voice_returns` to that profile's toolsets **and** `platform_toolsets.api_server`. Create mode-600 `~/.config/hermes-voice/voice-tool.json` with `url` set to `http://127.0.0.1:12322/v1/voice/decision` and `token` matching `VOICE_TOOL_TOKEN`. Keep this configuration private. Reload the profile plugins after installation.

The plugin takes its session identity from Hermes' request context; the model cannot pick a destination thread. Ordinary voice sessions have no decision-return route. Hermes-profile notifications currently remain notification-only; automatic replies back to their original chats are not implemented. No new iPhone build is required for this host-side return path.

## Validation and limits

```sh
(cd server && ../.venv/bin/python -m unittest discover -v)
```

Backend tests cover producer authentication, queue submission, deduplication, driving/opt-in gates, cooldown, confirmed decision return, acknowledgment, uncertain-delivery protection and speech payload handling. Swift unit tests cover private URL validation and stale audio after ending a session. A physical incoming-call test rang with working audio; vehicle audio, interruptions and the return-to-call flow need further hardware verification.

Manual conversations stay in the Hermes interface; only incoming attention calls use CallKit. The ElevenLabs adapter requests streamed 24 kHz PCM audio and feed incremental text into one Eleven v4 Turbo dialogue context per reply. Older clients retain complete MP3 sentence playback. For the ElevenLabs adapter, model and voice defaults live in `server/speech.py` and private host configuration. Consultation with other agents is a separate Hermes profile extension, not included here. Accepted-action recovery after a disconnect is not implemented; do not replay requests automatically. The current transcript stays in app memory; the host persists attention events, confirmed decisions, delivery acknowledgments and request metadata. The selected provider processes speech and Hermes processes conversation.

## Project documentation

Architecture, product specification, QA history and decisions live in the Markbase workspace `hermes-voice-ios`. See [AGENTS.md](AGENTS.md) for contributor discovery and documentation updates. This repository contains the app, private transport and public setup guide; it does not contain production credentials or private workspace exports.

## Voice providers

The app is provider-neutral; each supported provider has an explicit adapter because authentication, audio transport and interruption handling differ. Model and voice names are configuration details, not the app identity.

| Provider | Current integration | Configuration |
| --- | --- | --- |
| Fish Audio | Live 3 agent with native LiveKit/WebRTC | Fish API key, published agent and authenticated custom-LLM callback |
| ElevenLabs | Scribe realtime recognition and streaming speech synthesis through the private host | ElevenLabs API key and host voice configuration |

Fish Audio is preferred when configured. The saved selection applies to manual conversations and incoming calls. If it is unavailable, the client chooses another supported provider advertised by the host; if none are supported, it reports an error. Existing saved provider IDs remain compatible. See [adding a voice provider](docs/voice-providers.md) for the extension points and validation requirements.

### Fish Audio setup

The Fish Audio adapter uses Live 3 through LiveKit 2.9.0. Choose the engine in Settings; manual sessions keep the same Hermes interface. The selected engine also handles incoming attention calls. LiveKit defers audio activation to CallKit, while the same Hermes session supplies attention context and confirmed T3 decision returns.

Keep `FISH_API_KEY`, `FISH_AGENT_ID` and a separate random `FISH_CALLBACK_KEY` in the private host configuration. Provision a private Fish agent with `voice.engine=live3`, publish it, disable audio recording and speculative LLM responses, and set `conversation.max_duration_seconds` and private `FISH_SESSION_SECONDS` to 1800 seconds. Configure its custom LLM with a dedicated authenticated HTTPS callback; never expose the existing device or Hermes API. `server/fish_trial.py` serves only that callback on loopback port 12323. Device-authenticated `/v1/fish/sessions` mints short-lived LiveKit tokens. Callback sessions are locally minted and expire. The host reads each finalized voice event’s ID and time from Fish’s authenticated session transcript. Identical words spoken again get a new turn, while a provider redelivery reuses the existing outcome. The authenticated transcript also supplies context when the callback history is shortened.

`server/fish_tunnel.py` optionally maintains a Cloudflare quick tunnel for that callback and republishes the agent's callback URL when the tunnel restarts. Its launch service is a local deployment choice, not configured by cloning this repository. A tunnel restart can interrupt an ongoing session. The native Hermes endpoint remains private. Fish audio goes directly over WebRTC; the API key stays on the host. Fish sessions need no phone number and does not automatically purchase credit.

Fish understands a task handoff from the conversation. “Have someone trace why the sync broke” can start a T3 job, and “go with the second approach” can refer to an option already discussed. Messaging, calling, and spending requests get a spoken readback and a separate confirmation before handoff. An adjustment replaces the proposal and gets a fresh readback. Verified T3 start and iMessage receipt are spoken separately from task completion.

For incoming Fish calls, the private host binds the call to its originating T3 task. The owner can respond naturally to the readback, for example “Pass that along exactly as you read it.” The host checks for a fresh finalized turn and sends the unchanged decision at most once. Delivery and acknowledgment by the original task remain separate. Ending the call closes the binding. Callback credentials cannot publish attention events or mint device sessions.


## CarPlay interface

Hermes uses Apple’s voice conversation template with prominent Start, Cancel, Mute/Unmute and End actions. Sage animations distinguish connecting, listening, thinking and speaking; muted, paused and unavailable states use clear static symbols. The animation conveys conversation state, not live microphone amplitude. Short prompts match the iPhone experience, and manual conversations stay inside Hermes. Navigation-bar controls remain available for vehicle hardware focus.

CarPlay controls layout and text fitting. iOS 27 adds Hermes’ dark custom background; iOS 26.4–26.x uses the system template background. The full iPhone transcript and SwiftUI layout are not displayed on the vehicle screen. All app and service source changes are committed here; credentials and machine-specific configuration remain private, while specifications and QA records are updated in Markbase alongside releases.

### Voice startup and private diagnostics

Talk to Hermes waits for local microphone activation. Fish retries brief microphone conflicts.
When microphone startup fails or times out, the intent can continue once on screen.
A second press still ends the session.

The phone buffers up to 40 startup reports, including a random attempt ID, build, time,
duration, entry point, last stage and outcome. The paired host accepts only these fields
at `POST /v1/startup` with device authentication. Uploads retry on launch or another
attempt. The host deduplicates by ID and prunes records older than 30 days on receipt.
The payload excludes audio, transcripts, device names and credentials.

Optionally run `python3 scripts/startup_monitor.py` once a minute from a committed checkout.
It reads `~/.config/hermes-voice/startup.db` and forwards reports to a local Superlog OTLP
proxy on port 14101. Store the project ingest key in the `key` field of a private
`~/.config/hermes-voice/superlog-ingest.json` file. Enabling this monitor also enables
Codex investigations after three failed or interrupted intent starts at the same stage
on one build in 24 hours. Install and authenticate Codex first. The runner creates an
isolated source copy under `~/.config/hermes-voice/repairs`, requests a tested patch and
keeps the report there for review. Failed jobs may retry once after an hour. For edits limited to
existing Swift source and test files, the monitor also attempts a local Coot build in
a clean checkout. Review the candidate before publishing or installing it.

#### Optional automatic startup repair PRs

The default is local investigation only. The repository owner's Mac can opt into
publishing and squash-merging eligible fixes by placing a private `repair-pr.json`
in `~/.config/hermes-voice`. Set `enabled` to true, `python` to the absolute path
of a Python interpreter with the server requirements installed, `xcconfig` to
the absolute path of the private Local.xcconfig, and `device` to an existing
iPhone simulator UDID. Install Xcode, XcodeGen and Coot. Grant the simulator app
Reminders access for the integration test. The launch account needs Codex, SSH
Git access and authenticated GitHub CLI access to create and merge PRs in
`perryraskin/hermes-voice-ios`. Keep that directory private. Only enable this
on a trusted build host where running generated Swift tests is acceptable.

1. The monitor clones current main into separate author and verification directories.
   It accepts only edits to the five startup Swift files listed in `scripts/repair_pr.py`
   and a new `Tests/StartupRegression<Name>Tests.swift` XCTest with the matching class.
2. The test must first fail on main. The same test must pass in the full serial
   simulator suite with the fix. Backend discovery and a signed, verified local IPA
   must succeed. Skipped tests block publication. No IPA is uploaded or installed.
3. The monitor pushes the verified tree to a new repair branch and opens a PR.
   After at least a minute it checks both commit IDs, reviews, mergeability and all
   reported GitHub checks. With no remote checks the local checks still apply.
   A clean PR is squash-merged using the tested head SHA without any admin override.
   Pending checks are revisited on subsequent monitor runs for up to 24 hours.
4. Inspect the private repair directory for logs, the report and `pending.json`,
   `review.json` or `merged.json`. A changed base or head, failed check or requested
   changes leaves the PR for manual review. Removing the config or disabling it
   stops future automatic PR processing. Stop the monitor to interrupt an active job.
   This automation does not deploy the server or publish a release.

### Quick replies experiment

This branch keeps the speaking portrait. In Settings, Quick replies defaults on for
new manual Fish Audio conversations. Turn it off before starting another conversation
to compare with the regular Hermes path. Quick replies does not change incoming attention calls or GPT Live.

Deploy both the transport and Fish callback with the same trial database and
`quick_voice.py`. With voice tasks enabled and final speech verified, the callback
asks the configured cloud Hermes model for a tool-free draft while the action router
works. It sends up to five recent messages (1,800 characters total). A separate cloud
review must approve the draft and the router must return no action for the current turn.
Action delivery never waits for a draft. For ordinary questions an in-progress review
can finish within a bounded budget. Missing or rejected drafts use the regular assistant.
This can add cloud requests even when a draft is discarded. No local inference service
is used. Existing test builds use this same cloud path after the host update.

Quick replies also selects Fish Transcribe Stream 2 for new contextual manual
sessions. Turning it off uses the published agent's recognizer. Neither the shared
agent configuration nor incoming calls are changed. When a verified quick session's
transcript lookup takes longer than 550 ms, the callback sends one more authenticated
read and cancels the remaining request after the first response. The same final
speech and identity checks apply. No actions or model requests are duplicated by
this read. The timing field `lookup_hedged` indicates whether this happened.

The test app requests timing collection in both modes. Inspect `fish_timing.fields`
in the trial database or the local Superlog `voice-turn` scope. Compare `path`,
`draft_ms`, `route_ms`, `bridge_ms` and, when available, `phone_ms`. Drafting and
routing overlap. The phone measures from final transcription to detected remote speech
level, which approximates playback. Timing records exclude conversation text and audio.
Session creation prunes database timing records older than seven days.
