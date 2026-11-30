import AVFoundation
import SwiftUI
import WatchConnectivity
import WatchKit

final class Conversation: NSObject, ObservableObject, WCSessionDelegate {
    private let speaker = AVSpeechSynthesizer()
    private let conversation = UUID().uuidString
    @Published var status = ""
    @Published var busy = false

    override init() {
        super.init()
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    @MainActor func talk() {
        guard !busy, let controller = WKApplication.shared().visibleInterfaceController else { return }
        speaker.stopSpeaking(at: .immediate)
        busy = true
        controller.presentTextInputController(withSuggestions: nil, allowedInputMode: .plain) { results in
            Task { @MainActor in
                guard let words = results?.first as? String, !words.isEmpty else {
                    self.busy = false
                    return
                }
                guard WCSession.default.isReachable else {
                    self.status = "Bring your paired iPhone nearby."
                    self.busy = false
                    return
                }
                self.status = "Waiting for Hermes…"
                WCSession.default.sendMessage(["conversation": self.conversation, "text": words]) { result in
                    Task { @MainActor in
                        self.busy = false
                        if let reply = result["reply"] as? String {
                            self.status = reply
                            self.speaker.speak(AVSpeechUtterance(string: reply))
                        } else { self.status = result["error"] as? String ?? "Reply unavailable." }
                    }
                } errorHandler: { _ in
                    Task { @MainActor in
                        self.busy = false
                        self.status = "Connection lost. Check Hermes before repeating your request."
                    }
                }
            }
        }
    }

    func session(_ session: WCSession, activationDidCompleteWith activationState: WCSessionActivationState, error: Error?) {}
}

@main struct HermesWatch: App {
    @StateObject private var conversation = Conversation()
    var body: some Scene {
        WindowGroup {
            ScrollView {
                Button("Talk to Hermes", systemImage: "mic.fill") { conversation.talk() }
                    .disabled(conversation.busy)
                Text(conversation.status)
            }
            .onOpenURL { url in
                if url.absoluteString == "hermeswatch://talk" { conversation.talk() }
            }
        }
    }
}
