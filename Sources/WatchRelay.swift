import Foundation
import Security
import WatchConnectivity

final class WatchRelay: NSObject, WCSessionDelegate {
    static let shared = WatchRelay()

    private let live = WatchLiveBridge()

    private var observer: NSObjectProtocol?

    /// The wrist-only route the host has published, kept so an offline launch doesn't erase it.
    private static let routeQuery: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                                                    kSecAttrService as String: "com.perryraskin.hermes.voice",
                                                    kSecAttrAccount as String: "watch-route"]

    private static func storedRoute() -> [String: String] {
        var query = routeQuery
        query[kSecReturnData as String] = true
        var result: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess, let data = result as? Data else { return [:] }
        return (try? JSONDecoder().decode([String: String].self, from: data)) ?? [:]
    }

    /// Only a definite answer from the host replaces the stored route; a failed request changes nothing.
    @MainActor private func refreshRoute() async {
        let voice = SharedRuntime.session
        guard !voice.token.isEmpty, let host = try? voice.baseURL() else { return }
        var request = URLRequest(url: host.appendingPathComponent("v1/watch/route"))
        request.setValue("Bearer " + voice.token, forHTTPHeaderField: "Authorization")
        guard let (data, response) = try? await PrivateHTTP.data(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200,
              let route = try? JSONDecoder().decode([String: String].self, from: data),
              route != Self.storedRoute() else { return }
        SecItemDelete(Self.routeQuery as CFDictionary)
        if !route.isEmpty, let value = try? JSONEncoder().encode(route) {
            var item = Self.routeQuery
            item[kSecValueData as String] = value
            item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
            SecItemAdd(item as CFDictionary, nil)
        }
        publishSettings()
    }

    private func publishSettings() {
        let defaults = UserDefaults.standard
        let route = Self.storedRoute()
        let selected = defaults.string(forKey: VoiceProvider.preferenceKey) ?? VoiceProvider.preferred.rawValue
        let settings = ["host": defaults.string(forKey: "host") ?? "",
                        "token": CredentialStore.read(),
                        "watchHost": route["host"] ?? "",
                        "watchToken": route["token"] ?? "",
                        "provider": selected == VoiceProvider.jarvis.rawValue ? VoiceProvider.fish.rawValue : (selected == VoiceProvider.alder.rawValue ? VoiceProvider.gptLive.rawValue : selected),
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

    func session(_ session: WCSession, activationDidCompleteWith activationState: WCSessionActivationState, error: Error?) {
        publishSettings()
        Task { @MainActor in await self.refreshRoute() }
    }
    func sessionDidBecomeInactive(_ session: WCSession) {}
    func sessionDidDeactivate(_ session: WCSession) { session.activate() }
}
