import Foundation
import AVFoundation

/// The watch clocks the bridge with microphone packets, including silence.
final class WatchLiveBridge {
    private var socket: URLSessionWebSocketTask?
    private var sessionID = ""
    private var audio = Data()
    private var converter: AVAudioConverter?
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
                sessionID = id
                state = "Connecting…"
                revision = 0
                Task { await self.connect(id, voice: voice) }
            }
            guard sessionID == id else { return ["error": "Conversation disconnected."] }
            if operation == "end" { close(); return [:] }
            guard let stream = socket else { return ["state": state] }
            idleTimer?.cancel()
            idleTimer = Task { @MainActor in
                try? await Task.sleep(nanoseconds: 12_000_000_000)
                if !Task.isCancelled, self.socket === stream { self.close() }
            }
            if let bytes = message["mic"] as? Data, state != "Connecting…" {
                let value = ["type": "audio", "audio": try microphonePCM(bytes).base64EncodedString()]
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

    @MainActor private func connect(_ id: String, voice: VoiceSession) async {
        do {
            let host = try voice.baseURL()
            var check = URLRequest(url: host.appendingPathComponent("v1/capabilities"))
            check.setValue("Bearer " + voice.token, forHTTPHeaderField: "Authorization")
            let (data, response) = try await PrivateHTTP.data(for: check)
            guard sessionID == id else { return }
            guard (response as? HTTPURLResponse)?.statusCode == 200,
                  let capabilities = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                throw URLError(.badServerResponse)
            }
            let preference = UserDefaults.standard.string(forKey: VoiceProvider.preferenceKey)
            let available = VoiceProvider.available(in: capabilities)
            guard let provider = VoiceProvider.resolve(preference: preference, available: available),
                  preference != "gpt_live" || provider.rawValue == preference else {
                throw URLError(.resourceUnavailable)
            }
            var path = "v1/stream"
            var query = [URLQueryItem(name: "audio", value: "pcm_24000")]
            if provider == .fish || provider == .jarvis {
                path = "v1/watch/fish/stream"
                query = []
                if let voiceID = UserDefaults.standard.string(forKey: FishVoice.preferenceKey), !voiceID.isEmpty {
                    query.append(URLQueryItem(name: "voice_id", value: voiceID))
                }
            } else if provider.rawValue == "gpt_live" {
                path = "v1/live/stream"
                let input = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true)!
                let output = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 24000, channels: 1, interleaved: true)!
                guard let resampler = AVAudioConverter(from: input, to: output) else { throw URLError(.cannotDecodeContentData) }
                converter = resampler
            }
            var parts = URLComponents(url: host.appendingPathComponent(path), resolvingAgainstBaseURL: false)!
            parts.scheme = "wss"
            parts.queryItems = query.isEmpty ? nil : query
            var request = URLRequest(url: parts.url!)
            request.setValue("Bearer " + voice.token, forHTTPHeaderField: "Authorization")
            let stream = URLSession.shared.webSocketTask(with: request)
            socket = stream
            stream.resume()
            await receive(stream)
        } catch {
            if sessionID == id { close() }
        }
    }

    private func microphonePCM(_ data: Data) throws -> Data {
        guard let converter, !data.isEmpty else { return data }
        let frames = AVAudioFrameCount(data.count / 2)
        let input = AVAudioPCMBuffer(pcmFormat: converter.inputFormat, frameCapacity: frames)!
        input.frameLength = frames
        data.copyBytes(to: UnsafeMutableRawBufferPointer(start: input.int16ChannelData![0], count: Int(frames) * 2))
        let output = AVAudioPCMBuffer(pcmFormat: converter.outputFormat, frameCapacity: frames * 2 + 32)!
        var supplied = false
        var error: NSError?
        converter.convert(to: output, error: &error) { _, status in
            if supplied { status.pointee = .noDataNow; return nil }
            supplied = true
            status.pointee = .haveData
            return input
        }
        if let error { throw error }
        return Data(bytes: output.int16ChannelData![0], count: Int(output.frameLength) * 2)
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
        converter = nil
        socket = nil
        sessionID = ""
        audio.removeAll()
    }
}
