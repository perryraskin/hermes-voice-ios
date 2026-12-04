import CoreLocation
import Foundation
import MapKit
import WeatherKit

struct WeatherIntent: Decodable, Equatable {
    enum Period: String, Decodable {
        case now, today, tonight, tomorrow, weekend

        var spoken: String { self == .weekend ? "This weekend" : rawValue.capitalized }

        func window(at now: Date, calendar: Calendar) -> Range<Date> {
            let today = calendar.startOfDay(for: now)
            func day(_ offset: Int) -> Date { calendar.date(byAdding: .day, value: offset, to: today)! }
            switch self {
            case .now:
                let hour = calendar.dateInterval(of: .hour, for: now)!
                return hour.start..<hour.end
            case .today: return today..<day(1)
            case .tonight:
                let evening = calendar.date(bySettingHour: 18, minute: 0, second: 0, of: today)!
                let morning = calendar.date(bySettingHour: 6, minute: 0, second: 0, of: day(1))!
                return evening..<morning
            case .tomorrow: return day(1)..<day(2)
            case .weekend:
                let weekday = calendar.component(.weekday, from: now)
                // Sunday is the remaining day of the current weekend.
                let untilSaturday = weekday == 1 ? 0 : (7 - weekday)
                return day(untilSaturday)..<day(untilSaturday + (weekday == 1 ? 1 : 2))
            }
        }
    }

    enum Question: String, Decodable { case forecast, rain, jacket }

    let place: String?
    let period: Period
    let question: Question
}

struct WeatherVerdict: Decodable {
    let id: String
    let ownerTurn: String
    let intent: WeatherIntent?
    let places: [String?]?

    init(from decoder: Decoder) throws {
        enum Key: String, CodingKey { case id, places, summary, ownerTurn = "owner_turn" }
        let fields = try decoder.container(keyedBy: Key.self)
        id = try fields.decode(String.self, forKey: .id)
        ownerTurn = try fields.decode(String.self, forKey: .ownerTurn)
        places = try fields.decodeIfPresent([String?].self, forKey: .places)
        if let places, places.count == 1, let summary = try? fields.decode(WeatherIntent.self, forKey: .summary) {
            intent = WeatherIntent(place: places[0], period: summary.period, question: summary.question)
        } else {
            intent = places == nil ? try WeatherIntent(from: decoder) : nil
        }
    }
}

/// The callback's turn may reach the phone before the LiveKit final. A
/// partial or an assistant transcript never authorizes a weather lookup.
struct WeatherFinalTurn {
    private struct Segment {
        let id: String
        var text: String?
        var rawText: String?
        var date: Date
    }
    private var segments: [Segment] = []

    mutating func started(id: String, now: Date = .now) {
        guard !segments.contains(where: { $0.id == id }) else { return }
        segments.removeAll { now.timeIntervalSince($0.date) > 12 }
        segments.append(Segment(id: id, text: nil, rawText: nil, date: now))
        if segments.count > 6 { segments.removeFirst() }
    }

    @discardableResult
    mutating func receive(id: String, text: String, isFinal: Bool, isOwner: Bool, now: Date = .now) -> Bool {
        guard isFinal, isOwner else { return false }
        let normalized = Self.normalize(text)
        guard !normalized.isEmpty else { return false }
        started(id: id, now: now)
        guard let index = segments.firstIndex(where: { $0.id == id }) else { return false }
        segments[index].rawText = text
        guard segments[index].text != normalized else { return false }
        segments[index].text = normalized
        segments[index].date = now
        return index == segments.indices.last
    }

    func matches(_ ownerTurn: String, now: Date = .now) -> Bool {
        matchingFinalID(ownerTurn, now: now) != nil
    }

    func matchingFinalID(_ ownerTurn: String, now: Date = .now, preservingPunctuation: Bool = false) -> String? {
        let target = preservingPunctuation ? Self.speechText(ownerTurn) : Self.normalize(ownerTurn)
        guard !target.isEmpty else { return nil }
        var suffix = ""
        for segment in segments.reversed() {
            let text = preservingPunctuation ? segment.rawText.map(Self.speechText) : segment.text
            guard let text, now.timeIntervalSince(segment.date) <= 12 else { return nil }
            suffix = suffix.isEmpty ? text : text + " " + suffix
            if suffix == target { return segments.last?.id }
            if !target.hasSuffix(" " + suffix) { return nil }
        }
        return nil
    }

    private static func speechText(_ text: String) -> String {
        text.lowercased().split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }

    private static func normalize(_ text: String) -> String {
        text.folding(options: [.caseInsensitive, .diacriticInsensitive], locale: Locale(identifier: "en_US"))
            .components(separatedBy: CharacterSet.alphanumerics.inverted)
            .filter { !$0.isEmpty }
            .joined(separator: " ")
    }
}

struct WeatherPlace {
    let location: CLLocation
    let name: String?
    let timeZone: TimeZone
}

struct VoiceForecast {
    struct Reading {
        let date: Date
        let condition: String
        let temperature: Measurement<UnitTemperature>
        let feelsLike: Measurement<UnitTemperature>
        let precipitation: Precipitation
        let precipitationChance: Double

        var possibleRain: Bool {
            precipitation == .rain || precipitation == .mixed || precipitation == .none
        }
    }

    struct Day {
        let date: Date
        let condition: String
        let low: Measurement<UnitTemperature>
        let high: Measurement<UnitTemperature>
    }

    let current: Reading
    let hourly: [Reading]
    let daily: [Day]

    func spoken(_ intent: WeatherIntent, at now: Date, place: WeatherPlace) throws -> String {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = place.timeZone
        let window = intent.period.window(at: now, calendar: calendar)
        let location = place.name.map { " in \($0)" } ?? " here"
        let period = intent.period.spoken + location
        let remaining = VoiceForecast.hourlyWindow(window, at: now, calendar: calendar)
        let hours = hourly.filter { remaining.contains($0.date) }.sorted { $0.date < $1.date }
        let days = daily.filter { window.contains(calendar.startOfDay(for: $0.date)) }.sorted { $0.date < $1.date }
        let needHours = (intent.question == .rain && intent.period != .now) || intent.period == .tonight
            || (intent.question == .jacket && intent.period != .now)
        if needHours {
            guard let first = hours.first, let last = hours.last,
                  first.date.timeIntervalSince(remaining.lowerBound) < 3600,
                  remaining.upperBound.timeIntervalSince(last.date) <= 3600,
                  zip(hours, hours.dropFirst()).allSatisfy({ $1.date.timeIntervalSince($0.date) <= 3600 }) else {
                throw WeatherLookupFailure.unavailable
            }
        }

        if intent.question == .rain {
            if intent.period == .now {
                return "Right now\(location), Apple Weather reports \(current.condition) conditions."
            }
            guard let peak = hours.max(by: { $0.precipitationChance < $1.precipitationChance }),
                  peak.precipitationChance > 0 else {
                return "\(period), Apple Weather doesn't expect rain."
            }
            let type = peak.precipitation == .none || peak.precipitation == .mixed
                ? "precipitation" : peak.precipitation.rawValue
            let percent = Int((min(peak.precipitationChance, 1) * 100).rounded())
            if percent == 0 { return "\(period), Apple Weather puts the chance of \(type) below one percent." }
            let peakHourly = hours.count > 1 ? "peak hourly " : ""
            return "\(period), Apple Weather puts the \(peakHourly)chance of \(type) at \(percent) percent."
        }

        let forecast: String
        switch intent.period {
        case .now:
            let degrees = Self.fahrenheit(current.temperature)
            forecast = place.name == nil
                ? "It’s \(current.condition) and \(degrees) degrees Fahrenheit here right now."
                : "Right now\(location), it’s \(current.condition) and \(degrees) degrees Fahrenheit."
        case .tonight:
            guard let first = hours.first, let low = hours.map(\.temperature).min() else {
                throw WeatherLookupFailure.unavailable
            }
            forecast = "\(period), it’ll be \(first.condition) early, with a low around \(Self.fahrenheit(low)) degrees Fahrenheit."
        case .today, .tomorrow, .weekend:
            let expectedDays = calendar.dateComponents([.day], from: window.lowerBound, to: window.upperBound).day
            guard days.count == expectedDays, let low = days.map(\.low).min(), let high = days.map(\.high).max() else {
                throw WeatherLookupFailure.unavailable
            }
            if days.count == 1, let day = days.first {
                forecast = "\(period), it’ll be \(day.condition), with a high of \(Self.fahrenheit(high)) and a low of \(Self.fahrenheit(low)) degrees Fahrenheit."
            } else {
                forecast = "\(period), it’ll be \(days[0].condition) Saturday and \(days[1].condition) Sunday, with temperatures from \(Self.fahrenheit(low)) to \(Self.fahrenheit(high)) degrees Fahrenheit."
            }
        }

        guard intent.question == .jacket else { return forecast }
        let apparent = intent.period == .now ? current.feelsLike : hours.map(\.feelsLike).min()
        guard let apparent else { throw WeatherLookupFailure.unavailable }
        if Self.fahrenheit(apparent) < 60 { return forecast + " I’d bring a jacket." }
        if hours.contains(where: { $0.possibleRain && $0.precipitationChance >= 0.4 }) {
            return forecast + " I’d take a light rain jacket."
        }
        return forecast + " You probably don’t need a jacket."
    }

    static func hourlyWindow(_ period: Range<Date>, at now: Date, calendar: Calendar) -> Range<Date> {
        let hour = calendar.dateInterval(of: .hour, for: now)!.start
        return max(period.lowerBound, hour)..<period.upperBound
    }

    private static func fahrenheit(_ temperature: Measurement<UnitTemperature>) -> Int {
        Int(temperature.converted(to: .fahrenheit).value.rounded())
    }
}

enum WeatherLookupFailure: Error {
    case unknownPlace, ambiguousPlace, unavailable
}

@MainActor struct VoiceWeather {
    let currentPlace: () async throws -> WeatherPlace
    let namedPlace: (String) async throws -> WeatherPlace
    let forecast: (CLLocation, Range<Date>) async throws -> VoiceForecast
    var now: () -> Date = Date.init

    static let unavailable = "I couldn't get the forecast from Apple Weather. Please try again shortly."

    func answer(_ intent: WeatherIntent) async throws -> String {
        do {
            let place: WeatherPlace
            if let name = intent.place { place = try await namedPlace(name) }
            else { place = try await currentPlace() }
            try Task.checkCancellation()
            let reference = now()
            var calendar = Calendar(identifier: .gregorian)
            calendar.timeZone = place.timeZone
            let window = VoiceForecast.hourlyWindow(intent.period.window(at: reference, calendar: calendar),
                                                    at: reference, calendar: calendar)
            let conditions = try await forecast(place.location, window)
            try Task.checkCancellation()
            return try conditions.spoken(intent, at: reference, place: place)
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            return Self.failure(error)
        }
    }

    static func failure(_ error: Error) -> String {
        switch error {
        case NavigationFailure.permission:
            return "For weather here, open Hermes settings on iPhone and allow location, or tell me a city."
        case NavigationFailure.location:
            return "I couldn't get your current location. Try again or tell me a city."
        case WeatherError.permissionDenied:
            return "Apple Weather didn't authorize this build."
        case WeatherLookupFailure.unknownPlace:
            return "I couldn't find that place in Apple Maps. Which area did you mean?"
        case WeatherLookupFailure.ambiguousPlace:
            return "Which city did you mean? A state or country would help."
        default: return unavailable
        }
    }

    static func live() -> VoiceWeather {
        let locator = NavigationLocation()
        return VoiceWeather(currentPlace: {
            switch CLLocationManager().authorizationStatus {
            case .authorizedAlways, .authorizedWhenInUse: break
            default: throw NavigationFailure.permission
            }
            let location = try await locator.current()
            return WeatherPlace(location: location, name: nil, timeZone: .autoupdatingCurrent)
        }, namedPlace: { query in
            guard let request = MKGeocodingRequest(addressString: query) else { throw WeatherLookupFailure.unknownPlace }
            let items = try await withTaskCancellationHandler {
                try await request.mapItems
            } onCancel: {
                Task { @MainActor in request.cancel() }
            }
            let places = items.filter { $0.timeZone != nil }
            guard let place = places.first, let timeZone = place.timeZone else {
                throw WeatherLookupFailure.unknownPlace
            }
            if places.dropFirst().contains(where: { $0.location.distance(from: place.location) > 20_000 }) {
                throw WeatherLookupFailure.ambiguousPlace
            }
            return WeatherPlace(location: place.location, name: place.name ?? query, timeZone: timeZone)
        }, forecast: { location, window in
            let (current, hourly, daily) = try await WeatherService.shared.weather(
                for: location, including: .current, .hourly(startDate: window.lowerBound, endDate: window.upperBound), .daily
            )
            return VoiceForecast(
                current: .init(date: current.date, condition: current.condition.description.lowercased(),
                               temperature: current.temperature, feelsLike: current.apparentTemperature,
                               precipitation: .none, precipitationChance: 0),
                hourly: hourly.map { hour in
                    .init(date: hour.date, condition: hour.condition.description.lowercased(),
                          temperature: hour.temperature, feelsLike: hour.apparentTemperature,
                          precipitation: hour.precipitation, precipitationChance: hour.precipitationChance)
                },
                daily: daily.map { .init(date: $0.date, condition: $0.condition.description.lowercased(),
                                         low: $0.lowTemperature, high: $0.highTemperature) }
            )
        })
    }
}

/// Measured data only. The host answers the natural question after receiving
/// local clocks and readings. The transport never transfers device coordinates.
struct WeatherReadings {
    let fields: [String: Any]
}

@MainActor struct ContextualWeather {
    let places: VoiceWeather
    var now: () -> Date = Date.init

    func fetch(_ queries: [String?]) async throws -> [WeatherReadings] {
        guard (1...2).contains(queries.count) else { throw WeatherLookupFailure.unavailable }
        if queries.count == 1 { return [try await fetch(queries[0])] }
        async let first = fetch(queries[0])
        async let second = fetch(queries[1])
        return try await [first, second]
    }

    private func fetch(_ query: String?) async throws -> WeatherReadings {
        let place: WeatherPlace
        if let query { place = try await places.namedPlace(query) }
        else { place = try await places.currentPlace() }
        try Task.checkCancellation()
        let reference = now()
        let start = Date(timeIntervalSince1970: floor(reference.timeIntervalSince1970 / 3600) * 3600)
        let (current, hourly, daily, minute, alerts) = try await WeatherService.shared.weather(
            for: place.location, including: .current,
            .hourly(startDate: start, endDate: start.addingTimeInterval(240 * 3600)), .daily, .minute, .alerts)
        try Task.checkCancellation()

        let formatter = ISO8601DateFormatter()
        formatter.timeZone = place.timeZone
        func time(_ date: Date) -> String { formatter.string(from: date) }
        func temperature(_ value: Measurement<UnitTemperature>) -> Double {
            round(value.converted(to: .fahrenheit).value * 10) / 10
        }
        func percent(_ value: Double) -> Double { round(value * 100) }
        func speed(_ value: Measurement<UnitSpeed>) -> Double { round(value.converted(to: .milesPerHour).value) }
        func distance(_ value: Measurement<UnitLength>) -> Double {
            round(value.converted(to: .miles).value * 10) / 10
        }
        func inches(_ value: Measurement<UnitLength>) -> Double {
            round(value.converted(to: .inches).value * 100) / 100
        }
        let currentFields: [String: Any] = [
            "time": time(current.date), "condition": current.condition.description,
            "temp_F": temperature(current.temperature), "feels_F": temperature(current.apparentTemperature),
            "dewpoint_F": temperature(current.dewPoint), "cloud_pct": percent(current.cloudCover),
            "humidity_pct": percent(current.humidity), "wind_mph": speed(current.wind.speed),
            "wind_from_deg": current.wind.direction.value,
            "uv_index": current.uvIndex.value, "visibility_miles": distance(current.visibility),
            "pressure_hPa": current.pressure.converted(to: .hectopascals).value,
            "precipitation_mm_per_hour": current.precipitationIntensity.converted(to: .metersPerSecond).value * 3_600_000
        ]
        let hours: [[Any]] = hourly.prefix(240).map { hour in
            [time(hour.date), hour.condition.description, temperature(hour.temperature),
             temperature(hour.apparentTemperature), String(describing: hour.precipitation),
             percent(hour.precipitationChance), inches(hour.precipitationAmount), inches(hour.snowfallAmount),
             speed(hour.wind.speed), hour.wind.gust.map(speed) as Any? ?? NSNull(), hour.wind.direction.value,
             percent(hour.humidity), percent(hour.cloudCover), hour.uvIndex.value,
             distance(hour.visibility), temperature(hour.dewPoint), round(hour.pressure.converted(to: .hectopascals).value)]
        }
        let days: [[Any]] = daily.prefix(10).map { day in
            [time(day.date), day.condition.description, temperature(day.lowTemperature), temperature(day.highTemperature),
             percent(day.precipitationChance), String(describing: day.precipitation),
             inches(day.precipitationAmountByType.rainfall), inches(day.snowfallAmount),
             day.uvIndex.value, day.sun.sunrise.map(time) as Any? ?? NSNull(), day.sun.sunset.map(time) as Any? ?? NSNull()]
        }
        let minutes: [[Any]]? = minute?.prefix(61).map { sample in
            [time(sample.date), String(describing: sample.precipitation), percent(sample.precipitationChance)]
        }
        let alertSummaries: [String]? = alerts?.map(\.summary)
        return WeatherReadings(fields: [
            "place": place.name ?? query ?? "current location", "local_now": time(reference),
            "timezone": place.timeZone.identifier, "current": currentFields,
            "hourly_columns": ["time", "condition", "temp_F", "feels_F", "precipitation_type", "precipitation_pct",
                               "precipitation_inches", "snow_inches", "wind_mph", "gust_mph", "wind_from_deg",
                               "humidity_pct", "cloud_pct", "uv_index", "visibility_miles", "dewpoint_F", "pressure_hPa"],
            "hourly": hours,
            "daily_columns": ["time", "condition", "low_F", "high_F", "precipitation_pct", "precipitation_type",
                              "rain_inches", "snow_inches", "uv_index", "sunrise", "sunset"],
            "daily": days, "minute_columns": ["time", "precipitation_type", "precipitation_pct"],
            "minute": minutes as Any? ?? NSNull(), "alerts": alertSummaries as Any? ?? NSNull()
        ])
    }
}
