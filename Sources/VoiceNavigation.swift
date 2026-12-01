import MapKit
import CoreLocation
import AVFoundation
import UIKit

/// One router per shared voice session. Only completed owner transcripts enter here.
@MainActor final class VoiceNavigation {
    typealias Search = (String, CLLocation) async throws -> [MKMapItem]
    private let location: () async throws -> CLLocation
    private let search: Search
    private let open: (URL) async -> Bool
    private let say: (String) async -> Void
    var prepare: () -> Bool = { true }
    var finish: () async -> Void = {}
    private(set) var prompting = false
    private var seen = Set<String>()
    private var choices: [MKMapItem] = []
    private var choiceOrigin: CLLocation?
    private var expires = Date.distantPast
    private var work: Task<Void, Never>?
    private var generation = UUID()

    init(location: @escaping () async throws -> CLLocation, search: @escaping Search,
         open: @escaping (URL) async -> Bool, say: @escaping (String) async -> Void) {
        self.location = location; self.search = search; self.open = open; self.say = say
    }
    static func live(open: @escaping (URL) async -> Bool = NavigationMaps.open, say: @escaping (String) async -> Void) -> VoiceNavigation {
        let locator = NavigationLocation()
        return VoiceNavigation(location: { try await locator.current() }, search: searchPlaces,
                               open: open, say: say)
    }
    static func destination(_ text: String) -> String? {
        let pattern = #"^\s*(?:please\s+)?(?:take me to|get me directions (?:to|for))\s+(.+?)\s*[.!?]*$"#
        guard let expression = try? NSRegularExpression(pattern: pattern, options: .caseInsensitive),
              let match = expression.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)),
              let range = Range(match.range(at: 1), in: text) else { return nil }
        let query = String(text[range]).trimmingCharacters(in: .whitespacesAndNewlines)
        return query.isEmpty ? nil : query
    }
    static func normalized(_ name: String) -> String {
        let words = name.folding(options: [.diacriticInsensitive, .caseInsensitive], locale: Locale(identifier: "en_US"))
            .components(separatedBy: CharacterSet.alphanumerics.inverted).filter { !$0.isEmpty }
            .map { $0 == "rehab" ? "rehabilitation" : $0 }
        return (words.first == "the" ? Array(words.dropFirst()) : words).joined(separator: " ")
    }
    static func searchPlaces(_ query: String, _ origin: CLLocation) async throws -> [MKMapItem] {
        let request = MKLocalSearch.Request()
        request.naturalLanguageQuery = query
        request.region = MKCoordinateRegion(center: origin.coordinate, latitudinalMeters: 40000, longitudinalMeters: 40000)
        request.regionPriority = .required
        return try await MKLocalSearch(request: request).start().mapItems
    }
    @discardableResult func receive(_ text: String, id: String) -> Bool {
        guard !prompting else { return true }
        let query = Self.destination(text)
        let answer = text.lowercased().components(separatedBy: CharacterSet.alphanumerics.inverted)
            .filter { !$0.isEmpty }.joined(separator: " ")
        let option = ["directions option one": 0, "directions option 1": 0,
                      "directions option two": 1, "directions option 2": 1,
                      "directions option three": 2, "directions option 3": 2][answer]
        let cancel = answer == "cancel directions"
        guard query != nil || option != nil || cancel else {
            clearRequest()
            return false
        }
        guard seen.insert(id).inserted else { return true }
        if seen.count > 256 { seen = [id] }
        guard prepare() else { return true }
        let origin = choiceOrigin
        let place = option.flatMap { index in
            Date() < expires && choices.indices.contains(index) ? choices[index] : nil
        }
        clearRequest()
        let epoch = generation
        if cancel {
            work = Task { await prompt("Navigation cancelled.") }
        } else if let query {
            work = Task { [weak self] in
                guard let self else { return }
                do {
                    guard generation == epoch, !Task.isCancelled else { return }
                    let origin = try await location()
                    let found = try await search(query, origin)
                    guard generation == epoch, !Task.isCancelled else { return }
                    let sorted = found.filter { CLLocationCoordinate2DIsValid($0.location.coordinate) }.sorted {
                        CLLocation(latitude: $0.location.coordinate.latitude, longitude: $0.location.coordinate.longitude).distance(from: origin) <
                        CLLocation(latitude: $1.location.coordinate.latitude, longitude: $1.location.coordinate.longitude).distance(from: origin)
                    }
                    let exact = sorted.filter { Self.normalized($0.name ?? "") == Self.normalized(query) }
                    let candidates = exact.isEmpty ? sorted : exact
                    var names = Set<String>()
                    let groups = candidates.filter { names.insert(Self.normalized($0.name ?? "")).inserted }
                    if !exact.isEmpty, let first = groups.first { await route(first, from: origin, epoch: epoch) }
                    else if groups.isEmpty { await prompt("I couldn't find that place nearby. Please say the destination and town.") }
                    else {
                        choices = Array(groups.prefix(3)); expires = .distantPast
                        choiceOrigin = origin
                        let labels = choices.enumerated().map { index, item in
                            let name = item.name ?? "Place"
                            let address = item.addressRepresentations?.cityName
                            return "\(index + 1), \(name)\(address.map { " in " + $0 } ?? "")"
                        }.joined(separator: "; ")
                        await prompt("Which place did you mean? \(labels). Say directions option followed by its number.")
                        if generation == epoch { expires = Date().addingTimeInterval(30) }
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
        } else if let place, let origin {
            work = Task { await route(place, from: origin, epoch: epoch) }
        } else {
            work = Task { await prompt("I don't have that directions option. Ask for directions again.") }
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
        let coordinate = item.location.coordinate
        var url = URLComponents(string: "https://maps.apple.com/directions")!
        url.queryItems = [URLQueryItem(name: "source", value: "\(origin.coordinate.latitude),\(origin.coordinate.longitude)"),
                          URLQueryItem(name: "destination", value: "\(coordinate.latitude),\(coordinate.longitude)"),
                          URLQueryItem(name: "mode", value: "driving"), URLQueryItem(name: "start", value: "3")]
        await finish()
        guard epoch == generation, !Task.isCancelled else { return }
        let success = await open(url.url!)
        guard epoch == generation else { return }
        if !success { await prompt("I couldn't open driving directions in Apple Maps from this session.") }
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
    static weak var scene: UIScene?
    static func open(_ url: URL) async -> Bool {
        if let scene {
            return await withCheckedContinuation { continuation in
                let options = UIScene.OpenExternalURLOptions(); options.universalLinksOnly = true
                scene.open(url, options: options) { continuation.resume(returning: $0) }
            }
        }
        return await UIApplication.shared.open(url, options: [.universalLinksOnly: true])
    }
}

/// Owns navigation-only speech. The transport's synchronous engine barrier stops
/// capture before AVSpeechSynthesizer can play outside LiveKit's echo canceller.
@MainActor final class NavigationSpeech: NSObject, AVSpeechSynthesizerDelegate {
    private let synthesizer = AVSpeechSynthesizer()
    private var completion: CheckedContinuation<Void, Never>?
    private var utterance: AVSpeechUtterance?
    private var standalone = false
    override init() { super.init(); synthesizer.delegate = self }
    func speak(_ text: String, standalone: Bool) async {
        stop()
        self.standalone = standalone
        do {
            if standalone { try AVAudioSession.sharedInstance().setCategory(.playback, mode: .spokenAudio) }
            try AVAudioSession.sharedInstance().setActive(true)
        } catch { self.standalone = false; return }
        await withCheckedContinuation { continuation in
            completion = continuation
            let speech = AVSpeechUtterance(string: text)
            utterance = speech
            synthesizer.speak(speech)
        }
    }
    func stop() {
        synthesizer.stopSpeaking(at: .immediate)
        complete()
    }
    private func complete() {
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
