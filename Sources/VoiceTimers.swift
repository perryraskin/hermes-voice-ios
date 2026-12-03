import AlarmKit
import Foundation
import SwiftUI

struct TimerVerdict: Decodable {
    enum Kind: String, Decodable {
        case set = "timer_set"
        case duration = "timer_duration"
        case query = "timer_query"
        case cancel = "timer_cancel"
        case keep = "timer_keep"
    }

    let id: String
    let ownerTurn: String
    let intent: Kind
    let seconds: Int?

    enum CodingKeys: String, CodingKey {
        case id, ownerTurn = "owner_turn", intent, seconds
    }
}

private struct HermesTimerMetadata: AlarmMetadata {}

@MainActor final class VoiceTimers {
    static let shared = VoiceTimers()
    nonisolated static let alarmID = UUID(uuidString: "77D0CF75-B6C9-4C0D-B807-712F80344CF8")!
    static let durationQuestion = "How long should I set the timer for?"

    private let manager: AlarmManager
    private let id: UUID
    private var processing = false

    init(manager: AlarmManager = .shared, id: UUID = VoiceTimers.alarmID) {
        self.manager = manager
        self.id = id
    }

    func answer(_ verdict: TimerVerdict) async -> PhoneActionReply {
        if verdict.intent == .set || verdict.intent == .duration {
            guard let seconds = verdict.seconds, (1...86_400).contains(seconds) else {
                if verdict.intent == .set {
                    return PhoneActionReply(text: Self.durationQuestion, clarifying: true)
                }
                return PhoneActionReply(text: "I still need a duration with units. Please ask to set the timer again.")
            }
        }
        guard !processing else {
            return PhoneActionReply(text: "I’m still handling the previous timer request.")
        }
        guard verdict.intent == .keep || manager.authorizationState == .authorized else {
            return PhoneActionReply(text: "When parked, open Hermes Settings and allow timer alerts.")
        }
        processing = true
        defer { processing = false }
        do {
            let alarm = verdict.intent == .keep ? nil : try manager.alarms.first { $0.id == id }
            switch verdict.intent {
            case .keep:
                return PhoneActionReply(text: "I left the timer as it was.")
            case .set, .duration:
                guard alarm == nil else {
                    return PhoneActionReply(text: "There’s already a Hermes timer. Cancel it before setting another.")
                }
                guard let seconds = verdict.seconds else { return PhoneActionReply(text: Self.durationQuestion) }
                let due = Date.now.addingTimeInterval(TimeInterval(seconds))
                let attributes = AlarmAttributes(
                    presentation: AlarmPresentation(alert: .init(title: "Hermes timer finished")),
                    metadata: HermesTimerMetadata(), tintColor: .green)
                let configuration = AlarmManager.AlarmConfiguration.alarm(
                    schedule: .fixed(due), attributes: attributes, sound: .named("HermesTimer.caf"))
                _ = try await manager.schedule(id: id, configuration: configuration)
                return PhoneActionReply(text: "Timer set for \(Self.duration(seconds)).")
            case .query:
                guard let alarm else { return PhoneActionReply(text: "There’s no Hermes timer running.") }
                if alarm.state == .alerting { return PhoneActionReply(text: "Your Hermes timer is ringing.") }
                guard case .fixed(let date) = alarm.schedule else {
                    return PhoneActionReply(text: "I couldn’t read the time left on the Hermes timer.")
                }
                let seconds = Int(ceil(date.timeIntervalSinceNow))
                return PhoneActionReply(text: seconds > 0 ? "\(Self.duration(seconds)) left." : "Time’s up.")
            case .cancel:
                guard let alarm else { return PhoneActionReply(text: "There’s no Hermes timer to cancel.") }
                if alarm.state == .alerting {
                    try manager.stop(id: id)
                    return PhoneActionReply(text: "Timer stopped.")
                }
                try manager.cancel(id: id)
                return PhoneActionReply(text: "Timer cancelled.")
            }
        } catch {
            return PhoneActionReply(text: "I couldn’t confirm what happened. Please check the Hermes timer before asking again.")
        }
    }

    private static func duration(_ seconds: Int) -> String {
        Duration.seconds(seconds).formatted(.units(allowed: [.hours, .minutes, .seconds], width: .wide))
    }
}
