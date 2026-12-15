import AVFoundation
import LiveKit
import SwiftUI
import WebKit

// One bounded mailbox for remote playback. Never wait on the UI in an audio callback.
final class PortraitAudio: AudioRenderer, @unchecked Sendable {
    private let lock = NSLock()
    private var enabled = false
    private var samples = Data()
    private var rate = 0

    func listen(_ value: Bool) {
        lock.withLock {
            enabled = value
            if !value { samples.removeAll() }
        }
    }

    func render(pcmBuffer buffer: AVAudioPCMBuffer) {
        guard lock.try() else { return }
        defer { lock.unlock() }
        guard enabled, buffer.frameLength > 0 else { return }
        let hz = Int(buffer.format.sampleRate)
        guard hz >= 16000 else { return }
        if rate != hz { samples.removeAll(); rate = hz }
        let count = Int(buffer.frameLength)
        let step = buffer.stride
        let start = max(0, count - hz / 10)
        if let floats = buffer.floatChannelData?[0], step == 1 {
            samples.append(UnsafeRawPointer(floats + start).assumingMemoryBound(to: UInt8.self), count: (count-start)*4)
        } else if let ints = buffer.int16ChannelData?[0] {
            for i in start..<count {
                var value = Float(ints[i*step])/32768
                withUnsafeBytes(of: &value) { samples.append(contentsOf: $0) }
            }
        } else if let floats = buffer.floatChannelData?[0] {
            for i in start..<count {
                var value = floats[i*step]
                withUnsafeBytes(of: &value) { samples.append(contentsOf: $0) }
            }
        }
        let limit = (hz/10)*4
        if samples.count > limit { samples.removeFirst(samples.count-limit) }
    }

    func drain() -> (Int, Data) {
        lock.withLock {
            let result = (rate, samples)
            samples = Data()
            return result
        }
    }
}

struct Portrait: UIViewRepresentable {
    let audio: PortraitAudio
    let state: VoiceState
    let level: CGFloat
    @Binding var failed: Bool

    func makeCoordinator() -> Coordinator { Coordinator(audio: audio, failed: $failed) }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        let view = WKWebView(frame: .zero, configuration: config)
        view.isOpaque = false
        view.backgroundColor = .clear
        view.isUserInteractionEnabled = false
        view.navigationDelegate = context.coordinator
        if let url = Bundle.main.url(forResource: "Portrait", withExtension: "html") {
            view.loadFileURL(url, allowingReadAccessTo: url)
        } else {
            DispatchQueue.main.async { failed = true }
        }
        return view
    }

    func updateUIView(_ view: WKWebView, context: Context) {
        let coordinator = context.coordinator
        coordinator.level = level
        switch state {
        case .speaking: coordinator.activity = "speak"
        case .listening: coordinator.activity = "listen"
        case .thinking, .connecting: coordinator.activity = "think"
        default: coordinator.activity = "idle"
        }
    }

    static func dismantleUIView(_ view: WKWebView, coordinator: Coordinator) {
        coordinator.timer?.invalidate()
        coordinator.audio.listen(false)
        view.navigationDelegate = nil
        view.stopLoading()
    }

    @MainActor final class Coordinator: NSObject, WKNavigationDelegate {
        let audio: PortraitAudio
        let failed: Binding<Bool>
        var timer: Timer?
        var level: CGFloat = 0
        var activity = "idle" {
            didSet { if activity != oldValue { audio.listen(activity == "speak") } }
        }
        private var sent = ""
        private var busy = false

        init(audio: PortraitAudio, failed: Binding<Bool>) {
            self.audio = audio
            self.failed = failed
        }

        func webView(_ view: WKWebView, didFinish navigation: WKNavigation!) {
            timer = Timer.scheduledTimer(withTimeInterval: 1/30.0, repeats: true) { [weak self, weak view] _ in
                MainActor.assumeIsolated {
                    if let view { self?.tick(view) }
                }
            }
        }

        private func tick(_ view: WKWebView) {
            guard !busy, sent != activity || activity == "speak" else { return }
            busy = true
            sent = activity
            let (rate, data) = audio.drain()
            let args: [String: Any] = ["state": activity, "volume": Double(level), "rate": rate, "pcm": data.base64EncodedString()]
            view.callAsyncJavaScript("if (!window.ready) throw Error('Portrait unavailable'); window.updateFace(state,volume,rate,pcm)",
                                     arguments: args, in: nil, in: .page) { [weak self] result in
                self?.busy = false
                if case .failure = result { self?.failed.wrappedValue = true }
            }
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { failed.wrappedValue = true }
        func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { failed.wrappedValue = true }
        func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { failed.wrappedValue = true }
    }
}
