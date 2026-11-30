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
                try prepareAudio(session)
                exchange("start", bytes: Data())
            } catch { finish("Watch audio unavailable: " + error.localizedDescription) }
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
        let target = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true)!
        guard let converter = AVAudioConverter(from: format, to: target) else { throw URLError(.cannotDecodeContentData) }
        input.installTap(onBus: 0, bufferSize: 2048, format: format) { [weak self] buffer, _ in
            let capacity = AVAudioFrameCount(Double(buffer.frameLength) * 16000 / format.sampleRate) + 32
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
                if self.pending.count > 64000 { self.finish("Phone connection too slow."); return }
                self.flush()
            }
        }
        try engine.start()
    }

    @MainActor private func flush() {
        guard !sending, pending.count >= 4800 else { return }
        let count = min(24000, pending.count)
        let bytes = Data(pending.prefix(count))
        pending.removeFirst(count)
        exchange("stream", bytes: bytes)
    }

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
                self.status = reply["state"] as? String ?? "Listening"
                if let audio = reply["audio"] as? Data, !audio.isEmpty { self.play(audio) }
                self.flush()
            }
        } errorHandler: { error in
            Task { @MainActor in
                if self.id == session { self.finish(error.localizedDescription) }
            }
        }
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
        WCSession.default.sendMessage(["live": "end", "id": id], replyHandler: { _ in }, errorHandler: { _ in })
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
        revision = 0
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
