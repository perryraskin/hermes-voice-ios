import EventKit
import Foundation

struct ReminderVerdict: Decodable {
    enum Kind: String, Decodable {
        case reminder, unsupported = "reminder_unsupported"
    }

    let id: String
    let ownerTurn: String
    let intent: Kind
    let title: String?
    let due: ReminderSchedule?
    let revise: String?

    enum CodingKeys: String, CodingKey {
        case id, ownerTurn = "owner_turn", intent, title, due, revise
    }
    init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        id = try fields.decode(String.self, forKey: .id)
        ownerTurn = try fields.decode(String.self, forKey: .ownerTurn)
        intent = try fields.decode(Kind.self, forKey: .intent)
        title = try fields.decodeIfPresent(String.self, forKey: .title)
        due = intent == .reminder ? try fields.decode(ReminderSchedule?.self, forKey: .due) : nil
        revise = try fields.decodeIfPresent(String.self, forKey: .revise)
    }

}

/// The one-time host claim and a matching final owner transcript both
/// authorize the synchronous EventKit commit on the same actor.
@MainActor final class ReminderTurnDelivery {
    private var committedFinals = Set<String>()
    private var claiming = false

    func receive(_ verdict: ReminderVerdict, currentFinal: (String) -> String?,
                 claim: () async -> Bool, save: () -> VoiceReminders.Reply) async -> VoiceReminders.Reply? {
        guard !claiming, let final = currentFinal(verdict.ownerTurn), !committedFinals.contains(final) else { return nil }
        claiming = true
        defer { claiming = false }
        guard await claim(), !Task.isCancelled, currentFinal(verdict.ownerTurn) == final else { return nil }
        committedFinals.insert(final)
        return save()
    }
}

struct ReminderSchedule: Decodable {
    let year: Int
    let month: Int
    let day: Int
    let hour: Int?
    let minute: Int?
    let timezone: String

    func validated(at now: Date) -> DateComponents? {
        guard let zone = TimeZone(identifier: timezone),
              (1...9999).contains(year), (1...12).contains(month), (1...31).contains(day),
              (hour == nil) == (minute == nil) else { return nil }
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = zone
        var fields = DateComponents(calendar: calendar, year: year, month: month, day: day)
        guard let date = calendar.date(from: fields),
              calendar.component(.day, from: date) == day,
              date >= calendar.startOfDay(for: now) else { return nil }
        guard let hour, let minute else { return fields }
        guard (0...23).contains(hour), (0...59).contains(minute),
              let first = calendar.date(bySettingHour: hour, minute: minute, second: 0, of: date,
                                        matchingPolicy: .strict, repeatedTimePolicy: .first),
              let last = calendar.date(bySettingHour: hour, minute: minute, second: 0, of: date,
                                       matchingPolicy: .strict, repeatedTimePolicy: .last),
              calendar.isDate(first, inSameDayAs: date), first == last, first > now else { return nil }
        // Foundation can return the same occurrence for both policies on some
        // OS versions. Verify against the alternate GMT offset across the day.
        if let nextDay = calendar.date(byAdding: .day, value: 1, to: date) {
            let offsetChange = zone.secondsFromGMT(for: date) - zone.secondsFromGMT(for: nextDay)
            let other = first.addingTimeInterval(Double(offsetChange))
            if offsetChange > 0, calendar.isDate(other, equalTo: first, toGranularity: .day),
               calendar.component(.hour, from: other) == hour,
               calendar.component(.minute, from: other) == minute { return nil }
        }
        fields.hour = hour
        fields.minute = minute
        fields.second = 0
        fields.timeZone = zone
        return fields
    }
}

@MainActor final class VoiceReminders {
    static let setup = "I couldn’t save that. When parked, open Hermes Settings and tap Allow Reminders access."
    static let denied = "I couldn’t save that. When parked, go to iPhone Settings, Privacy and Security, Reminders, and give Hermes full access."
    static let unsupported = "I can create one reminder in your default list or correct the one I just saved here."
    static let invalidTime = "I couldn't resolve a valid future reminder time."
    static let uncertain = "Please check Apple Reminders before asking me to save that again."

    struct Reply {
        let text: String
        var saved = false
    }

    private struct Saved {
        let turnID: String
        let reminderID: String
        let expires: Date
    }

    private var lastSaved: Saved?
    private let providedStore: EKEventStore?
    private let authorization: () -> EKAuthorizationStatus
    private let now: () -> Date
    private let calendar: () -> Calendar

    init(store: EKEventStore? = nil,
         authorization: @escaping () -> EKAuthorizationStatus = { EKEventStore.authorizationStatus(for: .reminder) },
         now: @escaping () -> Date = Date.init,
         calendar: @escaping () -> Calendar = {
             var calendar = Calendar(identifier: .gregorian)
             calendar.timeZone = TimeZone(identifier: TimeZone.autoupdatingCurrent.identifier) ?? .current
             return calendar
         }) {
        self.providedStore = store
        self.authorization = authorization
        self.now = now
        self.calendar = calendar
    }

    func answer(_ verdict: ReminderVerdict) -> Reply {
        if verdict.intent == .unsupported { return Reply(text: Self.unsupported) }
        let status = authorization()
        guard status == .fullAccess else { return Reply(text: status == .notDetermined ? Self.setup : Self.denied) }
        guard let title = verdict.title, !title.isEmpty, title.count <= 200 else { return Reply(text: Self.unsupported) }
        var local = calendar()
        var due: DateComponents?
        if let schedule = verdict.due {
            guard let valid = schedule.validated(at: now()), let zone = TimeZone(identifier: schedule.timezone) else {
                return Reply(text: Self.invalidTime)
            }
            local.timeZone = zone
            due = valid
        }
        let store = providedStore ?? EKEventStore()
        guard let list = store.defaultCalendarForNewReminders(), list.allowsContentModifications else {
            return Reply(text: "I couldn’t save that. Set a writable default list in Apple Reminders.")
        }
        let reminder: EKReminder
        if let revise = verdict.revise {
            guard let lastSaved, lastSaved.turnID == revise, lastSaved.expires > now(),
                  let existing = store.calendarItem(withIdentifier: lastSaved.reminderID) as? EKReminder,
                  existing.calendar.calendarIdentifier == list.calendarIdentifier, !existing.isCompleted else {
                return Reply(text: "I couldn't find the reminder I saved here to update it.")
            }
            reminder = existing
        } else {
            reminder = EKReminder(eventStore: store)
        }
        reminder.title = title
        reminder.calendar = list
        reminder.startDateComponents = due
        reminder.dueDateComponents = due
        let date = due.flatMap { local.date(from: $0) }
        reminder.alarms = nil
        if due?.hour != nil, let date { reminder.addAlarm(EKAlarm(absoluteDate: date)) }
        do {
            try store.save(reminder, commit: true)
        } catch {
            return Reply(text: Self.uncertain)
        }
        let verb = verdict.revise == nil ? "Saved" : "Updated"
        lastSaved = Saved(turnID: verdict.id, reminderID: reminder.calendarItemIdentifier, expires: now().addingTimeInterval(300))
        guard let date else { return Reply(text: "\(verb) “\(title)” in Apple Reminders.", saved: true) }
        let formatter = DateFormatter()
        formatter.calendar = local
        formatter.timeZone = local.timeZone
        formatter.setLocalizedDateFormatFromTemplate(due?.hour == nil ? "EEE MMM d" : "EEE MMM d jm")
        return Reply(text: "\(verb) “\(title)” for \(formatter.string(from: date)).", saved: true)
    }
}
