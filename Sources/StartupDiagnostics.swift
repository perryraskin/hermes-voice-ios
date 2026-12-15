import Foundation

/// Persist only closed-vocabulary startup events. A killed process leaves its last stage behind.
@MainActor final class StartupDiagnostics {
    enum Stage: String { case intent, activity, connection, permission, transport, microphone, listening, timeout, cancelled, retry }
    private struct Attempt: Codable {
        var id = UUID().uuidString
        var started = Date().timeIntervalSince1970
        var build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "0"
        var origin: String
        var stage: String
        var elapsed = 0
        var result = "pending"
    }
    private let key = "voice.startup.v1"
    private var uploading = false
    private var queue: [Attempt] {
        didSet { UserDefaults.standard.set(try? JSONEncoder().encode(queue), forKey: key) }
    }
    init() {
        let data = UserDefaults.standard.data(forKey: key) ?? Data()
        queue = (try? JSONDecoder().decode([Attempt].self, from: data)) ?? []
        if queue.last?.result == "pending" {
            queue[queue.count - 1].result = "interrupted"
        }
    }
    var canRetry: Bool {
        guard let attempt = queue.last, attempt.result == "pending" else { return false }
        return attempt.stage == Stage.timeout.rawValue || attempt.stage == Stage.microphone.rawValue
    }
    func begin(_ stage: Stage) {
        if queue.last?.result == "pending" { finish("cancelled") }
        queue = Array(queue.suffix(39)) + [Attempt(origin: stage.rawValue, stage: stage.rawValue)]
    }
    func mark(_ stage: Stage) {
        guard var attempt = queue.last, attempt.result == "pending" else { return }
        attempt.stage = stage.rawValue
        attempt.elapsed = min(600000, max(0, Int((Date().timeIntervalSince1970 - attempt.started) * 1000)))
        queue[queue.count - 1] = attempt
    }
    func finish(_ result: String) {
        guard queue.last?.result == "pending" else { return }
        queue[queue.count - 1].result = result
    }
    func flush(_ session: VoiceSession) {
        guard !uploading, !session.token.isEmpty, let host = try? session.baseURL() else { return }
        let events = queue.filter { $0.result != "pending" }
        guard !events.isEmpty else { return }
        var request = URLRequest(url: host.appendingPathComponent("v1/startup"))
        request.httpMethod = "POST"
        request.httpBody = try? JSONEncoder().encode(events)
        request.timeoutInterval = 5
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("Bearer \(session.token)", forHTTPHeaderField: "Authorization")
        uploading = true
        Task {
            defer { uploading = false }
            guard let (_, response) = try? await PrivateHTTP.data(for: request),
                  (response as? HTTPURLResponse)?.statusCode == 204 else { return }
            let sent = Set(events.map(\.id))
            queue.removeAll { sent.contains($0.id) }
            flush(session)
        }
    }
}
