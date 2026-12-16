import Foundation
import LiveKit
import AVFoundation

struct FishSessionToken:Decodable {
    let session_id:String
    let transport:String
    let livekit_url:String
    let token:String
    let navigation_version:Int?
    let navigation_candidates:Int?
    let weather_version:Int?
    let reminder_version:Int?
    let lights_version:Int?
}

struct FishLightVerdict: Decodable {
    let id: String
    let ownerTurn: String

    enum CodingKeys: String, CodingKey { case id, ownerTurn = "owner_turn" }
}

struct FishLightDelivery {
    private var sent = Set<String>()
    private var finalizedTurns = Set<String>()

    mutating func claim(_ verdict: FishLightVerdict, transcripts: WeatherFinalTurn) -> Bool {
        guard !sent.contains(verdict.id), let finalID = transcripts.matchingFinalID(verdict.ownerTurn, preservingPunctuation: true),
              finalizedTurns.insert(finalID).inserted else { return false }
        sent.insert(verdict.id)
        return true
    }
}

@MainActor final class FishVoiceTransport:NSObject,RoomDelegate {
    private var finalReceived: TimeInterval?
    private var portraitTrack: RemoteAudioTrack?
    private func observePlayback(_ track: RemoteAudioTrack?) {
        guard track !== portraitTrack, let audio = session?.portraitAudio else { return }
        portraitTrack?.remove(audioRenderer: audio)
        portraitTrack = track
        track?.add(audioRenderer: audio)
    }
    private lazy var room=Room(delegate:self)
    private weak var session:VoiceSession?
    private let host:URL
    private let credential:String
    private var token:FishSessionToken?
    private var closed=false
    private var navigationSilenced=false
    private var meter:Timer?
    private var resultTask:Task<Void,Never>?
    private let resultDelivery = NavigationResultDelivery()
    private var lastUserSpeech=Date.distantPast
    private var promptPollUntil=Date.distantPast
    private var handledNavigation=Set<String>()
    private lazy var weather = VoiceWeather.live()
    private lazy var reminders = VoiceReminders()
    private var reminderTask: Task<Void, Never>?
    private var lightsTask: Task<Void, Never>?
    private var lightsDelivery = FishLightDelivery()
    private let reminderDelivery = ReminderTurnDelivery()
    private var weatherFinal = WeatherFinalTurn()
    private var weatherTask: Task<Void, Never>?
    private var weatherTimeout: Task<Void, Never>?
    private var weatherInFlight: String?
    private var handledWeather = Set<String>()
    private var muteChanging=false
    private var connectionReady=false
    private var microphoneStarting=false
    private let audioOwner=UUID()
    private static var currentAudioOwner:UUID?
    private let systemManaged:Bool
    init(session:VoiceSession,host:URL,credential:String) { self.session=session;self.host=host;self.credential=credential;self.systemManaged=session.systemManagedAudio;super.init() }

    // Reuse only the authenticated action handlers. The lazy LiveKit room
    // stays uninitialized and the Live socket retains microphone ownership.
    private var actionsOnly = false
    func attachActions(id: String) {
        actionsOnly = true
        token = FishSessionToken(session_id: id, transport: "actions", livekit_url: "", token: "",
                                 navigation_version: 2, navigation_candidates: 50, weather_version: 2,
                                 reminder_version: 2, lights_version: 2)
    }

    func invalidateAction() {
        guard actionsOnly else { return }
        weatherFinal = WeatherFinalTurn()
        resultTask?.cancel()
        cancelWeather()
    }

    func receiveAction(id: String, text: String) {
        guard actionsOnly, !closed, let token else { return }
        invalidateAction()
        guard weatherFinal.receive(id: id, text: text, isFinal: true, isOwner: true) else { return }
        resultTask = Task {
            var request = URLRequest(url: host.appendingPathComponent("v1/fish/sessions/\(token.session_id)/results"))
            request.timeoutInterval = 5
            request.setValue("Bearer \(credential)", forHTTPHeaderField: "Authorization")
            guard let (data, response) = try? await PrivateHTTP.data(for: request),
                  (response as? HTTPURLResponse)?.statusCode == 200, !Task.isCancelled, !closed,
                  let results = try? JSONDecoder().decode(DeferredResults.self, from: data) else { return }
            await receiveNavigation((results.navigation ?? []).filter { $0.id == id })
            guard !closed, !Task.isCancelled else { return }
            receiveWeather(results.weather.filter { $0.id == id }, token: token)
            receiveReminders(results.reminders.filter { $0.id == id }, token: token)
            receiveLights(results.lights.filter { $0.id == id }, token: token)
        }
    }

    func start() async throws {
        Self.currentAudioOwner=audioOwner
        try Self.configureAudio(systemManaged:systemManaged,active:session?.audioActivated == true)
        var request=URLRequest(url:host.appendingPathComponent("v1/fish/sessions"));request.httpMethod="POST";request.timeoutInterval=25;request.setValue("Bearer \(credential)",forHTTPHeaderField:"Authorization")
        var body: [String: String] = [:]
        body["call_id"] = session?.attentionCallID
        if session?.attentionCallID == nil {
            body["quick_voice"] = (UserDefaults.standard.object(forKey: "quickFishReplies") as? Bool ?? true) ? "1" : "0"
            body["navigation_version"] = "1"
            body["contextual_actions"] = "2"
            body["timezone"] = TimeZone.autoupdatingCurrent.identifier
            body["weather_version"] = "1"
            body["contextual_weather"] = "2"
            body["reminder_version"] = "2"
            body["lights_version"] = "2"
        }
        if let voice = UserDefaults.standard.string(forKey: FishVoice.preferenceKey), !voice.isEmpty {
            body["voice_id"] = voice
        }
        if !body.isEmpty {
            request.setValue("application/json",forHTTPHeaderField:"Content-Type")
            request.httpBody=try JSONSerialization.data(withJSONObject:body)
        }
        let (data,response)=try await PrivateHTTP.data(for:request)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw NSError(domain:"Fish",code:1,userInfo:[NSLocalizedDescriptionKey:"Fish could not start. Check the trial configuration or credit."]) }
        let token=try JSONDecoder().decode(FishSessionToken.self,from:data);self.token=token
        guard !closed,token.transport=="livekit",let url=URL(string:token.livekit_url),url.scheme=="wss" else { await closeRemote(token);throw CancellationError() }
        try await room.registerTextStreamHandler(for:"lk.transcription") { [weak self] reader,identity in
            let id=reader.info.attributes["lk.segment_id"] ?? reader.info.id
            var text=""
            for try await chunk in reader {
                text+=chunk
                await self?.transcript(id:id,identity:identity,text:text)
            }
            await self?.finalTranscript(id:id,identity:identity,text:text,
                                        isFinal:reader.info.attributes["lk.transcription_final"] == "true")
        }
        try await room.connect(url:token.livekit_url,token:token.token)
        guard !closed else { await room.disconnect();return }
        connectionReady=true
        session?.startup.mark(.microphone)
        watchResults(token)
        if systemManaged { session?.onReady?() }
        if !systemManaged || session?.audioActivated == true { try activateAudio() }
        meter=Timer.scheduledTimer(withTimeInterval:1.0/20,repeats:true) { [weak self] _ in
            Task { @MainActor in
                guard let self,!self.closed else { return }
                let track = self.room.remoteParticipants.values.flatMap { $0.audioTracks }
                    .compactMap { $0.track as? RemoteAudioTrack }.first
                self.observePlayback(track)
                self.session?.level=CGFloat(self.room.localParticipant.audioLevel)
                let level = self.room.remoteParticipants.values.map(\.audioLevel).max() ?? 0
                self.session?.playbackLevel=CGFloat(level)
                if level > 0.01, self.session?.state == .speaking, let start = self.finalReceived {
                    self.finalReceived = nil
                    self.reportPlayback(since: start)
                }
            }
        }
        for participant in room.remoteParticipants.values { updateState(participant.attributes["lk.agent.state"]) }
    }
    static func configureAudio(systemManaged:Bool,active:Bool) throws {
        AudioManager.shared.audioSession.isAutomaticConfigurationEnabled = !systemManaged
        if systemManaged && active {
            try AVAudioSession.sharedInstance().setCategory(.playAndRecord,mode:.voiceChat,options:[.allowBluetoothHFP])
        }
        try AudioManager.shared.setEngineAvailability(!systemManaged || active ? .default:.none)
    }
    func activateAudio() throws {
        guard !closed else { return }
        if navigationSilenced { try AudioManager.shared.setEngineAvailability(.none) }
        else { try Self.configureAudio(systemManaged:systemManaged,active:true) }
        guard connectionReady,!microphoneStarting else { return };microphoneStarting=true
        Task {
            defer { microphoneStarting=false }
            for delay in [0, 250, 500, 750] {
                if delay > 0 { try? await Task.sleep(for: .milliseconds(delay)) }
                guard !closed else { return }
                do {
                    try await room.localParticipant.setMicrophone(enabled: session?.muted != true)
                    guard !closed else { return }
                    session?.microphoneStarted()
                    session?.state = .listening
                    return
                } catch {
                    guard !closed else { return }
                }
            }
            session?.end()
            session?.error = "The microphone could not start. Check the audio route."
        }
    }
    func silenceForNavigation() -> Bool {
        guard !closed else { return false }
        if actionsOnly { navigationSilenced = true; return true }
        do {
            try AudioManager.shared.setEngineAvailability(.none)
            navigationSilenced=true
            return true
        } catch { session?.error="Could not pause voice audio. End the conversation and try again."; return false }
    }
    func resumeAfterNavigation() {
        guard navigationSilenced, !closed else { return }
        if actionsOnly { navigationSilenced = false; session?.state = .listening; return }
        do {
            try Self.configureAudio(systemManaged:systemManaged,active:session?.audioActivated == true)
            navigationSilenced=false
            session?.state = .listening
        } catch { session?.error="Could not resume voice audio. End and restart the conversation." }
    }
    func endForNavigation() async {
        guard !closed else { return }
        closed=true; resultTask?.cancel(); resultTask=nil; meter?.invalidate(); meter=nil; observePlayback(nil)
        cancelWeather()
        reminderTask?.cancel()
        lightsTask?.cancel()
        if actionsOnly { return }
        await NavigationAudioCoordinator.teardown(disconnect: { await self.room.disconnect() }, quiesce: {
            if Self.currentAudioOwner==self.audioOwner {
                Self.currentAudioOwner=nil
                try? AudioManager.shared.setEngineAvailability(.none)
                AudioManager.shared.audioSession.isAutomaticConfigurationEnabled=true
            }
        }, closeRemote: { if let token = self.token { await self.closeRemote(token) } })
    }

    func deactivateAudio() {
        guard systemManaged,!closed else { return }
        try? Self.configureAudio(systemManaged:true,active:false)
    }
    static func acceptsNavigationFinal(isFinal: Bool, isOwner: Bool, version: Int?) -> Bool {
        VoiceProvider.fish.supportsSpokenNavigation && isFinal && isOwner && (version == 1 || version == 2)
    }
    private func finalTranscript(id:String,identity:Participant.Identity,text:String,isFinal:Bool) {
        // The host reads the turn's meaning; a finished owner turn only makes
        // the app ask sooner whether it was a request for directions.
        guard !closed else { return }
        let isOwner = identity == room.localParticipant.identity
        if token?.navigation_version != nil {
            if weatherFinal.receive(id: id, text: text, isFinal: isFinal, isOwner: isOwner) {
                cancelWeather()
            }
        }
        guard Self.acceptsNavigationFinal(isFinal:isFinal,isOwner:isOwner,version:token?.navigation_version) else { return }
        if session?.attentionCallID == nil { finalReceived = ProcessInfo.processInfo.systemUptime }
        promptPollUntil=Date().addingTimeInterval(10)
    }

    // First remote level observed after a final segment, not speaker hardware timing.
    private func reportPlayback(since start: TimeInterval) {
        let elapsed = Int((ProcessInfo.processInfo.systemUptime - start) * 1000)
        guard let token, (0...60000).contains(elapsed) else { return }
        var request = URLRequest(url: host.appendingPathComponent("v1/fish/sessions/\(token.session_id)/playback"))
        request.httpMethod = "POST"
        request.timeoutInterval = 3
        request.setValue("Bearer \(credential)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONEncoder().encode(["elapsed": elapsed])
        Task { _ = try? await PrivateHTTP.data(for: request) }
    }
    /// Whether an offered verdict may be acted on now. One that cannot is left
    /// unacknowledged, so the host offers it again or tells the owner it failed.
    static func takesNavigation(closed:Bool,silenced:Bool,prompting:Bool,version:Int?,handled:Bool) -> Bool {
        !closed && !silenced && !prompting && (version == 1 || version == 2) && !handled
    }
    private var navigationTurnID: String?

    private func receiveNavigation(_ verdicts:[NavigationVerdict]) async {
        for verdict in verdicts {
            guard Self.takesNavigation(closed:closed,silenced:navigationSilenced,prompting:session?.navigation.prompting == true,version:token?.navigation_version,handled:handledNavigation.contains(verdict.id)),
                  let intent=NavigationIntent(kind:verdict.intent,destination:verdict.destination,option:verdict.option),
                  let token else { continue }
            let final = verdict.ownerTurn.flatMap { weatherFinal.matchingFinalID($0, preservingPunctuation: true) }
            if token.navigation_version == 2 && final == nil { continue }
            // Acknowledge first: the host confirms this is still the owner's
            // latest request, and only then does anything start.
            var request=URLRequest(url:host.appendingPathComponent("v1/fish/sessions/\(token.session_id)/navigation/ack"))
            request.httpMethod="POST";request.timeoutInterval=5
            request.setValue("Bearer \(credential)",forHTTPHeaderField:"Authorization")
            request.setValue("application/json",forHTTPHeaderField:"Content-Type")
            request.httpBody=try? JSONSerialization.data(withJSONObject:["id":verdict.id])
            guard let (_,response)=try? await PrivateHTTP.data(for:request),let status=(response as? HTTPURLResponse)?.statusCode else { continue }
            if status == 409 { handledNavigation.insert(verdict.id);continue }
            guard status == 204,Self.takesNavigation(closed:closed,silenced:navigationSilenced,prompting:session?.navigation.prompting == true,version:token.navigation_version,handled:handledNavigation.contains(verdict.id)) else { continue }
            handledNavigation.insert(verdict.id)
            if let owner = verdict.ownerTurn, weatherFinal.matchingFinalID(owner, preservingPunctuation: true) != final { continue }
            navigationTurnID = verdict.id
            cancelWeather()
            session?.receiveNavigationIntent(id:"fish:" + verdict.id,intent:intent)
        }
    }
    private func receiveReminders(_ verdicts: [ReminderVerdict], token: FishSessionToken) {
        guard !closed, !navigationSilenced, token.reminder_version == 2,
              reminderTask == nil, let verdict = verdicts.first else { return }
        reminderTask = Task {
            defer { reminderTask = nil }
            let reply = await reminderDelivery.receive(verdict, currentFinal: { ownerTurn in
                guard !self.closed, !self.navigationSilenced else { return nil }
                return self.weatherFinal.matchingFinalID(ownerTurn, preservingPunctuation: true)
            }, claim: {
                await self.sendReminder(verdict.id, token: token) == 204
            }, save: {
                self.reminders.answer(verdict)
            })
            guard let reply else { return }
            if await sendReminder(verdict.id, reply: reply, token: token) == nil, !closed {
                _ = await sendReminder(verdict.id, reply: reply, token: token)
            }
        }
    }

    private func sendReminder(_ id: String, reply: VoiceReminders.Reply? = nil, token: FishSessionToken) async -> Int? {
        guard !closed, !Task.isCancelled else { return nil }
        var body: [String: Any] = ["id": id]
        if let reply {
            body["answer"] = reply.text
            body["saved"] = reply.saved
        }
        var request = URLRequest(url: host.appendingPathComponent("v1/fish/sessions/\(token.session_id)/reminders"))
        request.httpMethod = "POST"
        request.timeoutInterval = 5
        request.setValue("Bearer \(credential)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        guard let (_, response) = try? await PrivateHTTP.data(for: request) else { return nil }
        return (response as? HTTPURLResponse)?.statusCode
    }

    private func receiveLights(_ verdicts: [FishLightVerdict], token: FishSessionToken) {
        guard !closed, !navigationSilenced, token.lights_version == 2,
              lightsTask == nil, let verdict = verdicts.first else { return }
        lightsTask = Task {
            defer { lightsTask = nil }
            guard !closed, !navigationSilenced, !Task.isCancelled,
                  lightsDelivery.claim(verdict, transcripts: weatherFinal) else { return }
            var request = URLRequest(url: host.appendingPathComponent("v1/fish/sessions/\(token.session_id)/lights/ack"))
            request.httpMethod = "POST"
            request.timeoutInterval = 8
            request.setValue("Bearer \(credential)", forHTTPHeaderField: "Authorization")
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try? JSONSerialization.data(withJSONObject: ["id": verdict.id])
            _ = try? await PrivateHTTP.data(for: request)
        }
    }

    private func receiveWeather(_ verdicts: [WeatherVerdict], token: FishSessionToken) {
        guard !closed, !navigationSilenced, (token.weather_version == 1 || token.weather_version == 2),
              weatherInFlight == nil, let verdict = verdicts.first,
              !handledWeather.contains(verdict.id),
              let final = weatherFinal.matchingFinalID(verdict.ownerTurn, preservingPunctuation: true) else { return }
        weatherInFlight = verdict.id
        weatherTask = Task {
            guard await sendWeather(verdict.id, token: token) == 204,
                  weatherInFlight == verdict.id, !Task.isCancelled,
                  weatherFinal.matchingFinalID(verdict.ownerTurn, preservingPunctuation: true) == final else {
                if weatherInFlight == verdict.id, !Task.isCancelled { cancelWeather() }
                return
            }
            weatherTimeout = Task {
                do { try await Task.sleep(for: .seconds(18)) } catch { return }
                guard weatherInFlight == verdict.id else { return }
                weatherTask?.cancel()
                await finishWeather(verdict.id, answer: VoiceWeather.unavailable, token: token)
            }
            do {
                if let places = verdict.places, verdict.intent == nil, token.weather_version == 2 {
                    let readings = try await ContextualWeather(places: weather).fetch(places)
                    try Task.checkCancellation()
                    guard weatherInFlight == verdict.id else { return }
                    weatherTimeout?.cancel()
                    let status = await sendWeather(verdict.id, readings: readings, token: token)
                    if status == 204 { handledWeather.insert(verdict.id); cancelWeather() }
                    else if weatherInFlight == verdict.id { await finishWeather(verdict.id, answer: VoiceWeather.unavailable, token: token) }
                } else if let intent = verdict.intent {
                    let answer = try await weather.answer(intent)
                    try Task.checkCancellation()
                    guard weatherInFlight == verdict.id else { return }
                    weatherTimeout?.cancel()
                    await finishWeather(verdict.id, answer: answer, token: token)
                } else {
                    await finishWeather(verdict.id, answer: VoiceWeather.unavailable, token: token)
                }
            } catch is CancellationError {
                // A newer utterance or End superseded this lookup.
            } catch {
                guard !Task.isCancelled else { return }
                weatherTimeout?.cancel()
                await finishWeather(verdict.id, answer: VoiceWeather.failure(error), token: token)
            }
        }
    }

    private func finishWeather(_ id: String, answer: String, token: FishSessionToken) async {
        guard !closed, weatherInFlight == id else { return }
        handledWeather.insert(id)
        // The reply is idempotent. Retry a transport failure once while the
        // acknowledged turn is still current.
        if await sendWeather(id, answer: answer, token: token) == nil, weatherInFlight == id {
            _ = await sendWeather(id, answer: answer, token: token)
        }
        if weatherInFlight == id { cancelWeather() }
    }

    private func sendWeather(_ id: String, answer: String? = nil, readings: [WeatherReadings]? = nil, token: FishSessionToken) async -> Int? {
        guard !closed, !Task.isCancelled else { return nil }
        var body: [String: Any] = ["id": id]
        body["answer"] = answer
        body["readings"] = readings?.map(\.fields)
        var request = URLRequest(url: host.appendingPathComponent("v1/fish/sessions/\(token.session_id)/weather"))
        request.httpMethod = "POST"
        request.timeoutInterval = readings == nil ? 5 : 12
        request.setValue("Bearer \(credential)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        guard let data = try? JSONSerialization.data(withJSONObject: body) else { return nil }
        request.httpBody = data
        guard let (_, response) = try? await PrivateHTTP.data(for: request) else { return nil }
        return (response as? HTTPURLResponse)?.statusCode
    }

    private func cancelWeather() {
        weatherTask?.cancel()
        weatherTask = nil
        weatherTimeout?.cancel()
        weatherTimeout = nil
        weatherInFlight = nil
    }

    struct NavigationVerdict: Decodable, Equatable {
        let id: String
        let intent: String
        let destination: String?
        let option: Int?
        let ownerTurn: String?

        enum CodingKeys: String, CodingKey { case id, intent, destination, option, ownerTurn = "owner_turn" }
    }
    private struct PlaceMatch:Decodable { let matches:[Int]?;let ask:[Int]? }
    static func placeMatch(_ data:Data,count:Int) throws -> NavigationMatch {
        let reply=try JSONDecoder().decode(PlaceMatch.self,from:data)
        // The host numbers candidates from one; the router indexes from zero.
        func indices(_ numbers:[Int]) -> [Int] { numbers.map { $0-1 }.filter { (0..<count).contains($0) } }
        if let ask=reply.ask,!indices(ask).isEmpty { return .ask(indices(ask)) }
        guard let matches=reply.matches else { throw URLError(.cannotParseResponse) }
        return .matches(indices(matches))
    }
    /// Hosts that predate the longer list reject more than twelve places.
    static func candidateLimit(_ advertised:Int?) -> Int { min(max(advertised ?? 12,1),50) }
    func matchPlaces(_ query:String,_ all:[NavigationCandidate]) async throws -> NavigationMatch {
        guard !closed,let token else { throw CancellationError() }
        // Nearest first, so a shorter list keeps the same numbering.
        let candidates=Array(all.prefix(Self.candidateLimit(token.navigation_candidates)))
        var request=URLRequest(url:host.appendingPathComponent("v1/fish/sessions/\(token.session_id)/navigation/match"))
        request.httpMethod="POST";request.timeoutInterval=10
        request.setValue("Bearer \(credential)",forHTTPHeaderField:"Authorization")
        request.setValue("application/json",forHTTPHeaderField:"Content-Type")
        var body: [String: Any] = ["query": query, "candidates": candidates.map {
            ["name": $0.name, "town": $0.town, "miles": $0.miles] as [String: Any]
        }]
        body["id"] = navigationTurnID
        request.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (data,response)=try await PrivateHTTP.data(for:request)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw URLError(.badServerResponse) }
        return try Self.placeMatch(data,count:candidates.count)
    }
    private func transcript(id:String,identity:Participant.Identity,text:String) {
        guard !closed else { return }
        if identity==room.localParticipant.identity {
            lastUserSpeech=Date()
            if token?.navigation_version != nil { weatherFinal.started(id: id) }
        }
        session?.receiveFishTranscript(id:id,role:identity==room.localParticipant.identity ? "You":"Hermes",text:text)
    }
    private func updateState(_ state:String?) {
        guard !closed, !navigationSilenced else { return }
        switch state {
        case "speaking":session?.state = .speaking
        case "thinking":session?.state = .thinking
        case "idle","listening":session?.state = .listening
        default:break
        }
    }
    func setMuted(_ value:Bool,completion:((Bool)->Void)?=nil) {
        guard !closed,!muteChanging else { completion?(false);return }
        if systemManaged && session?.audioActivated != true {
            // CallKit has gated the engine off. Save the desired mute state;
            // activation applies it before capture starts, avoiding a hold cycle.
            session?.muted=value;session?.level=0;completion?(true);return
        }
        muteChanging=true
        Task {
            defer { muteChanging=false }
            do { try await room.localParticipant.setMicrophone(enabled:!value);guard !closed else { return };session?.muted=value;session?.level=0;completion?(true) }
            catch { guard !closed else { return };session?.error="The microphone could not be changed.";completion?(false) }
        }
    }
    struct DeferredResults: Decodable {
        let pending: Bool
        let ready: [String]
        let navigation: [NavigationVerdict]?
        let weather: [WeatherVerdict]
        let reminders: [ReminderVerdict]
        let lights: [FishLightVerdict]

        init(from decoder: Decoder) throws {
            enum Key: String, CodingKey { case pending, ready, navigation, weather, reminders, lights }
            let fields = try decoder.container(keyedBy: Key.self)
            pending = try fields.decode(Bool.self, forKey: .pending)
            ready = try fields.decode([String].self, forKey: .ready)
            navigation = try fields.decodeIfPresent([NavigationVerdict].self, forKey: .navigation)
            weather = (try? fields.decode([WeatherVerdict].self, forKey: .weather)) ?? []
            reminders = (try? fields.decode([ReminderVerdict].self, forKey: .reminders)) ?? []
            lights = (try? fields.decode([FishLightVerdict].self, forKey: .lights)) ?? []
        }
    }
    private func watchResults(_ token:FishSessionToken) {
        resultTask=Task { [weak self] in
            while !Task.isCancelled {
                // Poll quickly just after the owner finishes speaking so a
                // request for directions starts without a two second wait.
                let quick=(self?.promptPollUntil ?? .distantPast) > Date()
                do { try await Task.sleep(for:.milliseconds(quick ? 400:2000)) } catch { return }
                guard let self,!self.closed else { return }
                do {
                    var request=URLRequest(url:self.host.appendingPathComponent("v1/fish/sessions/\(token.session_id)/results"))
                    request.timeoutInterval=8;request.setValue("Bearer \(self.credential)",forHTTPHeaderField:"Authorization")
                    let (data,response)=try await PrivateHTTP.data(for:request)
                    let status=(response as? HTTPURLResponse)?.statusCode
                    if status==404 || status==410 { return }
                    guard status==200,!self.closed else { continue }
                    let results=try JSONDecoder().decode(DeferredResults.self,from:data)
                    await self.receiveNavigation(results.navigation ?? [])
                    guard !self.closed else { return }
                    self.receiveWeather(results.weather, token: token)
                    self.receiveReminders(results.reminders, token: token)
                    self.receiveLights(results.lights, token: token)
                    if results.pending || !results.ready.isEmpty {
                        try await self.room.localParticipant.publish(data:Data("{\"type\":\"user.activity\"}".utf8),options:DataPublishOptions(topic:"client-event",reliable:true))
                    }
                    if let marker = self.resultDelivery.take(results.ready, suspended: self.navigationSilenced,
                        listening: self.session?.state == .listening, quiet: Date().timeIntervalSince(self.lastUserSpeech)>2) {
                        let payload=try JSONSerialization.data(withJSONObject:["type":"user.message","text":marker,"audio":true])
                        try await self.room.localParticipant.publish(data:payload,options:DataPublishOptions(topic:"client-event",reliable:true))
                    }
                } catch {
                    guard !Task.isCancelled,!self.closed else { return }
                }
            }
        }
    }
    private func closeRemote(_ token:FishSessionToken) async {
        var request=URLRequest(url:host.appendingPathComponent("v1/fish/sessions/\(token.session_id)/end"));request.httpMethod="POST";request.timeoutInterval=10;request.setValue("Bearer \(credential)",forHTTPHeaderField:"Authorization")
        _ = try? await PrivateHTTP.data(for:request)
    }
    func end() {
        guard !closed else { return };closed=true;resultTask?.cancel();resultTask=nil;meter?.invalidate();meter=nil;observePlayback(nil)
        cancelWeather()
        reminderTask?.cancel()
        lightsTask?.cancel()
        if actionsOnly { return }
        let token=self.token
        Task {
            try? await room.localParticipant.publish(data:Data("{\"type\":\"user.hangup\"}".utf8),options:DataPublishOptions(topic:"client-event",reliable:true))
            await room.disconnect()
            if Self.currentAudioOwner==audioOwner {
                Self.currentAudioOwner=nil
                if systemManaged { try? AudioManager.shared.setEngineAvailability(.none) }
                AudioManager.shared.audioSession.isAutomaticConfigurationEnabled=true
            }
            if let token { await closeRemote(token) }
        }
    }
    nonisolated func room(_ room:Room,participant:Participant,didUpdateAttributes attributes:[String:String]) {
        Task { @MainActor [weak self] in self?.updateState(attributes["lk.agent.state"]) }
    }
    nonisolated func room(_ room:Room,didDisconnectWithError error:LiveKitError?) {
        Task { @MainActor [weak self] in
            guard let self,!closed else { return }
            session?.end();session?.error=error == nil ? "Fish session ended.":"Fish connection interrupted. Check the last request before repeating it."
        }
    }
    nonisolated func room(_ room:Room,participant:RemoteParticipant?,didReceiveData data:Data,forTopic topic:String,encryptionType:EncryptionType) {
        guard topic=="agent-event",let event=try? JSONSerialization.jsonObject(with:data) as? [String:Any] else { return }
        let kind=event["type"] as? String
        Task { @MainActor [weak self] in
            guard let self,!closed else { return }
            if kind=="session.ended" { session?.end() }
            if kind=="error" { session?.error="Fish reported a voice connection error." }
        }
    }
}

/// Claim only when audible. A paused poll leaves the server's ready marker
/// untouched; once sent, retain the existing no-replay-on-uncertainty policy.
@MainActor final class NavigationResultDelivery {
    private var delivered = Set<String>()
    func take(_ ready: [String], suspended: Bool, listening: Bool, quiet: Bool) -> String? {
        guard !suspended, listening, quiet,
              let marker = ready.first(where: { !delivered.contains($0) }) else { return nil }
        delivered.insert(marker)
        return marker
    }
}
