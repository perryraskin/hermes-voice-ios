# Spoken action audit

The baseline is main at `8c7712e`. The contextual protocol is negotiated for manual Fish sessions. The older server protocol remains available to installed versions of the app during the upgrade. Incoming attention calls, Watch, GPT Live and ElevenLabs have separate adapters.

## Fish on iPhone and CarPlay

| Feature | Baseline interpretation | Contextual protocol |
| --- | --- | --- |
| Routing and ordinary conversation | The callback fed the model separate navigation, reminder, weather and lighting prompts with different definitions of a follow-up. Invalid JSON or a model timeout became an ordinary assistant turn. Earlier calls to phone features were absent from the native conversation. | One model decision considers the whole current turn, recent dialogue, active choices, verified reminder saves, lighting changes and recent phone requests. The model can ask a short question. Only an explicit ordinary-conversation verdict goes to Hermes. A tool-blocked recovery call can answer ordinary conversation after an invalid or timed-out verdict. |
| Reminders | The model had to return verbatim spans for title and timing. The phone stripped “on”/“this”, matched today/tonight/tomorrow and English weekday names, used a fixed 7 PM for tonight, and recognized number words and only relative hours/minutes via regex. Separate patterns handled bare clocks, AM/PM spellings, selected modifiers such as “in the morning”, noon, midnight, “o'clock” and a small follow-up vocabulary. | The model resolves calendar dates, time zones, ordinary durations, clarifications and corrections. EventKit receives integers and a named zone. It validates real dates, past times and DST transitions, and can revise only the one reminder the app just saved in this same session and default list. The server's v1 validator remains for older phones. |
| Weather | The model routed only now/today/tonight/tomorrow/weekend and forecast/rain/jacket. The app chose 6 PM and 6 AM for the nighttime boundary, hard-coded the weekend date range and used thermostat and precipitation thresholds to pick a sentence. | The updated app supplies timestamped Apple Weather observations and forecast readings with each location's clock. A tool-blocked model answers the question from those readings. It explains missing coverage and can compare two named places. MapKit supplies places, and a geocoding ambiguity gets a spoken question. Old weather structs and rendering remain for v1 transport compatibility. |
| Directions | The Fish model already interpreted directions and pending choices. If candidate matching failed, the phone stripped diacritics, punctuation and “the”, then required equality with a Maps name. A successfully delivered route closed the voice session. | Live MapKit candidates are checked by meaning, including proximity, branch and city context. If the check fails the phone says so. A short readback follows a successful handoff. References to home or work require a place established in the conversation because MapKit does not expose a person's saved Maps addresses to this app. A new request while Maps is already open requires another voice session. |
| Lights | Live registry and state already drove model interpretation. Missing context could fall through to general chat; combined discovery, classification and inline waiting could eat the callback deadline. | One model call uses the live inventory and verified changes to route and interpret a lighting turn. Discovery requests are sent together, and conversational interpretation can reuse a snapshot up to two seconds old. Missing context can produce a clarification. Model and delivery share a bounded callback budget. The host still refreshes capability data before touching any entity and speaks the observed result. |
| T3 tasks and iMessage consultation | The general Hermes model composes work, but `voice_tasks.py` still matches iMessage routing prefixes, acknowledgment/filler and vague-object patterns in legacy paths, minimum word counts, whole repo/project names with connector words, and a Development default. | These policies remain in the general assistant path. They need a separate change with a model-authorized route grounded in live projects and independently reviewed delivery boundaries. |
| Incoming attention decisions | The model prepares a readback. The host then checks a newer utterance against a short affirmative phrase list in `returns.py` before sending to the fixed origin. | The phrase list remains for this separate external-send workflow. Advancing it requires retaining one-time origin and sequence checks while proving natural explicit confirmation and rejection of corrections. |
| Deferred receipts and audio | The callback matches a fixed opaque result marker. The phone consumes final-segment metadata, session and turn IDs, and normalized transcript identity. Fixed status text and progress cues can be spoken. | Keep these protocol formats and receipts. They carry machine state and verify identity without deciding speech meaning. |

Home Assistant entity syntax, excluded appliance and indicator classes, hidden/disabled entities, proxy platforms and the verified lamp-switch allowlist enforce capability. They do not associate spoken words with fixture names. The ability to emit an absolute brightness or color is checked against the refreshed live entity and never gives the model a service URL or arbitrary command. Map radius, time zone identifiers, calendar components, and the Fish callback nonce are data formats.

## GPT Live, Watch and older transports

- GPT Live's ordinary conversation uses realtime captions and read-only delegation. The host has a fixed directions refusal matcher for “take me to” and “get me directions to/for.” Partial deltas lack a reliable owner-final signal and cannot mint a task or open Maps. Manual Fish action support is not wired into GPT Live.
- GPT Live task capture has an exact start phrase, an end-marker regex, acknowledgment and pronoun heuristics before composition, and a “confirm” plus fresh four-digit challenge path with a number-word table. UI approval also exists. A future semantic capture protocol still needs finalized speech, fresh approval proof, replay protection, and a receipt.
- The Apple Watch bridges Fish or GPT Live for conversation. It does not implement the iPhone's on-device action executors or final-claim protocol. ElevenLabs uses its own provider-final speech events and Hermes conversation. Neither is covered by the contextual phone protocol.
- Timers stay on `codex/fish-spoken-timers`. A resumed version needs the model to resolve duration, corrections and cancellations, while AlarmKit ownership, one-time claim and structured duration bounds enforce permissions.

## Evaluation

Run `python eval/contextual_actions.py --output /path/to/results.json` with the configured voice-model endpoint. Run it with `--holdout` for the separate, previously unused transcripts. The harness uses a synthetic clock and fixture catalog, calls the actual tool-blocked voice model, and validates the verdict. It cannot execute phone or Home Assistant actions. The directions and weather scores cover intent and search inputs. They do not measure success of Apple Maps, WeatherKit authorization, or the spoken device handoff.

The focused voice fixtures also check a second model response against supplied weather readings, including assumptions about local time, range statistics, missing measurements and forecasts outside coverage. The native device limits still require simulator and hardware checks.

The old app can continue using the v1 host protocol. Update the Fish host before distributing the contextual iPhone build. For an updated app connected to an old host, directions, lights and the legacy weather flow remain usable. Structured reminders require both updates.

### Candidate measurements

Each denominator includes errors. The tuning and holdout cases were run separately. These figures were recorded for the first candidate, which used two model calls for lighting writes. The release checks below cover the single-call implementation.

| Model outcome | Development set | Held out | Main misses |
| --- | ---: | ---: | --- |
| General routing | 41/41 | 9/10 | Treated one qualified negative statement as a lighting cancellation. |
| Reminders | 42/42 | 9/10 | Offered to start with one item in response to an unsupported bulk request. It did not save one. |
| Weather | 43/43 | 10/10 | None in routing fixtures. Five additional forecast answer fixtures covered arithmetic, wind, missing data and out-of-range dates. |
| Directions | 43/43 | 9/10 | Returned “closest drugstore” where the rubric expected “pharmacy.” It was not a device search test. |
| Lights | 45/47 | 10/10 | One dimming verification timed out. One reported instruction got an unnecessary question. Neither authorized a write. |

On 14 paired conversation fixtures, median model time was 0.96 seconds before and 1.00 seconds with contextual routing. The second lighting check added about 1.00 second where sampled, and the separate forecast answer model took 1.33–2.94 seconds on five supplied-data cases. These measurements exclude speech network time, Apple lookups and CarPlay. The read-only candidate classified an all-lights request against the current Home Assistant catalog in 2.57 seconds.

### Release checks

The common weather questions can render locally from Apple Weather when the model identifies a single exact summary that answers the full question. Detailed requests and comparisons retain the full response path. In this path, six full-size synthetic WeatherKit payloads (31.7 KB for one place, 63.4 KB for two) completed within the eight-second answer deadline. Median answer-model time was 2.43 seconds for one place and 3.54 seconds for two. These are answer-model timings, separate from the phone's network and lookup time.

Across 50 paired lighting runs with live Home Assistant discovery and no writes, median host interpretation was 1.312 seconds at the live baseline and 1.325 seconds on the release candidate. With fresh discovery, the median paired increase was 0.089 seconds. The candidate completed all 50 runs without a timeout. The earlier two-call candidate added a median of about one second for lighting writes.

Paired routing and interpretation medians were 1.189 to 1.142 seconds for standard weather (15 runs), 1.198 to 1.213 for reminders (15), and 1.118 to 1.060 for directions (18). The reminder difference was 15 ms between medians and 9 ms for the median of paired differences. The measurements exclude speech recognition, iPhone data lookup and audio playback. The full Swift suite passed 70 tests on iOS 27.0, including EventKit saves and corrections and the directions readback. Physical iPhone, live WeatherKit authorization and CarPlay audio still need verification.

The release development set and holdout scores were routing 41/41 and 9/10, reminders 42/42 and 9/10, weather 42/43 and 10/10, directions 42/43 and 9/10, and lights 46/47 and 10/10. The shortfall cases asked for clarification, declined to act, or used a destination synonym counted as a miss. Targeted lighting scope tests passed another 10/10. The retained local test for the old exact-name fallback is separate from the released Swift suite.
