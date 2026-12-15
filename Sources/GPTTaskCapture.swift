import AVFoundation
import Foundation

/// The tap delivers frames in order. An explicit stop includes everything already
/// captured plus the frame crossing the stop time, even if delivery to the UI is late.
struct TaskRecording {
    enum Result: Equatable { case waiting, complete, discard }

    let limit: Int
    let silenceToFinish: Int?
    let acceptAfter: UInt64
    var stopAt: UInt64?
    private(set) var pcm = Data()
    private var heardSpeech = false
    private var silence = 0
    private var lastFrame: UInt64?
    private var nextInputSample: Int64?

    init(limitSeconds: Int, silenceSeconds: Double?, acceptAfter: UInt64) {
        limit = limitSeconds * 48_000
        silenceToFinish = silenceSeconds.map { Int($0 * 48_000) }
        self.acceptAfter = acceptAfter
    }

    mutating func append(_ data: Data, rms: Double, timestamp: UInt64,
                         inputStart: Int64, inputLength: UInt32) -> Result {
        guard timestamp >= acceptAfter else { return .waiting }
        guard lastFrame.map({ timestamp > $0 }) ?? true,
              nextInputSample.map({ inputStart == $0 }) ?? true,
              !data.isEmpty, data.count.isMultiple(of: 2),
              pcm.count + data.count <= limit else { return .discard }
        lastFrame = timestamp
        nextInputSample = inputStart + Int64(inputLength)
        pcm.append(data)
        if rms > 0.016 {
            heardSpeech = true
            silence = 0
        } else {
            silence += data.count
        }
        if stopAt.map({ timestamp >= $0 }) == true ||
            (heardSpeech && silenceToFinish.map { silence >= $0 } == true) {
            return heardSpeech ? .complete : .discard
        }
        return .waiting
    }
}

struct GPTTaskProposal: Equatable {
    let id: String
    let transcript: String
    let task: String
    let challenge: [String]
}

@MainActor final class GPTTaskCapture: NSObject, ObservableObject, AVSpeechSynthesizerDelegate {
    enum Phase: Equatable {
        case idle, starting, recording, preparing, review, reading, arming, confirming, verifying, submitting, announcing
    }

    @Published private(set) var phase: Phase = .idle
    @Published private(set) var proposal: GPTTaskProposal?
    @Published private(set) var status = ""
    var canFinishManually: Bool { phase == .recording && !voice }
    var isolatesAudio: Bool { phase != .idle && phase != .submitting }
    var send: (([String: Any]) -> Void)?
    var stopPlayback: (() -> Void)?

    private var voice = false
    private var recording: TaskRecording?
    private var timeout: Task<Void, Never>?
    private let speech = AVSpeechSynthesizer()
    private var spoken: AVSpeechUtterance?

    override init() {
        super.init()
        speech.delegate = self
        speech.usesApplicationAudioSession = true
    }

    func begin(voice: Bool) {
        guard phase == .idle else { return }
        self.voice = voice
        status = ""
        stopPlayback?()
        phase = .starting
        send?(["type": "task_capture.begin", "mode": voice ? "voice" : "manual"])
        expire(after: 5)
    }

    func finishManually() {
        guard canFinishManually else { return }
        recording?.stopAt = mach_absolute_time()
    }

    func sample(_ pcm: Data, rms: Double, timestamp: UInt64,
                inputStart: Int64, inputLength: UInt32) {
        guard phase == .recording || phase == .confirming else { return }
        switch recording?.append(pcm, rms: rms, timestamp: timestamp, inputStart: inputStart, inputLength: inputLength) {
        case .complete:
            guard let packet = recording?.pcm else { return }
            recording = nil
            phase = phase == .confirming ? .verifying : .preparing
            let size = 24_000
            var frames = 0
            for start in stride(from: 0, to: packet.count, by: size) {
                let data = packet[start..<min(start + size, packet.count)]
                send?(["type": "task_capture.audio", "seq": frames, "audio": data.base64EncodedString()])
                frames += 1
            }
            send?(["type": "task_capture.commit", "frames": frames])
            expire(after: 50)
        case .discard:
            cancel(announce: true)
        case .waiting, nil:
            break
        }
    }

    func approve() {
        guard let proposal, [.review, .reading, .arming, .confirming].contains(phase) else { return }
        // A manual approval abandons any voice recording that has already started.
        submit(proposal, voiceProof: nil)
    }

    private func submit(_ proposal: GPTTaskProposal, voiceProof: String?) {
        stopSpeech()
        recording = nil
        self.proposal = nil
        phase = .submitting
        status = "Sending to Hermes…"
        var event: [String: Any] = ["type": "task_capture.submit", "id": proposal.id]
        if let voiceProof { event["proof"] = voiceProof }
        send?(event)
        expire(after: 125)
    }

    func handle(_ event: WireEvent) {
        switch event.type {
        case "task_capture.draft" where phase == .idle:
            voice = true
            status = ""
            stopPlayback?()
            phase = .preparing
            expire(after: 55)
        case "task_capture.trigger":
            begin(voice: true)
        case "task_capture.ready" where phase == .starting:
            if voice {
                speak("After I finish, tell me the task and say end task recording.", phase: .recording)
            } else {
                startRecording(confirmation: false, delay: 0)
            }
        case "task_capture.final" where phase == .preparing:
            guard let id = event.id, let transcript = event.text, let task = event.task,
                  let challenge = event.challenge, challenge.count == 4 else {
                cancel(announce: true)
                return
            }
            proposal = GPTTaskProposal(id: id, transcript: transcript, task: task, challenge: challenge)
            phase = .review
            expire(after: 55)
            if voice {
                speak("Proposed Hermes task. \(task). To send it, wait until I finish, then say confirm followed by these numbers. \(challenge.joined(separator: ", ")). To cancel, say cancel task.", phase: .reading)
            }
        case "task_capture.confirm.ready" where phase == .arming:
            startRecording(confirmation: true, delay: 0)
        case "task_capture.confirmed" where phase == .verifying:
            guard let proposal, event.id == proposal.id, let proof = event.proof else { return }
            submit(proposal, voiceProof: proof)
        case "task_capture.result" where phase == .submitting:
            let message = event.text ?? "Hermes could not verify the outcome."
            reset(status: message)
            speak(message, phase: .announcing)
        case "task_capture.rejected", "task_capture.cancelled", "task_capture.clarify":
            guard phase != .idle, phase != .announcing else { return }
            let wasSubmitting = phase == .submitting
            let message: String
            if wasSubmitting {
                message = "I couldn’t confirm it went through."
            } else if event.type == "task_capture.clarify" {
                message = "What should the task cover?"
            } else {
                message = ""
            }
            reset(status: message)
            if voice && !message.isEmpty { speak(message, phase: .announcing) }
        default:
            break
        }
    }

    private func startRecording(confirmation: Bool, delay: Double) {
        phase = confirmation ? .confirming : .recording
        recording = TaskRecording(limitSeconds: confirmation ? 8 : 30,
                                  silenceSeconds: confirmation ? 2 : voice ? 2.5 : nil,
                                  acceptAfter: mach_absolute_time() + AVAudioTime.hostTime(forSeconds: delay))
        expire(after: confirmation ? 8 : 30)
    }

    private func expire(after seconds: UInt64) {
        timeout?.cancel()
        timeout = Task { [weak self] in
            try? await Task.sleep(for: .seconds(seconds))
            guard !Task.isCancelled, let self else { return }
            self.cancel(announce: true)
        }
    }

    private func speak(_ text: String, phase: Phase) {
        stopPlayback?()
        self.phase = phase
        let utterance = AVSpeechUtterance(string: text)
        utterance.voice = AVSpeechSynthesisVoice(language: "en-US")
        spoken = utterance
        speech.speak(utterance)
        if phase == .recording || phase == .announcing { expire(after: 25) }
    }

    private func stopSpeech() {
        spoken = nil
        speech.stopSpeaking(at: .immediate)
    }

    private func reset(status: String = "") {
        timeout?.cancel()
        timeout = nil
        stopSpeech()
        recording = nil
        proposal = nil
        phase = .idle
        self.status = status
    }

    func cancel(announce: Bool = false, notifyingServer: Bool = true) {
        guard phase != .idle else { reset(); return }
        let wasSubmitting = phase == .submitting
        if notifyingServer && phase != .announcing && !wasSubmitting {
            send?(["type": "task_capture.cancel"])
        }
        let message = wasSubmitting ? "I couldn’t confirm it went through." :
            phase == .announcing ? status : ""
        let shouldSpeak = announce && voice && wasSubmitting
        reset(status: message)
        if shouldSpeak { speak(message, phase: .announcing) }
    }

    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        Task { @MainActor [weak self] in
            guard let self, self.spoken === utterance else { return }
            self.spoken = nil
            switch self.phase {
            case .recording:
                self.startRecording(confirmation: false, delay: 0.45)
            case .reading:
                // Keep playback isolated and discard the immediate acoustic tail.
                guard let proposal = self.proposal else { return }
                try? await Task.sleep(for: .milliseconds(500))
                guard self.phase == .reading, self.proposal?.id == proposal.id else { return }
                self.phase = .arming
                self.send?(["type": "task_capture.confirm.begin", "id": proposal.id])
                self.expire(after: 5)
            case .announcing:
                self.reset(status: self.status)
            default:
                break
            }
        }
    }

    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        Task { @MainActor [weak self] in
            guard let self, self.spoken === utterance else { return }
            self.cancel()
        }
    }
}
