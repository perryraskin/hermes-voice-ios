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

    private func due(_ timing: String?, at now: Date, in calendar: Calendar,
                     file: StaticString = #filePath, line: UInt = #line) -> DateComponents? {
        guard case .due(let due) = ReminderSchedule.resolve(timing, now: now, calendar: calendar) else {
            XCTFail("Expected a valid reminder schedule", file: file, line: line)
            return nil
        }
        return due
    }

    func testDateOnlyAndRelativeTimingInThePhoneTimeZone() {
        let now = date("2026-12-04T01:50:00Z")
        XCTAssertNil(due(nil, at: now, in: eastern))
        XCTAssertEqual(due("today", at: now, in: eastern)?.day, 3)
        XCTAssertNil(due("today", at: now, in: eastern)?.hour)
        XCTAssertEqual(due("tomorrow", at: now, in: eastern)?.day, 4)
        XCTAssertEqual(due("tomorrow", at: now, in: calendar("Asia/Tokyo"))?.day, 5)
        XCTAssertEqual(due("on Saturday", at: now, in: eastern)?.day, 5)
        XCTAssertEqual(due("at 9pm tomorrow", at: now, in: eastern)?.hour, 21)
        XCTAssertEqual(due("in thirty minutes", at: now, in: eastern)?.minute, 20)
        XCTAssertEqual(due("at 9 tomorrow PM", at: now, in: eastern)?.hour, 21)
        let relative = due("in 20 minutes", at: now, in: eastern)
        XCTAssertEqual(relative?.hour, 21)
        XCTAssertEqual(relative?.minute, 10)
        XCTAssertEqual(relative?.timeZone, eastern.timeZone)
    }

    func testBareClockNeedsMeridiemAndTimedRemindersRejectInvalidLocalTimes() {
        let now = date("2026-12-03T16:00:00Z")
        guard case .meridiem(let day, let hour, let minute) =
            ReminderSchedule.resolve("tomorrow at nine", now: now, calendar: eastern) else {
            return XCTFail("Expected one AM or PM question")
        }
        XCTAssertEqual(hour, 9)
        guard case .due(let clarified) = ReminderSchedule.clarify("9 in the morning", day: day, hour: hour,
                                                                minute: minute, now: now, calendar: eastern) else {
            return XCTFail("Expected an exact local time")
        }
        XCTAssertEqual(clarified?.day, 4)
        XCTAssertEqual(clarified?.hour, 9)
        guard case .invalid = ReminderSchedule.clarify("whatever", day: day, hour: hour,
                                                       minute: minute, now: now, calendar: eastern) else {
            return XCTFail("An unanswered question must not resolve")
        }
        guard case .invalid = ReminderSchedule.resolve("tomorrow at 2:30 am",
            now: date("2026-03-07T16:00:00Z"), calendar: eastern) else {
            return XCTFail("A nonexistent local time must not resolve")
        }
        guard case .invalid = ReminderSchedule.resolve("tomorrow at 1:30 am",
            now: date("2026-10-31T16:00:00Z"), calendar: eastern) else {
            return XCTFail("A repeated local time must not resolve")
        }
    }

    @MainActor func testReminderDeliveryRechecksCurrentOwnerFinalAndCommitsAtMostOnce() async throws {
        let words = "remind me to call the dentist"
        let request = try verdict("reminder", title: "call the dentist", timing: nil, owner: words)
        let delivery = FinalOwnerTurnDelivery()
        var transcripts = WeatherFinalTurn()
        var claims = 0
        var writes = 0
        var supersedeAtClaim = false

        func receive() async -> PhoneActionReply? {
            await delivery.receive(request.ownerTurn, currentFinal: { text in
                transcripts.matchingFinalID(text)
            }, claim: {
                claims += 1
                if supersedeAtClaim { transcripts.started(id: "two") }
                return true
            }, act: {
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
        let utterance = try verdict("reminder", title: "call the dentist", timing: nil)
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
        let delivery = FinalOwnerTurnDelivery()
        var sequence = 0
        var final = WeatherFinalTurn()
        func turn(_ kind: String, title: String?, timing: String?, speech: String) async throws -> PhoneActionReply {
            sequence += 1
            final.receive(id: String(sequence), text: speech, isFinal: true, isOwner: true)
            let parsed = try verdict(kind, title: title, timing: timing, owner: speech)
            let answer = await delivery.receive(parsed.ownerTurn, currentFinal: { final.matchingFinalID($0) },
                                                claim: { true }, act: { reminders.answer(parsed) })
            return try XCTUnwrap(answer)
        }

        let undatedReply = try await turn("reminder", title: unscheduled, timing: nil, speech: "Remind me to " + unscheduled)
        XCTAssertEqual(undatedReply.text, "Saved “\(unscheduled)” in Apple Reminders.")
        let timedSpeech = "Remind me to " + scheduled + " tomorrow at 9"
        let question = try await turn("reminder", title: scheduled, timing: "tomorrow at 9", speech: timedSpeech)
        XCTAssertEqual(question.text, "Did you mean 9 AM or 9 PM?")
        XCTAssertTrue(question.clarifying)
        let unclear = try await turn("reminder_time", title: nil, timing: nil, speech: "maybe")
        XCTAssertEqual(unclear.text, VoiceReminders.invalidTime)
        let expired = try await turn("reminder_time", title: nil, timing: nil, speech: "AM")
        XCTAssertEqual(expired.text, VoiceReminders.invalidTime)
        _ = try await turn("reminder", title: scheduled, timing: "tomorrow at 9", speech: timedSpeech)
        let receipt = try await turn("reminder_time", title: nil, timing: nil, speech: "AM")
        XCTAssertTrue(receipt.text.hasPrefix("Saved “\(scheduled)”"))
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
        #else
        throw XCTSkip("Uses the simulator's Reminders database")
        #endif
    }

    private func verdict(_ intent: String, title: String?, timing: String?,
                         owner: String = "remind me") throws -> ReminderVerdict {
        var json: [String: String] = ["id": "turn", "intent": intent, "owner_turn": owner]
        json["title"] = title
        json["timing"] = timing
        return try JSONDecoder().decode(ReminderVerdict.self, from: JSONEncoder().encode(json))
    }
}
