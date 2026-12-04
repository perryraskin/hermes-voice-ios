import EventKit
import XCTest
@testable import HermesVoice

final class VoiceRemindersTests: XCTestCase {
    private var eastern: Calendar { calendar("America/New_York") }

    private func calendar(_ zone: String) -> Calendar {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: zone)!
        return calendar
    }

    private func date(_ iso: String) -> Date {
        ISO8601DateFormatter().date(from: iso)!
    }

    private func fields(_ day: Int = 4, _ hour: Int? = 9, _ minute: Int? = 0,
                        month: Int = 12) -> [String: Any] {
        var schedule: [String: Any] = ["year": 2026, "month": month, "day": day, "timezone": "America/New_York"]
        schedule["hour"] = hour
        schedule["minute"] = minute
        return schedule
    }

    func testValidatesModelDateFieldsAndRejectsOldSpeechWireFormat() throws {
        let now = date("2026-12-04T01:50:00Z")
        var allDayFields = fields(4, nil, nil)
        allDayFields["hour"] = NSNull()
        allDayFields["minute"] = NSNull()
        let allDay = try verdict("reminder", title: "Call", due: allDayFields)
        XCTAssertEqual(allDay.due?.validated(at: now)?.day, 4)
        XCTAssertNil(allDay.due?.validated(at: now)?.hour)
        let timed = try verdict("reminder", title: "Call", due: fields(4, 20, 45))
        XCTAssertEqual(timed.due?.validated(at: now)?.timeZone, eastern.timeZone)
        XCTAssertEqual(timed.due?.validated(at: now)?.minute, 45)
        let impossible = try verdict("reminder", title: "Call", due: fields(31, month: 11))
        XCTAssertNil(impossible.due?.validated(at: now))
        let legacy = #"{"id":"turn","intent":"reminder","owner_turn":"late","title":"Call","timing":"tomorrow"}"#
        XCTAssertThrowsError(try JSONDecoder().decode(ReminderVerdict.self, from: Data(legacy.utf8)))
    }

    func testTimedRemindersRejectSkippedAndRepeatedLocalTimes() throws {
        let skipped = try verdict("reminder", title: "Call", due: fields(8, 2, 30, month: 3))
        XCTAssertNil(skipped.due?.validated(at: date("2026-03-07T16:00:00Z")))
        let repeated = try verdict("reminder", title: "Call", due: fields(1, 1, 30, month: 11))
        XCTAssertNil(repeated.due?.validated(at: date("2026-10-31T16:00:00Z")))
    }

    @MainActor func testReminderDeliveryRechecksCurrentOwnerFinalAndCommitsAtMostOnce() async throws {
        let words = "remind me to call the dentist"
        let request = try verdict("reminder", title: "call the dentist", due: nil, owner: words)
        let delivery = ReminderTurnDelivery()
        var transcripts = WeatherFinalTurn()
        var claims = 0
        var writes = 0
        var supersedeAtClaim = false

        func receive() async -> VoiceReminders.Reply? {
            await delivery.receive(request, currentFinal: { text in
                transcripts.matchingFinalID(text)
            }, claim: {
                claims += 1
                if supersedeAtClaim { transcripts.started(id: "two") }
                return true
            }, save: {
                writes += 1
                return .init(text: "Saved.")
            })
        }

        transcripts.started(id: "one")
        transcripts.receive(id: "one", text: words, isFinal: false, isOwner: true)
        transcripts.receive(id: "one", text: words, isFinal: true, isOwner: false)
        let partial = await receive()
        XCTAssertNil(partial)
        XCTAssertEqual(claims, 0)
        XCTAssertEqual(writes, 0)

        transcripts.receive(id: "one", text: words, isFinal: true, isOwner: true)
        supersedeAtClaim = true
        let stale = await receive()
        XCTAssertNil(stale)
        XCTAssertEqual(claims, 1)
        XCTAssertEqual(writes, 0)

        transcripts.receive(id: "two", text: words, isFinal: true, isOwner: true)
        supersedeAtClaim = false
        let valid = await receive()
        XCTAssertEqual(valid?.text, "Saved.")
        let replay = await receive()
        XCTAssertNil(replay)
        XCTAssertEqual(claims, 2)
        XCTAssertEqual(writes, 1)
    }

    @MainActor func testMissingPermissionSpeaksSetupWithoutOpeningPrompt() throws {
        let utterance = try verdict("reminder", title: "call the dentist", due: nil)
        XCTAssertEqual(VoiceReminders(authorization: { .notDetermined }).answer(utterance).text, VoiceReminders.setup)
        XCTAssertEqual(VoiceReminders(authorization: { .denied }).answer(utterance).text, VoiceReminders.denied)
    }

    @MainActor func testSimulatorSavesUndatedAndClarifiedReminderInTheAppleStore() async throws {
        #if targetEnvironment(simulator)
        let store = EKEventStore()
        guard EKEventStore.authorizationStatus(for: .reminder) == .fullAccess else {
            throw XCTSkip("Grant Hermes Reminders access on the simulator before running the Apple store test")
        }
        let list = try XCTUnwrap(store.defaultCalendarForNewReminders())
        let now = date("2026-12-03T16:00:00Z")
        let reminders = VoiceReminders(store: store, now: { now }, calendar: { self.eastern })
        let suffix = UUID().uuidString.prefix(8)
        let unscheduled = "call Mom QA \(suffix)"
        let scheduled = "call the dentist QA \(suffix)"
        let delivery = ReminderTurnDelivery()
        var sequence = 0
        var final = WeatherFinalTurn()
        func turn(title: String, due: [String: Any]?, speech: String,
                  revise: String? = nil) async throws -> VoiceReminders.Reply {
            sequence += 1
            let id = String(sequence)
            final.receive(id: id, text: speech, isFinal: true, isOwner: true)
            let parsed = try verdict("reminder", title: title, due: due, owner: speech, id: id, revise: revise)
            let answer = await delivery.receive(parsed, currentFinal: { final.matchingFinalID($0) },
                                                claim: { true }, save: { reminders.answer(parsed) })
            return try XCTUnwrap(answer)
        }

        let undatedReply = try await turn(title: unscheduled, due: nil, speech: "Log " + unscheduled)
        XCTAssertTrue(undatedReply.saved)
        let receipt = try await turn(title: scheduled, due: fields(4, 10, 30), speech: "Morning, after the appointment")
        XCTAssertTrue(receipt.text.hasPrefix("Saved “\(scheduled)”"))
        let updated = try await turn(title: scheduled, due: fields(), speech: "Actually make that nine", revise: "2")
        XCTAssertTrue(updated.text.hasPrefix("Updated “\(scheduled)”"))
        let wrong = try await turn(title: scheduled, due: fields(), speech: "Edit another reminder", revise: "external")
        XCTAssertFalse(wrong.saved)
        let saved: [EKReminder] = await withCheckedContinuation { continuation in
            let predicate = store.predicateForReminders(in: [list])
            store.fetchReminders(matching: predicate) { continuation.resume(returning: $0 ?? []) }
        }
        let undated = try XCTUnwrap(saved.first { $0.title == unscheduled })
        XCTAssertNil(undated.dueDateComponents)
        let dated = try XCTUnwrap(saved.first { $0.title == scheduled })
        XCTAssertEqual(saved.filter { $0.title == scheduled }.count, 1)
        XCTAssertEqual(dated.dueDateComponents?.day, 4)
        XCTAssertEqual(dated.dueDateComponents?.hour, 9)
        XCTAssertEqual(dated.alarms?.first?.absoluteDate, date("2026-12-04T14:00:00Z"))
        XCTAssertEqual(dated.alarms?.count, 1)
        try store.remove(undated, commit: true)
        try store.remove(dated, commit: true)
        #else
        throw XCTSkip("Uses the simulator's Reminders database")
        #endif
    }

    private func verdict(_ intent: String, title: String?, due: [String: Any]?,
                         owner: String = "remind me", id: String = "turn", revise: String? = nil) throws -> ReminderVerdict {
        var json: [String: Any] = ["id": id, "intent": intent, "owner_turn": owner, "due": due as Any? ?? NSNull()]
        json["title"] = title
        json["revise"] = revise
        return try JSONDecoder().decode(ReminderVerdict.self, from: JSONSerialization.data(withJSONObject: json))
    }
}
