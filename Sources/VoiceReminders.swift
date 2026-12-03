import EventKit
import Foundation

struct ReminderVerdict: Decodable {
    enum Kind: String, Decodable {
        case reminder, reminderTime = "reminder_time", unsupported = "reminder_unsupported"
    }

    let id: String
    let ownerTurn: String
    let intent: Kind
    let title: String?
    let timing: String?

    enum CodingKeys: String, CodingKey {
        case id, ownerTurn = "owner_turn", intent, title, timing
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

struct ReminderSchedule {
    enum Resolution {
        case due(DateComponents?)
        case meridiem(day: Date?, hour: Int, minute: Int)
        case invalid
    }

    static func resolve(_ timing: String?, now: Date, calendar: Calendar) -> Resolution {
        guard var text = timing.map(normalize) else { return .due(nil) }
        if text.hasPrefix("on ") { text.removeFirst(3) }
        if text.hasPrefix("this ") { text.removeFirst(5) }
        if text == "evening" { text = "tonight" }
        if let parts = capture(#"^in ([a-z0-9 -]+) (minutes?|hours?)$"#, text),
           let value = ["a", "an"].contains(parts[0]) ? 1 : number(parts[0]), (1...1440).contains(value) {
            let date = now.addingTimeInterval(Double(value * (parts[1].hasPrefix("hour") ? 3600 : 60)))
            return .due(components(date, timed: true, calendar: calendar))
        }

        let today = calendar.startOfDay(for: now)
        var day: Date?
        let days = ["today", "tonight", "tomorrow", "sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]
        // The classifier preserves the owner's words. Accept either order of
        // the day and clock, as in "at 9 tomorrow" and "tomorrow at 9".
        if let name = days.first(where: { text.split(separator: " ").contains(Substring($0)) }) {
            switch name {
            case "today", "tonight": day = today
            case "tomorrow": day = calendar.date(byAdding: .day, value: 1, to: today)
            default:
                let weekday = days.firstIndex(of: name)! - 2
                let delta = (weekday - calendar.component(.weekday, from: today) + 7) % 7
                let explicitlyNext = text.hasPrefix("next ") || text.hasSuffix(" next " + name)
                day = calendar.date(byAdding: .day, value: delta == 0 && explicitlyNext ? 7 : delta, to: today)
                text = text.replacingOccurrences(of: "next " + name, with: name)
            }
            text = text.split(separator: " ").filter { $0 != name }.joined(separator: " ")
            if text.isEmpty {
                if name == "tonight" { return clock(day: day, hour: 19, minute: 0, now: now, calendar: calendar) }
                return .due(day.map { components($0, timed: false, calendar: calendar) })
            }
            if name == "tonight", let parts = clockParts(text), parts.meridiem.isEmpty, (1...12).contains(parts.hour) {
                let eveningDay = parts.hour == 12 ? calendar.date(byAdding: .day, value: 1, to: today) : day
                return clock(day: eveningDay, hour: parts.hour == 12 ? 0 : parts.hour + 12,
                             minute: parts.minute, now: now, calendar: calendar)
            }
        }
        guard let parts = clockParts(text) else { return .invalid }
        let hour = parts.hour
        let minute = parts.minute
        if parts.meridiem.isEmpty && (1...12).contains(hour) {
            return .meridiem(day: day, hour: hour, minute: minute)
        }
        if parts.meridiem.isEmpty {
            return clock(day: day, hour: hour, minute: minute, now: now, calendar: calendar)
        }
        guard (1...12).contains(hour) else { return .invalid }
        return clock(day: day, hour: hour % 12 + (parts.meridiem == "pm" ? 12 : 0),
                     minute: minute, now: now, calendar: calendar)
    }

    static func clarify(_ response: String, day: Date?, hour: Int, minute: Int,
                        now: Date, calendar: Calendar) -> Resolution {
        var text = normalize(response)
        if text.hasSuffix(" please") { text = String(text.dropLast(7)).trimmingCharacters(in: CharacterSet(charactersIn: ", ")) }
        let part: String
        switch text {
        case "am", "in the morning", "the morning", "morning": part = "am"
        case "pm", "in the evening", "evening", "in the afternoon", "afternoon": part = "pm"
        default:
            guard let said = clockParts(text), said.hour == hour,
                  said.minute == minute, !said.meridiem.isEmpty else { return .invalid }
            part = said.meridiem
        }
        return clock(day: day, hour: hour % 12 + (part == "pm" ? 12 : 0),
                     minute: minute, now: now, calendar: calendar)
    }

    private static func clock(day: Date?, hour: Int, minute: Int, now: Date, calendar: Calendar) -> Resolution {
        guard (0...23).contains(hour), (0...59).contains(minute) else { return .invalid }
        let start = day ?? calendar.startOfDay(for: now)
        func at(_ day: Date, repeated: Calendar.RepeatedTimePolicy) -> Date? {
            calendar.date(bySettingHour: hour, minute: minute, second: 0, of: day,
                          matchingPolicy: .strict, repeatedTimePolicy: repeated)
                .flatMap { calendar.isDate($0, inSameDayAs: day) ? $0 : nil }
        }
        guard let first = at(start, repeated: .first) else { return .invalid }
        let targetDay = day == nil && first <= now ? calendar.date(byAdding: .day, value: 1, to: start) : start
        guard let targetDay, let target = at(targetDay, repeated: .first),
              target == at(targetDay, repeated: .last), target > now else { return .invalid }
        return .due(components(target, timed: true, calendar: calendar))
    }

    private static func components(_ date: Date, timed: Bool, calendar: Calendar) -> DateComponents {
        var fields: Set<Calendar.Component> = [.year, .month, .day]
        if timed { fields.formUnion([.hour, .minute, .second]) }
        var result = calendar.dateComponents(fields, from: date)
        result.calendar = calendar
        if timed { result.timeZone = calendar.timeZone }
        return result
    }

    private static func clockParts(_ phrasing: String) -> (hour: Int, minute: Int, meridiem: String)? {
        let text = phrasing.replacingOccurrences(of: " o’clock", with: "")
            .replacingOccurrences(of: " o'clock", with: "")
            .replacingOccurrences(of: " in the morning", with: " am")
            .replacingOccurrences(of: " in the afternoon", with: " pm")
            .replacingOccurrences(of: " in the evening", with: " pm")
        if ["noon", "at noon"].contains(text) { return (12, 0, "pm") }
        if ["midnight", "at midnight"].contains(text) { return (12, 0, "am") }
        guard let parts = capture(#"^(?:at )?(\d{1,2}|[a-z]+?)(?::(\d{2}))? *(am|pm)?$"#, text),
              let hour = number(parts[0]) else { return nil }
        return (hour, Int(parts[1]) ?? 0, parts[2])
    }

    private static func number(_ text: String) -> Int? {
        if let value = Int(text) { return value }
        let units = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
                     "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
                     "eighteen", "nineteen"]
        if let index = units.firstIndex(of: text) { return index }
        let parts = text.split(whereSeparator: { $0 == " " || $0 == "-" }).map(String.init)
        let tens = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
        guard let first = parts.first, let index = tens.firstIndex(of: first) else { return nil }
        let value = (index + 2) * 10
        if parts.count == 1 { return value }
        guard parts.count == 2, let unit = units.firstIndex(of: parts[1]), (1...9).contains(unit) else { return nil }
        return value + unit
    }

    private static func normalize(_ text: String) -> String {
        text.lowercased().replacingOccurrences(of: "a.m.", with: "am").replacingOccurrences(of: "p.m.", with: "pm")
            .replacingOccurrences(of: "a m", with: "am").replacingOccurrences(of: "p m", with: "pm")
            .trimmingCharacters(in: CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: ".,?!")))
            .split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }

    private static func capture(_ pattern: String, _ text: String) -> [String]? {
        guard let regex = try? NSRegularExpression(pattern: pattern),
              let match = regex.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) else { return nil }
        return (1..<match.numberOfRanges).map { index in
            Range(match.range(at: index), in: text).map { String(text[$0]) } ?? ""
        }
    }
}

@MainActor final class VoiceReminders {
    static let setup = "I couldn’t save that. When parked, open Hermes Settings and tap Allow Reminders access."
    static let denied = "I couldn’t save that. When parked, go to iPhone Settings, Privacy and Security, Reminders, and give Hermes full access."
    static let unsupported = "I can save one reminder in your default list. Please give me a title and, if needed, a day and time."
    static let invalidTime = "I couldn’t pin down the time. Please ask again with a day and exact time."
    static let uncertain = "Please check Apple Reminders before asking me to save that again."

    struct Reply {
        let text: String
        var clarifying = false
    }

    private struct Pending {
        let title: String
        let day: Date?
        let hour: Int
        let minute: Int
        let expires: Date
        let calendar: Calendar
    }

    private var pending: Pending?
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
        let previous = pending
        pending = nil
        if verdict.intent == .unsupported { return Reply(text: Self.unsupported) }
        let status = authorization()
        guard status == .fullAccess else { return Reply(text: status == .notDetermined ? Self.setup : Self.denied) }
        let date = now()
        let local = calendar()
        let title: String
        let schedule: ReminderSchedule.Resolution
        if verdict.intent == .reminderTime {
            guard let previous, previous.expires > date, previous.calendar.timeZone == local.timeZone
            else { return Reply(text: Self.invalidTime) }
            title = previous.title
            schedule = ReminderSchedule.clarify(verdict.ownerTurn, day: previous.day, hour: previous.hour,
                                                minute: previous.minute, now: date, calendar: previous.calendar)
        } else {
            guard let value = verdict.title, !value.isEmpty, value.count <= 200 else {
                return Reply(text: Self.unsupported)
            }
            title = value
            schedule = ReminderSchedule.resolve(verdict.timing, now: date, calendar: local)
        }
        switch schedule {
        case .invalid: return Reply(text: Self.invalidTime)
        case .meridiem(let day, let hour, let minute):
            let time = minute == 0 ? String(hour) : String(format: "%d:%02d", hour, minute)
            pending = Pending(title: title, day: day, hour: hour, minute: minute,
                              expires: date.addingTimeInterval(45), calendar: local)
            return Reply(text: "Did you mean \(time) AM or \(time) PM?", clarifying: true)
        case .due(let due): return save(title, due: due, calendar: local)
        }
    }

    private func save(_ title: String, due: DateComponents?, calendar: Calendar) -> Reply {
        let store = providedStore ?? EKEventStore()
        guard let list = store.defaultCalendarForNewReminders(), list.allowsContentModifications else {
            return Reply(text: "I couldn’t save that. Set a writable default list in Apple Reminders.")
        }
        let reminder = EKReminder(eventStore: store)
        reminder.title = title
        reminder.calendar = list
        reminder.startDateComponents = due
        reminder.dueDateComponents = due
        let date = due.flatMap { calendar.date(from: $0) }
        if due?.hour != nil, let date { reminder.addAlarm(EKAlarm(absoluteDate: date)) }
        do {
            try store.save(reminder, commit: true)
        } catch {
            return Reply(text: Self.uncertain)
        }
        guard let date else { return Reply(text: "Saved “\(title)” in Apple Reminders.") }
        let formatter = DateFormatter()
        formatter.calendar = calendar
        formatter.timeZone = calendar.timeZone
        formatter.setLocalizedDateFormatFromTemplate(due?.hour == nil ? "EEE MMM d" : "EEE MMM d jm")
        return Reply(text: "Saved “\(title)” for \(formatter.string(from: date)).")
    }
}
