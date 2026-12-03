import AlarmKit
import XCTest
@testable import HermesVoice

@MainActor final class VoiceTimersTests: XCTestCase {
    func testSetAndCancelRequireTheCurrentFinalOwnerTurn() async {
        for verdict in [
            TimerVerdict(id: "set", ownerTurn: "Set a ten minute timer", intent: .set, seconds: 600),
            TimerVerdict(id: "cancel", ownerTurn: "Cancel the timer", intent: .cancel, seconds: nil),
        ] {
            let delivery = FinalOwnerTurnDelivery()
            var final = WeatherFinalTurn()
            var claims = 0
            var actions = 0
            func receive(duringClaim: () -> Void = {}) async -> PhoneActionReply? {
                await delivery.receive(verdict.ownerTurn, currentFinal: { final.matchingFinalID($0) }, claim: {
                    claims += 1
                    duringClaim()
                    return true
                }, act: {
                    actions += 1
                    return PhoneActionReply(text: "Action completed.")
                })
            }

            final.started(id: "segment")
            final.receive(id: "segment", text: verdict.ownerTurn, isFinal: false, isOwner: true)
            final.receive(id: "agent", text: verdict.ownerTurn, isFinal: true, isOwner: false)
            let partial = await receive()
            XCTAssertNil(partial)
            XCTAssertEqual(claims, 0)
            XCTAssertEqual(actions, 0)

            final.receive(id: "segment", text: verdict.ownerTurn, isFinal: true, isOwner: true)
            let stale = await receive { final.started(id: "new-owner-segment") }
            XCTAssertNil(stale)
            XCTAssertEqual(actions, 0)

            final.receive(id: "new-owner-segment", text: verdict.ownerTurn, isFinal: true, isOwner: true)
            let latest = await receive()
            XCTAssertEqual(latest?.text, "Action completed.")
            let replay = await receive()
            XCTAssertNil(replay)
            XCTAssertEqual(actions, 1)
        }
    }

    func testAmbiguousDurationAsksOneQuestion() async {
        let timer = VoiceTimers(id: UUID())
        let ambiguous = await timer.answer(TimerVerdict(id: "a", ownerTurn: "Set a timer for ten", intent: .set, seconds: nil))
        XCTAssertEqual(ambiguous.text, "How long should I set the timer for?")
        XCTAssertTrue(ambiguous.clarifying)

        let followUp = await timer.answer(TimerVerdict(id: "b", ownerTurn: "Ten", intent: .duration, seconds: nil))
        XCTAssertFalse(followUp.clarifying)
        XCTAssertTrue(followUp.text.contains("ask to set the timer again"))
    }

    func testSimulatorUsesAlarmKitForFinalizedSetQueryAndCancel() async throws {
        #if targetEnvironment(simulator)
        let manager = AlarmManager.shared
        try XCTSkipUnless(manager.authorizationState == .authorized,
                          "Allow timer alerts in Hermes Settings on the simulator first")
        let id = UUID()
        let delivery = FinalOwnerTurnDelivery()
        var final = WeatherFinalTurn()
        defer {
            try? manager.stop(id: id)
            try? manager.cancel(id: id)
        }
        func turn(_ kind: TimerVerdict.Kind, _ speech: String, seconds: Int? = nil) async throws -> PhoneActionReply {
            let segment = UUID().uuidString
            final.receive(id: segment, text: speech, isFinal: true, isOwner: true)
            let verdict = TimerVerdict(id: segment, ownerTurn: speech, intent: kind, seconds: seconds)
            let reply = await delivery.receive(speech, currentFinal: { final.matchingFinalID($0) },
                                               claim: { true }, act: {
                await VoiceTimers(id: id).answer(verdict)
            })
            return try XCTUnwrap(reply)
        }

        let ambiguous = try await turn(.set, "Set a timer for ten")
        XCTAssertTrue(ambiguous.clarifying)
        XCTAssertFalse(try manager.alarms.contains { $0.id == id })
        let setting = try await turn(.duration, "Ten minutes", seconds: 600)
        XCTAssertEqual(setting.text, "Timer set for 10 minutes.")
        let alarm = try XCTUnwrap(manager.alarms.first { $0.id == id })
        guard case .fixed(let due) = alarm.schedule else { return XCTFail("Expected a fixed alarm") }
        XCTAssertEqual(due.timeIntervalSinceNow, 600, accuracy: 5)
        let unchanged = try await turn(.keep, "Cancel the timer. No, don't")
        XCTAssertEqual(unchanged.text, "I left the timer as it was.")
        XCTAssertEqual(try manager.alarms.first { $0.id == id }?.schedule, alarm.schedule)
        let replacement = try await turn(.set, "Set a one minute timer", seconds: 60)
        XCTAssertTrue(replacement.text.contains("already"))
        XCTAssertEqual(try manager.alarms.first { $0.id == id }?.schedule, alarm.schedule)
        let query = try await turn(.query, "How long is left?")
        XCTAssertTrue(query.text.hasSuffix("left."))
        let cancel = try await turn(.cancel, "Cancel the timer")
        XCTAssertEqual(cancel.text, "Timer cancelled.")
        XCTAssertFalse(try manager.alarms.contains { $0.id == id })
        #endif
    }
}
