import Foundation
import WatchConnectivity

final class WatchRelay: NSObject, WCSessionDelegate {
    static let shared = WatchRelay()

    private let live = WatchLiveBridge()

    private var observer: NSObjectProtocol?

    private func publishSettings() {
        let defaults = UserDefaults.standard
        let settings = ["host": defaults.string(forKey: "host") ?? "",
                        "token": CredentialStore.read(),
                        "provider": defaults.string(forKey: VoiceProvider.preferenceKey) ?? VoiceProvider.preferred.rawValue,
                        "voice": defaults.string(forKey: FishVoice.preferenceKey) ?? ""]
        let session = WCSession.default
        if session.activationState == .activated, session.isWatchAppInstalled,
           session.applicationContext as? [String: String] != settings {
            try? session.updateApplicationContext(settings)
        }
    }

    func sessionWatchStateDidChange(_ session: WCSession) { publishSettings() }

    func activate() {
        guard WCSession.isSupported() else { return }
        observer = NotificationCenter.default.addObserver(forName: UserDefaults.didChangeNotification, object: nil, queue: .main) { [weak self] _ in self?.publishSettings() }
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    func session(_ session: WCSession, didReceiveMessage message: [String: Any],
                 replyHandler: @escaping ([String: Any]) -> Void) {
        Task { @MainActor in
            if let operation = message["live"] as? String {
                replyHandler(await live.exchange(operation, message: message))
                return
            }
            do {
                let voice = SharedRuntime.session
                guard !voice.token.isEmpty else {
                    replyHandler(["error": "Pair Hermes on your iPhone first."])
                    return
                }
                var request = URLRequest(url: try voice.baseURL().appendingPathComponent("v1/watch/turn"))
                request.httpMethod = "POST"
                request.timeoutInterval = 95
                request.setValue("Bearer " + voice.token, forHTTPHeaderField: "Authorization")
                request.setValue("application/json", forHTTPHeaderField: "Content-Type")
                request.httpBody = try JSONSerialization.data(withJSONObject: message)
                let (data, response) = try await URLSession.shared.data(for: request)
                guard (response as? HTTPURLResponse)?.statusCode == 200,
                      let result = try JSONSerialization.jsonObject(with: data) as? [String: String],
                      let reply = result["reply"] else { throw URLError(.badServerResponse) }
                replyHandler(["reply": reply])
            } catch {
                replyHandler(["error": "Reply unavailable. Check Hermes on your iPhone before repeating a request."])
            }
        }
    }

    func session(_ session: WCSession, activationDidCompleteWith activationState: WCSessionActivationState, error: Error?) { publishSettings() }
    func sessionDidBecomeInactive(_ session: WCSession) {}
    func sessionDidDeactivate(_ session: WCSession) { session.activate() }
}
