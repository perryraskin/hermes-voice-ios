import Foundation

/// The watch clocks the bridge with microphone packets, including silence.
final class WatchLiveBridge {
    private var socket: URLSessionWebSocketTask?
    private var sessionID = ""
    private var audio = Data()
    private var revision = 0
    private var state = "Connecting…"
    private var idleTimer: Task<Void, Never>?

    @MainActor func exchange(_ operation: String, message: [String: Any]) async -> [String: Any] {
        guard let id = message["id"] as? String else { return ["error": "Missing session."] }
        do {
            if operation == "start" {
                close()
                let voice = SharedRuntime.session
                guard !voice.token.isEmpty else { return ["error": "Pair Hermes on your iPhone first."] }
                var parts = URLComponents(url: try voice.baseURL().appendingPathComponent("v1/stream"), resolvingAgainstBaseURL: false)!
                parts.scheme = "wss"
                parts.queryItems = [URLQueryItem(name: "audio", value: "pcm_24000")]
                var request = URLRequest(url: parts.url!)
                request.setValue("Bearer " + voice.token, forHTTPHeaderField: "Authorization")
                let stream = URLSession.shared.webSocketTask(with: request)
                sessionID = id
                socket = stream
                revision = 0
                state = "Connecting…"
                stream.resume()
                Task { await receive(stream) }
            }
            guard sessionID == id, let stream = socket else { return ["error": "Conversation disconnected."] }
            if operation == "end" { close(); return [:] }
            idleTimer?.cancel()
            idleTimer = Task { @MainActor in
                try? await Task.sleep(nanoseconds: 12_000_000_000)
                if !Task.isCancelled, self.socket === stream { self.close() }
            }
            if let bytes = message["mic"] as? Data, state != "Connecting…" {
                let value = ["type": "audio", "audio": bytes.base64EncodedString()]
                let json = try JSONEncoder().encode(value)
                try await stream.send(.string(String(decoding: json, as: UTF8.self)))
            }
            guard socket === stream else { return ["error": "Conversation ended."] }
            let count = min(32000, audio.count) & ~1
            let packet = Data(audio.prefix(count))
            audio.removeFirst(count)
            return ["audio": packet, "revision": revision, "state": state]
        } catch {
            if sessionID == id { close() }
            return ["error": "Live connection failed. Check Hermes on your iPhone."]
        }
    }

    @MainActor private func receive(_ stream: URLSessionWebSocketTask) async {
        defer { if socket === stream { close() } }
        do {
            while socket === stream {
                let message = try await stream.receive()
                guard socket === stream else { return }
                guard case .string(let json) = message,
                      let event = try JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any] else { continue }
                switch event["type"] as? String {
                case "ready", "done": state = "Listening"
                case "committed": state = "Thinking…"
                case "interrupted":
                    audio.removeAll()
                    revision += 1
                    state = "Listening"
                case "pcm_audio":
                    if let encoded = event["audio"] as? String, let bytes = Data(base64Encoded: encoded) {
                        audio.append(bytes)
                        guard audio.count < 4_800_000 else { return }
                    }
                case "error": return
                default: break
                }
            }
        } catch { return }
    }

    @MainActor private func close() {
        idleTimer?.cancel()
        socket?.cancel(with: .normalClosure, reason: nil)
        socket = nil
        sessionID = ""
        audio.removeAll()
    }
}
