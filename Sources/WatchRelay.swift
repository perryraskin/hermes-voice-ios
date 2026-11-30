import Foundation
import WatchConnectivity

final class WatchRelay: NSObject, WCSessionDelegate {
    static let shared = WatchRelay()

    private let live = WatchLiveBridge()

    func activate() {
        guard WCSession.isSupported() else { return }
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

    func session(_ session: WCSession, activationDidCompleteWith activationState: WCSessionActivationState, error: Error?) {}
    func sessionDidBecomeInactive(_ session: WCSession) {}
    func sessionDidDeactivate(_ session: WCSession) { session.activate() }
}
