import MapKit
import CoreLocation
import AVFoundation
import UIKit

/// What the owner meant, as read by the voice model on the host. The app never
/// matches wording itself: any phrasing that means "navigate there" arrives here.
enum NavigationIntent: Equatable {
    case directions(String), choice(Int), cancel
    init?(kind: String, destination: String?, option: Int?) {
        switch kind {
        case "directions":
            guard let place = destination?.trimmingCharacters(in: .whitespacesAndNewlines), !place.isEmpty else { return nil }
            self = .directions(place)
        case "choice":
            guard let option, option >= 1 else { return nil }
            self = .choice(option - 1)
        case "cancel": self = .cancel
        default: return nil
        }
    }
}
struct NavigationCandidate: Equatable { let name: String; let town: String; let miles: Double }
/// Indices into the candidates, which are ordered nearest first.
enum NavigationMatch: Equatable { case matches([Int]), ask([Int]) }

struct NavigationDirections {
    let origin: CLLocationCoordinate2D
    let destination: MKMapItem

    private var destinationCoordinate: String {
        let coordinate = destination.location.coordinate
        return "\(coordinate.latitude),\(coordinate.longitude)"
    }

    var iPhoneURL: URL? {
        guard let placeID = destination.identifier?.rawValue else { return nil }
        var url = URLComponents(string: "https://maps.apple.com/directions")!
        url.queryItems = [
            URLQueryItem(name: "source", value: "\(origin.latitude),\(origin.longitude)"),
            URLQueryItem(name: "destination", value: destinationCoordinate),
            URLQueryItem(name: "destination-place-id", value: placeID),
            URLQueryItem(name: "mode", value: "driving"),
            URLQueryItem(name: "start", value: "3"),
        ]
        return url.url!
    }

    var carPlayFallbackURL: URL {
        var url = URLComponents(string: "maps://")!
        url.queryItems = [
            URLQueryItem(name: "daddr", value: destinationCoordinate),
            URLQueryItem(name: "dirflg", value: "d"),
        ]
        return url.url!
    }
}

/// One router per shared voice session. Only host verdicts on completed owner turns enter here.
@MainActor final class VoiceNavigation {
    typealias Search = (String, CLLocation) async throws -> [MKMapItem]
    typealias Match = (String, [NavigationCandidate]) async throws -> NavigationMatch
    private let location: () async throws -> CLLocation
    private let search: Search
    private let match: Match
    private let open: (NavigationDirections) async -> Bool
    private let say: (String) async -> Void
    var prepare: () -> Bool = { true }
    var finish: () async -> Void = {}
    private(set) var prompting = false
    private var seen = Set<String>()
    private var choices: [MKMapItem] = []
    private var choiceOrigin: CLLocation?
    private var work: Task<Void, Never>?
    private var generation = UUID()

    init(location: @escaping () async throws -> CLLocation, search: @escaping Search, match: @escaping Match,
         open: @escaping (NavigationDirections) async -> Bool, say: @escaping (String) async -> Void) {
        self.location = location; self.search = search; self.match = match; self.open = open; self.say = say
    }
    static func live(match: @escaping Match, open: @escaping (NavigationDirections) async -> Bool = NavigationMaps.open,
                     say: @escaping (String) async -> Void) -> VoiceNavigation {
        let locator = NavigationLocation()
        return VoiceNavigation(location: { try await locator.current() }, search: searchPlaces, match: match,
                               open: open, say: say)
    }
    /// Apple's search returns a sample of the matches in a region, not all of them, so one
    /// wide search can omit the branch next door. Search every distance and merge.
    static let searchWidths: [CLLocationDistance] = [5000, 12000, 24000, 40000]
    static func searchPlaces(_ query: String, _ origin: CLLocation) async throws -> [MKMapItem] {
        try await searchPlaces(query, origin, within: searchRegion)
    }
    static func searchPlaces(_ query: String, _ origin: CLLocation,
                             within region: @escaping (String, CLLocation, CLLocationDistance) async throws -> [MKMapItem]) async throws -> [MKMapItem] {
        try Task.checkCancellation()
        let tasks = searchWidths.map { width in Task { @MainActor in try Task.checkCancellation(); return try await region(query, origin, width) } }
        var found: [MKMapItem] = [], seen = Set<String>(), failure: Error?, answered = false
        for task in tasks {
            do {
                // A superseded request stops every search it started.
                let items = try await withTaskCancellationHandler { try await task.value } onCancel: { tasks.forEach { $0.cancel() } }
                for item in items {
                    let place = item.location.coordinate
                    let key = item.identifier?.rawValue ?? "\(item.name ?? "")|\((place.latitude * 10000).rounded())|\((place.longitude * 10000).rounded())"
                    if seen.insert(key).inserted { found.append(item) }
                }
                answered = true
            } catch { failure = error }
        }
        try Task.checkCancellation()
        if !answered, let failure { throw failure }
        return found
    }
    static func searchRegion(_ query: String, _ origin: CLLocation, _ width: CLLocationDistance) async throws -> [MKMapItem] {
        let request = MKLocalSearch.Request()
        request.naturalLanguageQuery = query
        request.region = MKCoordinateRegion(center: origin.coordinate, latitudinalMeters: width, longitudinalMeters: width)
        request.regionPriority = .required
        try Task.checkCancellation()
        let search = MKLocalSearch(request: request)
        // Starting, finishing and cancelling all happen on the main actor, so a cancel
        // can never fall between the check and the start and be lost.
        var waiting: CheckedContinuation<[MKMapItem], Error>?
        func finish(_ result: Result<[MKMapItem], Error>) { waiting?.resume(with: result); waiting = nil }
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                guard !Task.isCancelled else { continuation.resume(throwing: CancellationError()); return }
                waiting = continuation
                search.start { response, error in
                    Task { @MainActor in finish(response.map { .success($0.mapItems) } ?? .failure(error ?? NavigationFailure.location)) }
                }
            }
        } onCancel: {
            Task { @MainActor in search.cancel(); finish(.failure(CancellationError())) }
        }
    }
    private static func meters(_ item: MKMapItem, from origin: CLLocation) -> CLLocationDistance {
        CLLocation(latitude: item.location.coordinate.latitude, longitude: item.location.coordinate.longitude).distance(from: origin)
    }
    /// Returns false for a verdict already handled or one arriving during a prompt.
    @discardableResult func receive(_ intent: NavigationIntent, id: String) -> Bool {
        guard !prompting, seen.insert(id).inserted else { return false }
        if seen.count > 256 { seen = [id] }
        guard prepare() else { return false }
        let origin = choiceOrigin
        var place: MKMapItem?
        if case .choice(let index) = intent, choices.indices.contains(index) { place = choices[index] }
        clearRequest()
        let epoch = generation
        switch intent {
        case .cancel:
            work = Task { await prompt("Navigation cancelled.") }
        case .directions(let query):
            work = Task { [weak self] in
                guard let self else { return }
                do {
                    guard generation == epoch, !Task.isCancelled else { return }
                    let origin = try await location()
                    let found = try await search(query, origin)
                    guard generation == epoch, !Task.isCancelled else { return }
                    let sorted = Array(found.filter { CLLocationCoordinate2DIsValid($0.location.coordinate) }
                        .sorted { Self.meters($0, from: origin) < Self.meters($1, from: origin) }.prefix(50))
                    guard !sorted.isEmpty else {
                        await prompt("I couldn't find that place nearby. Please say the destination and town.")
                        return
                    }
                    let candidates = sorted.map {
                        NavigationCandidate(name: $0.name ?? "Place", town: $0.addressRepresentations?.cityName ?? "",
                                            miles: (Self.meters($0, from: origin) / 160.9344).rounded() / 10)
                    }
                    let verdict: NavigationMatch
                    do { verdict = try await match(query, candidates) } catch {
                        guard generation == epoch, !Task.isCancelled else { return }
                        await prompt("I found places in Maps, but couldn't check which one you meant.")
                        return
                    }
                    guard generation == epoch, !Task.isCancelled else { return }
                    switch verdict {
                    case .matches(let indices):
                        // Branches of the requested place: the list is nearest first.
                        if let nearest = indices.filter({ sorted.indices.contains($0) }).min() {
                            await route(sorted[nearest], from: origin, epoch: epoch)
                        } else {
                            await prompt("I couldn't find that place nearby. Please say the destination and town.")
                        }
                    case .ask(let indices):
                        let options = indices.filter { sorted.indices.contains($0) }.prefix(3)
                        guard !options.isEmpty else {
                            await prompt("I couldn't find that place nearby. Please say the destination and town.")
                            return
                        }
                        choices = options.map { sorted[$0] }
                        choiceOrigin = origin
                        let labels = options.enumerated().map { index, option in
                            let town = candidates[option].town
                            return "\(index + 1), \(candidates[option].name)\(town.isEmpty ? "" : " in " + town)"
                        }.joined(separator: "; ")
                        // The host alone decides how long these stay answerable.
                        await prompt("Which place did you mean? \(labels).")
                    }
                } catch {
                    guard generation == epoch, !Task.isCancelled else { return }
                    switch error as? NavigationFailure {
                    case .permission:
                        await prompt("Allow Hermes to use your location in iPhone Settings, then ask again.")
                    case .location:
                        await prompt("I couldn't get your current location. Try again when location is available.")
                    case nil:
                        await prompt("I couldn't search Maps right now. Please try again.")
                    }
                }
            }
        case .choice:
            if let place, let origin {
                work = Task { await route(place, from: origin, epoch: epoch) }
            } else {
                work = Task { await prompt("I no longer have those places. Ask for directions again.") }
            }
        }
        return true
    }
    private func prompt(_ text: String) async {
        guard !Task.isCancelled else { return }
        let epoch = generation
        prompting = true
        await say(text)
        if generation == epoch { prompting = false }
    }
    private func route(_ item: MKMapItem, from origin: CLLocation, epoch: UUID) async {
        guard epoch == generation, !Task.isCancelled else { return }
        let directions = NavigationDirections(origin: origin.coordinate, destination: item)
        await finish()
        guard epoch == generation, !Task.isCancelled else { return }
        let success = await open(directions)
        guard epoch == generation else { return }
        if success {
            await prompt("Opened driving directions to \(item.name ?? "your destination").")
        } else {
            await prompt("I couldn't open driving directions in Apple Maps from this session.")
        }
    }
    private func clearRequest() {
        generation = UUID()
        work?.cancel()
        work = nil
        choices = []
        choiceOrigin = nil
    }

    func reset() {
        clearRequest()
        prompting = false
        seen.removeAll()
    }
}

enum NavigationFailure: Error { case permission, location }

@MainActor final class NavigationLocation: NSObject, @preconcurrency CLLocationManagerDelegate {
    private let manager = CLLocationManager()
    private var continuation: CheckedContinuation<CLLocation, Error>?
    private var timeout: Task<Void, Never>?
    override init() { super.init(); manager.delegate = self; manager.desiredAccuracy = kCLLocationAccuracyHundredMeters }
    func current() async throws -> CLLocation {
        finish(.failure(NavigationFailure.location))
        return try await withCheckedThrowingContinuation { continuation in
            self.continuation = continuation
            timeout = Task { [weak self] in
                try? await Task.sleep(for: .seconds(15))
                guard !Task.isCancelled else { return }
                guard let self else { return }
                let failure: NavigationFailure = manager.authorizationStatus == .notDetermined ? .permission : .location
                finish(.failure(failure))
            }
            switch manager.authorizationStatus {
            case .notDetermined: manager.requestWhenInUseAuthorization()
            case .authorizedAlways, .authorizedWhenInUse: manager.requestLocation()
            default: finish(.failure(NavigationFailure.permission))
            }
        }
    }
    func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        guard continuation != nil else { return }
        switch manager.authorizationStatus {
        case .authorizedAlways, .authorizedWhenInUse: manager.requestLocation()
        case .denied, .restricted: finish(.failure(NavigationFailure.permission))
        default: break
        }
    }
    func locationManager(_ manager: CLLocationManager, didUpdateLocations locations: [CLLocation]) {
        guard let location = locations.last, location.horizontalAccuracy >= 0, abs(location.timestamp.timeIntervalSinceNow) < 30 else { return }
        finish(.success(location))
    }
    func locationManager(_ manager: CLLocationManager, didFailWithError error: Error) { finish(.failure(NavigationFailure.location)) }
    private func finish(_ result: Result<CLLocation, Error>) {
        timeout?.cancel(); timeout = nil
        let pending = continuation; continuation = nil; pending?.resume(with: result)
    }
}

@MainActor enum NavigationMaps {
    typealias NativeOpen = @MainActor (MKMapItem, [String: Any], UIScene?) async -> Bool
    static weak var scene: UIScene?

    static func open(_ directions: NavigationDirections) async -> Bool {
        await open(directions, carPlayScene: scene, nativeOpen: { item, options, scene in
            await withCheckedContinuation { continuation in
                item.openInMaps(launchOptions: options, from: scene) { continuation.resume(returning: $0) }
            }
        }, openURL: { url, scene in
            if let scene {
                return await withCheckedContinuation { continuation in
                    scene.open(url, options: nil) { continuation.resume(returning: $0) }
                }
            }
            return await UIApplication.shared.open(url, options: [.universalLinksOnly: true])
        })
    }

    static func open(_ directions: NavigationDirections, carPlayScene: UIScene?, nativeOpen: NativeOpen,
                     openURL: (URL, UIScene?) async -> Bool) async -> Bool {
        let options = [MKLaunchOptionsDirectionsModeKey: MKLaunchOptionsDirectionsModeDriving]
        // The original search result carries the branch's name, coordinate, and any Apple place identity.
        if let carPlayScene {
            if await nativeOpen(directions.destination, options, carPlayScene) { return true }
            // Preserve the scene handoff for head units that reject the named MapKit request.
            if await openURL(directions.carPlayFallbackURL, carPlayScene) { return true }
        }
        if let url = directions.iPhoneURL, await openURL(url, nil) {
            return true
        }
        // A coordinate-only link has no place identity. Use the map item on the phone in that case.
        return await nativeOpen(directions.destination, options, nil)
    }
}

/// Owns navigation-only speech. The transport's synchronous engine barrier stops
/// capture before AVSpeechSynthesizer can play outside LiveKit's echo canceller.
@MainActor final class NavigationSpeech: NSObject, AVSpeechSynthesizerDelegate, AVAudioPlayerDelegate {
    private var player: AVAudioPlayer?
    private let synthesizer = AVSpeechSynthesizer()
    private var completion: CheckedContinuation<Void, Never>?
    private var utterance: AVSpeechUtterance?
    private var standalone = false
    override init() { super.init(); synthesizer.delegate = self }
    func speak(_ text: String, standalone: Bool, audio: Data? = nil) async {
        stop()
        self.standalone = standalone
        do {
            if standalone {
                // The short handoff receipt shares audio with Maps and whatever
                // the driver was already listening to.
                try AVAudioSession.sharedInstance().setCategory(.playback, mode: .spokenAudio, options: .mixWithOthers)
            }
            try AVAudioSession.sharedInstance().setActive(true)
        } catch { self.standalone = false; return }
        await withCheckedContinuation { continuation in
            completion = continuation
            if let audio, let spoken = try? AVAudioPlayer(data: audio) {
                player = spoken
                spoken.delegate = self
                if spoken.play() { return }
                player = nil
            }
            let speech = AVSpeechUtterance(string: text)
            utterance = speech
            synthesizer.speak(speech)
        }
    }
    func stop() {
        player?.stop()
        synthesizer.stopSpeaking(at: .immediate)
        complete()
    }
    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        Task { @MainActor in if self.player === player { self.complete() } }
    }
    nonisolated func audioPlayerDecodeErrorDidOccur(_ player: AVAudioPlayer, error: Error?) {
        Task { @MainActor in if self.player === player { self.complete() } }
    }
    private func complete() {
        player = nil
        utterance = nil
        if standalone {
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
            standalone = false
        }
        let pending = completion; completion = nil; pending?.resume()
    }
    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        Task { @MainActor in if self.utterance === utterance { self.complete() } }
    }
    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        Task { @MainActor in if self.utterance === utterance { self.complete() } }
    }
}

/// Controllable production lifecycle; tests hold speech and disconnect at their
/// real completion boundaries without a network, microphone or Maps launch.
@MainActor final class NavigationAudioCoordinator {
    var silence: () -> Bool = { false }
    var resume: () -> Void = {}
    var disconnect: () async -> Void = {}
    var speak: (String, Bool) async -> Void = { _, _ in }
    private(set) var suspended = false
    private(set) var ended = false
    private var generation = UUID()
    func prepare() -> Bool {
        guard silence() else { return false }
        suspended = true; ended = false
        return true
    }
    func prompt(_ text: String) async {
        let epoch = generation
        await speak(text, ended)
        guard epoch == generation else { return }
        if !ended { resume() }
        suspended = false
    }
    /// The local barrier is awaited; remote cleanup is retained by its own task.
    static func teardown(disconnect: () async -> Void, quiesce: () -> Void,
                         closeRemote: @escaping @MainActor () async -> Void) async {
        await disconnect()
        quiesce()
        let background = UIApplication.shared.beginBackgroundTask(withName: "Close navigation voice session")
        Task {
            await closeRemote()
            if background != .invalid { UIApplication.shared.endBackgroundTask(background) }
        }
    }
    func finish() async {
        let epoch = generation
        await disconnect()
        if epoch == generation { ended = true }
    }
    func cancel() {
        generation = UUID()
        suspended = false
    }
}
