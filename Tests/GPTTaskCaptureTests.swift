import XCTest
@testable import HermesVoice

final class GPTTaskCaptureTests: XCTestCase {
    func testExplicitStopWaitsForFramesAlreadyCapturedButStillQueued() {
        var recording = TaskRecording(limitSeconds: 30, silenceSeconds: nil, acceptAfter: 10)
        let prefix = Data([10, 0])
        let tail = Data([20, 0])
        let boundary = Data([0, 0])
        XCTAssertEqual(recording.append(prefix, rms: 0.2, timestamp: 11, inputStart: 0, inputLength: 1), .waiting)
        recording.stopAt = 20
        XCTAssertEqual(recording.append(tail, rms: 0.2, timestamp: 19, inputStart: 1, inputLength: 1), .waiting)
        XCTAssertEqual(recording.append(boundary, rms: 0, timestamp: 21, inputStart: 2, inputLength: 1), .complete)
        XCTAssertEqual(recording.pcm, prefix + tail + boundary)
    }

    func testPromptAudioAndMissingOrDisorderedFramesCannotFinishRecording() {
        var recording = TaskRecording(limitSeconds: 8, silenceSeconds: 2, acceptAfter: 500)
        let speech = Data([10, 0])
        XCTAssertEqual(recording.append(speech, rms: 0.4, timestamp: 499, inputStart: 0, inputLength: 1), .waiting)
        XCTAssertTrue(recording.pcm.isEmpty)
        XCTAssertEqual(recording.append(speech, rms: 0.4, timestamp: 501, inputStart: 1, inputLength: 1), .waiting)
        XCTAssertEqual(recording.append(speech, rms: 0.4, timestamp: 503, inputStart: 3, inputLength: 1), .discard)
        XCTAssertEqual(recording.append(Data(), rms: 0, timestamp: 502, inputStart: 2, inputLength: 1), .discard)
        XCTAssertEqual(recording.append(speech, rms: 0.4, timestamp: 501, inputStart: 1, inputLength: 1), .discard)
    }

    @MainActor
    func testUnconfirmedOrDiscardedDraftNeverSendsSubmit() {
        let capture = GPTTaskCapture()
        var events: [[String: Any]] = []
        capture.send = { events.append($0) }
        capture.beginManualCapture()
        capture.handle(WireEvent(type: "task_capture.ready"))
        capture.finishManually()
        capture.sample(Data([22, 0]), rms: 0.2, timestamp: .max, inputStart: 0, inputLength: 1)
        capture.handle(WireEvent(type: "task_capture.final", text: "Do that",
                                 id: "draft", task: "Write the poem.",
                                 challenge: ["one", "two", "three", "four"]))
        XCTAssertEqual(capture.proposal?.task, "Write the poem.")
        XCTAssertEqual(capture.proposal?.transcript, "Do that")
        XCTAssertEqual(events.last?["type"] as? String, "task_capture.commit")
        capture.cancel()
        capture.approve()
        capture.handle(WireEvent(type: "task_capture.confirmed", id: "draft", proof: "late"))
        XCTAssertFalse(events.contains { $0["type"] as? String == "task_capture.submit" })
    }

    @MainActor
    func testMissingFinalAndLateFinalAfterDisconnectCannotSubmit() {
        let capture = GPTTaskCapture()
        var events: [[String: Any]] = []
        capture.send = { events.append($0) }
        capture.beginManualCapture()
        capture.handle(WireEvent(type: "task_capture.ready"))
        capture.finishManually()
        capture.sample(Data([22, 0]), rms: 0.2, timestamp: .max, inputStart: 0, inputLength: 1)
        capture.approve()
        XCTAssertEqual(capture.phase, .preparing)
        capture.cancel(notifyingServer: false)
        capture.handle(WireEvent(type: "task_capture.final", text: "Do that",
                                 id: "stale", task: "Write the poem.",
                                 challenge: ["one", "two", "three", "four"]))
        capture.approve()
        XCTAssertNil(capture.proposal)
        XCTAssertEqual(events.last?["type"] as? String, "task_capture.commit")
    }

    @MainActor
    func testPreSubmissionVoiceCancelDoesNotAnnounceTaskStatus() {
        let capture = GPTTaskCapture()
        var events: [[String: Any]] = []
        capture.send = { events.append($0) }
        capture.handle(WireEvent(type: "task_capture.draft"))
        capture.cancel(announce: true)
        XCTAssertEqual(capture.phase, .idle)
        XCTAssertEqual(capture.status, "")
        XCTAssertEqual(events.last?["type"] as? String, "task_capture.cancel")
        capture.handle(WireEvent(type: "task_capture.draft"))
        capture.handle(WireEvent(type: "task_capture.rejected"))
        XCTAssertEqual(capture.phase, .idle)
        XCTAssertEqual(capture.status, "")
    }

    @MainActor
    func testManualSubmitUsesOnlyTheDisplayedDraftID() {
        let capture = GPTTaskCapture()
        var events: [[String: Any]] = []
        capture.send = { events.append($0) }
        capture.beginManualCapture()
        capture.handle(WireEvent(type: "task_capture.ready"))
        capture.finishManually()
        capture.sample(Data([22, 0]), rms: 0.2, timestamp: .max, inputStart: 0, inputLength: 1)
        capture.handle(WireEvent(type: "task_capture.final", text: "Do that",
                                 id: "draft", task: "Write the poem.",
                                 challenge: ["one", "two", "three", "four"]))
        capture.approve()
        capture.approve()
        XCTAssertEqual(events.filter { $0["type"] as? String == "task_capture.submit" }.count, 1)
        XCTAssertEqual(events.last?["id"] as? String, "draft")
    }
}
