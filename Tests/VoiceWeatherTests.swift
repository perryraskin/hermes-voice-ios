import CoreLocation
import XCTest
import WeatherKit
@testable import HermesVoice

final class VoiceWeatherTests: XCTestCase {
    private let zone = TimeZone(identifier: "America/New_York")!
    private let location = CLLocation(latitude: 40.7, longitude: -74)

    private func date(_ value: String) -> Date { ISO8601DateFormatter().date(from: value)! }
    private func celsius(_ value: Double) -> Measurement<UnitTemperature> { .init(value: value, unit: .celsius) }

    private func reading(_ date: String, _ degrees: Double, condition: String = "clear",
                         precipitation: Precipitation = .none, chance: Double = 0) -> VoiceForecast.Reading {
        .init(date: self.date(date), condition: condition, temperature: celsius(degrees),
              feelsLike: celsius(degrees), precipitation: precipitation, precipitationChance: chance)
    }

    private func day(_ date: String, _ low: Double, _ high: Double, condition: String) -> VoiceForecast.Day {
        .init(date: self.date(date), condition: condition, low: celsius(low), high: celsius(high))
    }

    func testOnlyTheCurrentFinalOwnerTranscriptMatchesAWeatherVerdict() {
        var turn = WeatherFinalTurn()
        XCTAssertFalse(turn.receive(id: "one", text: "Weather in Miami", isFinal: false, isOwner: true))
        XCTAssertFalse(turn.receive(id: "assistant", text: "Weather in Miami", isFinal: true, isOwner: false))
        XCTAssertFalse(turn.matches("Weather in Miami"))
        XCTAssertTrue(turn.receive(id: "one", text: "Weather in Miami?", isFinal: true, isOwner: true))
        XCTAssertTrue(turn.matches("weather in miami"))
        XCTAssertFalse(turn.receive(id: "one", text: "Weather in Miami?", isFinal: true, isOwner: true))
        XCTAssertTrue(turn.receive(id: "two", text: "Never mind", isFinal: true, isOwner: true))
        XCTAssertFalse(turn.matches("Weather in Miami"))
    }

    func testSegmentsOnlyMatchWhenEverySegmentInTheQuestionIsFinal() {
        var turn = WeatherFinalTurn()
        turn.started(id: "one")
        turn.started(id: "two")
        XCTAssertTrue(turn.receive(id: "two", text: "in Boston tomorrow?", isFinal: true, isOwner: true))
        XCTAssertFalse(turn.matches("What’s the weather in Boston tomorrow?"))
        XCTAssertFalse(turn.receive(id: "one", text: "What’s the weather", isFinal: true, isOwner: true))
        XCTAssertTrue(turn.matches("What's the weather in Boston tomorrow?"))
        turn.started(id: "three")
        XCTAssertFalse(turn.matches("What's the weather in Boston tomorrow?"))
        XCTAssertTrue(turn.receive(id: "three", text: "What’s the weather in Boston tomorrow?", isFinal: true, isOwner: true))
        XCTAssertTrue(turn.matches("What's the weather in Boston tomorrow?"))
    }

    func testMalformedWeatherVerdictDoesNotBlockDirectionsOrResults() throws {
        let payload = """
        {"pending":false,"ready":["result"],"navigation":[{"id":"nav","intent":"directions","destination":"Library"}],
         "weather":[{"id":"bad","owner_turn":["partial"],"period":"now","question":"forecast"}]}
        """
        let results = try JSONDecoder().decode(FishVoiceTransport.DeferredResults.self, from: Data(payload.utf8))
        XCTAssertEqual(results.navigation?.first?.destination, "Library")
        XCTAssertEqual(results.ready, ["result"])
        XCTAssertTrue(results.weather.isEmpty)
    }

    func testContextualWeatherKeepsBothPlacesAndDoesNotDecodeAQuestionTemplate() throws {
        let json = """
        {"id":"owner","owner_turn":"What about the gusts there after book club?",
         "places":["Lisbon, Portugal",null],"question":"Compare gusts after noon five days from now"}
        """
        let verdict = try JSONDecoder().decode(WeatherVerdict.self, from: Data(json.utf8))
        XCTAssertEqual(verdict.places, ["Lisbon, Portugal", nil])
        XCTAssertNil(verdict.intent)
    }

    func testContextualWeatherDecodesLocalSummaryForOnePlace() throws {
        let payload = """
        {"id":"weather","owner_turn":"Will it rain tomorrow in Boston?","places":["Boston"],
         "question":"Will it rain tomorrow in Boston?",
         "summary":{"period":"tomorrow","question":"rain"}}
        """
        let forecast = try JSONDecoder().decode(WeatherVerdict.self, from: Data(payload.utf8))
        XCTAssertEqual(forecast.intent, WeatherIntent(place: "Boston", period: .tomorrow, question: .rain))
    }

    @MainActor func testWeekendRequestsAllHoursAndReportsUnspecifiedPrecipitation() async throws {
        let now = date("2026-12-02T12:00:00Z") // Wednesday in New York.
        let saturday = date("2026-12-05T05:00:00Z")
        let monday = date("2026-12-07T05:00:00Z")
        let place = WeatherPlace(location: location, name: nil, timeZone: zone)
        let current = reading("2026-12-02T12:00:00Z", 10)
        let intent = WeatherIntent(place: nil, period: .weekend, question: .rain)
        let service = VoiceWeather(currentPlace: { place }, namedPlace: { _ in place }, forecast: { _, window in
            XCTAssertEqual(window, saturday..<monday)
            let days = (0..<48).map { index in
                VoiceForecast.Reading(date: saturday.addingTimeInterval(Double(index) * 3600),
                                      condition: "cloudy", temperature: self.celsius(10), feelsLike: self.celsius(10),
                                      precipitation: .none, precipitationChance: index == 41 ? 0.35 : 0)
            }
            let truncated = VoiceForecast(current: current, hourly: Array(days.prefix(25)), daily: [])
            XCTAssertThrowsError(try truncated.spoken(intent, at: now, place: place))
            return VoiceForecast(current: current, hourly: days, daily: [])
        }, now: { now })
        let answer = try await service.answer(intent)
        XCTAssertEqual(answer, "This weekend here, Apple Weather puts the peak hourly chance of precipitation at 35 percent.")
    }

    func testRainQuestionReportsLikelySnowOverUnspecifiedPrecipitation() throws {
        let now = date("2026-12-04T02:00:00Z")
        let place = WeatherPlace(location: location, name: "New York", timeZone: zone)
        let forecast = VoiceForecast(current: reading("2026-12-04T02:00:00Z", 1), hourly: [
            reading("2026-12-04T02:00:00Z", 1, chance: 0.15),
            reading("2026-12-04T03:00:00Z", 0, condition: "snowy", precipitation: .snow, chance: 0.8),
            reading("2026-12-04T04:00:00Z", 0)
        ], daily: [])
        let intent = WeatherIntent(place: "New York", period: .today, question: .rain)
        XCTAssertEqual(try forecast.spoken(intent, at: now, place: place),
                       "Today in New York, Apple Weather puts the peak hourly chance of snow at 80 percent.")
        let current = WeatherIntent(place: "New York", period: .now, question: .rain)
        XCTAssertEqual(try forecast.spoken(current, at: now, place: place),
                       "Right now in New York, Apple Weather reports clear conditions.")
    }

    @MainActor func testLocalCurrentWeatherSpeaksFahrenheitWithJacketAdvice() async throws {
        let now = date("2026-12-03T15:30:00Z")
        let place = WeatherPlace(location: location, name: nil, timeZone: zone)
        let service = VoiceWeather(currentPlace: { place }, namedPlace: { _ in
            XCTFail("A local question cannot geocode a city"); throw WeatherLookupFailure.unknownPlace
        }, forecast: { place, _ in
            XCTAssertEqual(place.coordinate.latitude, self.location.coordinate.latitude)
            return .init(current: self.reading("2026-12-03T15:00:00Z", 10), hourly: [], daily: [])
        }, now: { now })
        let spoken = try await service.answer(.init(place: nil, period: .now, question: .jacket))
        XCTAssertEqual(spoken, "It’s clear and 50 degrees Fahrenheit here right now. I’d bring a jacket.")
    }

    @MainActor func testNamedForecastWorksWithoutPhoneLocationPermission() async throws {
        let now = date("2026-12-04T02:00:00Z") // Thursday evening in Miami.
        let service = VoiceWeather(currentPlace: {
            XCTFail("Named weather must skip phone location"); throw NavigationFailure.permission
        }, namedPlace: { name in
            XCTAssertEqual(name, "Miami")
            return .init(location: self.location, name: name, timeZone: self.zone)
        }, forecast: { _, window in
            let hours = stride(from: window.lowerBound.timeIntervalSince1970, to: window.upperBound.timeIntervalSince1970, by: 3600).map {
                VoiceForecast.Reading(date: Date(timeIntervalSince1970: $0), condition: "rainy",
                                      temperature: self.celsius(20), feelsLike: self.celsius(20),
                                      precipitation: .rain, precipitationChance: 0.7)
            }
            return .init(current: self.reading("2026-12-04T02:00:00Z", 24),
                  hourly: hours,
                  daily: [self.day("2026-12-03T05:00:00Z", 20, 27, condition: "cloudy"),
                          self.day("2026-12-04T05:00:00Z", 21, 28, condition: "sunny")])
        }, now: { now })
        let today = try await service.answer(.init(place: "Miami", period: .today, question: .forecast))
        let tonight = try await service.answer(.init(place: "Miami", period: .tonight, question: .rain))
        let tomorrow = try await service.answer(.init(place: "Miami", period: .tomorrow, question: .forecast))
        XCTAssertEqual(today, "Today in Miami, it’ll be cloudy, with a high of 81 and a low of 68 degrees Fahrenheit.")
        XCTAssertEqual(tonight, "Tonight in Miami, Apple Weather puts the peak hourly chance of rain at 70 percent.")
        XCTAssertEqual(tomorrow, "Tomorrow in Miami, it’ll be sunny, with a high of 82 and a low of 70 degrees Fahrenheit.")
    }

    func testWeekendUsesDestinationDaysAcrossDaylightSaving() throws {
        let place = WeatherPlace(location: location, name: "New York", timeZone: zone)
        let forecast = VoiceForecast(current: reading("2026-10-30T20:00:00Z", 15), hourly: [],
                                     daily: [day("2026-10-31T04:00:00Z", 12, 17, condition: "sunny"),
                                             day("2026-11-01T04:00:00Z", 10, 20, condition: "cloudy")])
        let intent = WeatherIntent(place: "New York", period: .weekend, question: .forecast)
        XCTAssertEqual(try forecast.spoken(intent, at: date("2026-10-30T20:00:00Z"), place: place),
                       "This weekend in New York, it’ll be sunny Saturday and cloudy Sunday, with temperatures from 50 to 68 degrees Fahrenheit.")
        XCTAssertEqual(try forecast.spoken(intent, at: date("2026-11-01T16:00:00Z"), place: place),
                       "This weekend in New York, it’ll be cloudy, with a high of 68 and a low of 50 degrees Fahrenheit.")
        XCTAssertThrowsError(try forecast.spoken(intent, at: date("2026-11-02T16:00:00Z"), place: place))
    }

    @MainActor func testPermissionAndWeatherProviderErrorsHaveDistinctSpokenAnswers() async throws {
        let intent = WeatherIntent(place: nil, period: .now, question: .forecast)
        let place = WeatherPlace(location: location, name: nil, timeZone: zone)
        let deniedLocation = VoiceWeather(currentPlace: { throw NavigationFailure.permission },
                                          namedPlace: { _ in place }, forecast: { _, _ in
            XCTFail("Permission failure must stop the lookup"); throw WeatherError.unknown
        })
        let deniedWeather = VoiceWeather(currentPlace: { place }, namedPlace: { _ in place },
                                         forecast: { _, _ in throw WeatherError.permissionDenied })
        let outage = VoiceWeather(currentPlace: { place }, namedPlace: { _ in place },
                                  forecast: { _, _ in throw URLError(.notConnectedToInternet) })
        let locationAnswer = try await deniedLocation.answer(intent)
        let entitlementAnswer = try await deniedWeather.answer(intent)
        let outageAnswer = try await outage.answer(intent)
        XCTAssertEqual(locationAnswer, "For weather here, open Hermes settings on iPhone and allow location, or tell me a city.")
        XCTAssertEqual(entitlementAnswer, "Apple Weather didn't authorize this build.")
        XCTAssertEqual(outageAnswer, VoiceWeather.unavailable)
    }
}
