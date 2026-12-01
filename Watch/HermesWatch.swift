import AVFoundation
import SwiftUI
import WatchConnectivity

final class Conversation: NSObject, ObservableObject, WCSessionDelegate {
    @Published var status = ""
    @Published var active = false
    private var id = UUID().uuidString
    private var engine: AVAudioEngine?
    private var player: AVAudioPlayerNode?
    private let playback = AVAudioFormat(standardFormatWithSampleRate: 24000, channels: 1)!
    private var pending = Data()
    private var sending = false
    private var endpoint: URLRequest?
    private var inputRate = 16000.0
    /// True when the paired iPhone carries the conversation because no direct route answered.
    private var relayed = false
    private var revision = 0

    override init() {
        super.init()
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    @MainActor func start() {
        guard !active else { return }
        active = true
        status = "Connecting…"
        let session = UUID().uuidString
        id = session
        Task {
            guard await AVAudioApplication.requestRecordPermission() else {
                if id == session { finish("Allow microphone access in Watch settings.") }
                return
            }
            guard id == session else { return }
            do {
                let route = AVAudioSession.sharedInstance()
                try route.setCategory(.playAndRecord, mode: .voiceChat)
                try route.setActive(true)
                try await connect(session)
                guard id == session else { return }
                try prepareAudio(session)
                status = "Connecting…"
                if relayed { exchange("start", bytes: Data()) }
            } catch { if id == session { finish(error.localizedDescription) } }
        }
    }

    @MainActor private func prepareAudio(_ session: String) throws {
        let engine = AVAudioEngine()
        self.engine = engine
        let node = AVAudioPlayerNode()
        player = node
        engine.attach(node)
        engine.connect(node, to: engine.mainMixerNode, format: playback)
        let input = engine.inputNode
        try input.setVoiceProcessingEnabled(true)
        let format = input.outputFormat(forBus: 0)
        let target = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: inputRate, channels: 1, interleaved: true)!
        guard let converter = AVAudioConverter(from: format, to: target) else { throw URLError(.cannotDecodeContentData) }
        let rate = inputRate
        input.installTap(onBus: 0, bufferSize: 2048, format: format) { [weak self] buffer, _ in
            let capacity = AVAudioFrameCount(Double(buffer.frameLength) * rate / format.sampleRate) + 32
            guard let out = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else { return }
            var fed = false
            var error: NSError?
            converter.convert(to: out, error: &error) { _, flag in
                if fed { flag.pointee = .noDataNow; return nil }
                fed = true
                flag.pointee = .haveData
                return buffer
            }
            guard error == nil, let samples = out.int16ChannelData, out.frameLength > 0 else { return }
            let bytes = Data(bytes: samples[0], count: Int(out.frameLength) * 2)
            Task { @MainActor in
                guard let self, self.id == session else { return }
                self.pending.append(bytes)
                let bytesPerSecond = Int(rate) * MemoryLayout<Int16>.size
                let bufferLimit = 8 * bytesPerSecond
                if self.pending.count > bufferLimit {
                    self.pending.removeFirst(self.pending.count - bufferLimit)
                    self.status = "Audio delayed. Some speech was skipped."
                }
                self.flush()
            }
        }
        try engine.start()
    }

    @MainActor private func flush() {
        guard !sending, pending.count >= 4800 else { return }
        let count = min(relayed ? 24000 : Int(inputRate) * MemoryLayout<Int16>.size * 2, pending.count)
        let bytes = Data(pending.prefix(count))
        pending.removeFirst(count)
        if relayed { exchange("stream", bytes: bytes); return }
        guard var request = endpoint else { return }
        sending = true
        let session = id
        request.httpBody = bytes
        Task {
            do {
                let data = try await response(request)
                guard id == session else { return }
                let events = try JSONDecoder().decode([Event].self, from: data)
                for event in events {
                    switch event.type {
                    case "ready", "done": status = "Listening"
                    case "committed": status = "Thinking…"
                    case "interrupted": player?.stop(); status = "Listening"
                    case "pcm_audio": if let bytes = event.audio { play(bytes) }
                    case "error": finish("Hermes ended the connection."); return
                    default: break
                    }
                }
                sending = false
                flush()
            } catch { if id == session { finish(error.localizedDescription) } }
        }
    }

    /// The iPhone app is woken in the background to carry audio; it need not be open.
    @MainActor private func exchange(_ operation: String, bytes: Data) {
        sending = true
        let session = id
        WCSession.default.sendMessage(["live": operation, "id": session, "mic": bytes]) { reply in
            Task { @MainActor in
                guard self.id == session else { return }
                self.sending = false
                if let error = reply["error"] as? String { self.finish(error); return }
                if let revision = reply["revision"] as? Int, revision != self.revision {
                    self.player?.stop()
                    self.revision = revision
                }
                if let audio = reply["audio"] as? Data, !audio.isEmpty { self.play(audio) }
                else if let state = reply["state"] as? String { self.status = state }
                self.flush()
            }
        } errorHandler: { error in
            Task { @MainActor in
                if self.id == session { self.finish("iPhone connection lost. " + error.localizedDescription) }
            }
        }
    }

    private struct Event: Decodable { let type: String; let audio: Data? }
    private func response(_ request: URLRequest) async throws -> Data {
        let (data, reply) = try await URLSession.shared.data(for: request)
        guard (reply as? HTTPURLResponse)?.statusCode == 200 else { throw URLError(.badServerResponse) }
        return data
    }

    /// The separately published wrist route first, then the private host, then the iPhone.
    @MainActor private func connect(_ session: String) async throws {
        let settings = WCSession.default.receivedApplicationContext
        let provider = settings["provider"] as? String ?? "fish_live3"
        var routes: [(URL, String)] = []
        for (host, token) in [("watchHost", "watchToken"), ("host", "token")] {
            if let text = settings[host] as? String, let url = URL(string: text),
               url.scheme == "https", url.host?.hasSuffix(".ts.net") == true,
               let secret = settings[token] as? String, !secret.isEmpty { routes.append((url, secret)) }
        }
        for (url, token) in routes {
            // A host this network cannot reach must fail quickly so the next route is tried.
            var request = URLRequest(url: url.appendingPathComponent("v1/watch/live"), timeoutInterval: 6)
            request.httpMethod = "POST"
            request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONEncoder().encode(["provider": provider, "voice": settings["voice"] as? String ?? ""])
            guard let data = try? await response(request),
                  let key = (try? JSONDecoder().decode([String: String].self, from: data))?["id"] else {
                guard id == session else { return }
                continue
            }
            request.url = request.url?.appendingPathComponent(key)
            request.httpBody = nil
            request.timeoutInterval = 20
            request.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
            guard id == session else { disconnect(request); return }
            inputRate = provider == "gpt_live" ? 24000 : 16000
            endpoint = request
            return
        }
        guard WCSession.default.isReachable else {
            let message = routes.isEmpty ? "Open Hermes on iPhone once to sync your pairing."
                : "Hermes can't be reached from this network, and your iPhone isn't nearby."
            throw NSError(domain: "Hermes", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
        }
        // The iPhone bridge always receives 16 kHz and resamples for the provider itself.
        inputRate = 16000
        relayed = true
    }

    private func disconnect(_ endpoint: URLRequest) {
        var request = endpoint
        request.httpMethod = "DELETE"
        URLSession.shared.dataTask(with: request).resume()
    }

    @MainActor private func play(_ bytes: Data) {
        let frames = AVAudioFrameCount(bytes.count / 2)
        guard let buffer = AVAudioPCMBuffer(pcmFormat: playback, frameCapacity: frames),
              let samples = buffer.floatChannelData?[0] else { return }
        buffer.frameLength = frames
        bytes.withUnsafeBytes { raw in
            for i in 0..<Int(frames) {
                samples[i] = Float(raw.loadUnaligned(fromByteOffset: i * 2, as: Int16.self)) / 32768
            }
        }
        player?.scheduleBuffer(buffer)
        player?.play()
        status = "Speaking"
    }

    @MainActor func finish(_ message: String = "") {
        guard active else { return }
        if let endpoint { disconnect(endpoint) }
        if relayed { WCSession.default.sendMessage(["live": "end", "id": id], replyHandler: { _ in }, errorHandler: { _ in }) }
        endpoint = nil
        relayed = false
        revision = 0
        id = UUID().uuidString
        active = false
        player?.stop()
        engine?.stop()
        engine?.inputNode.removeTap(onBus: 0)
        engine = nil
        player = nil
        try? AVAudioSession.sharedInstance().setActive(false)
        pending.removeAll()
        sending = false
        status = message
    }

    func session(_ session: WCSession, activationDidCompleteWith activationState: WCSessionActivationState, error: Error?) {}
}

@main struct HermesWatch: App {
    @StateObject private var conversation = Conversation()
    var body: some Scene {
        WindowGroup {
            VStack {
                Button(conversation.active ? "End conversation" : "Talk to Hermes",
                       systemImage: conversation.active ? "phone.down.fill" : "mic.fill") {
                    if conversation.active { conversation.finish() } else { conversation.start() }
                }
                Text(conversation.status)
            }
            .onOpenURL { if $0.absoluteString == "hermeswatch://talk" { conversation.start() } }
        }
    }
}
