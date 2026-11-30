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
        let count = min(Int(inputRate) * MemoryLayout<Int16>.size * 2, pending.count)
        let bytes = Data(pending.prefix(count))
        pending.removeFirst(count)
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

    private struct Event: Decodable { let type: String; let audio: Data? }
    private func response(_ request: URLRequest) async throws -> Data {
        let (data, reply) = try await URLSession.shared.data(for: request)
        guard (reply as? HTTPURLResponse)?.statusCode == 200 else { throw URLError(.badServerResponse) }
        return data
    }

    @MainActor private func connect(_ session: String) async throws {
        let settings = WCSession.default.receivedApplicationContext
        guard let host = settings["host"] as? String, let url = URL(string: host),
              url.scheme == "https", url.host?.hasSuffix(".ts.net") == true,
              let token = settings["token"] as? String, !token.isEmpty else {
            throw NSError(domain: "Hermes", code: 1, userInfo: [NSLocalizedDescriptionKey: "Open Hermes on iPhone once to sync your pairing."])
        }
        var request = URLRequest(url: url.appendingPathComponent("v1/watch/live"), timeoutInterval: 20)
        request.httpMethod = "POST"
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        let provider = settings["provider"] as? String ?? "fish_live3"
        inputRate = provider == "gpt_live" ? 24000 : 16000
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["provider": provider, "voice": settings["voice"] as? String ?? ""])
        let data = try await response(request)
        let result = try JSONDecoder().decode([String: String].self, from: data)
        guard let key = result["id"] else { throw URLError(.badServerResponse) }
        request.url = request.url?.appendingPathComponent(key)
        request.httpBody = nil
        request.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        guard id == session else { disconnect(request); return }
        endpoint = request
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
        endpoint = nil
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
