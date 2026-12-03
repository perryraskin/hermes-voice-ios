import XCTest
import CoreLocation
import MapKit
import UIKit
@testable import HermesVoice

final class NavigationTests: XCTestCase {
    @MainActor func testCarPlayReceivesNativeDrivingDirectionsToTheSelectedPlace() async throws {
        let origin = CLLocation(latitude: 40.8, longitude: -74.2)
        let name = "FedEx Office Print & Ship Center"
        let selected = Self.place(name, 40.81)
        let farther = Self.place(name, 40.9)
        let carPlayScene = try XCTUnwrap(UIApplication.shared.connectedScenes.first)
        let dispatched = expectation(description: "CarPlay received the directions request")
        let nav = VoiceNavigation(location: { origin }, search: { _, _ in
            [farther, selected]
        }, match: { _, _ in .matches([0, 1]) }, open: { route in
            await NavigationMaps.open(route, carPlayScene: carPlayScene, nativeOpen: { item, options, scene in
                XCTAssertTrue(scene === carPlayScene)
                XCTAssertEqual(options[MKLaunchOptionsDirectionsModeKey] as? String, MKLaunchOptionsDirectionsModeDriving)
                XCTAssertTrue(item === selected)
                XCTAssertEqual(item.name, name)
                XCTAssertEqual(item.location.coordinate.latitude, 40.81)
                XCTAssertEqual(item.location.coordinate.longitude, -74.2)
                dispatched.fulfill()
                return true
            }, openURL: { _, _ in
                XCTFail("A successful named handoff should finish routing")
                return false
            })
        }, say: { _ in XCTFail("The directions request failed") })

        nav.receive(.directions("FedEx Office"), id: "carplay")
        await fulfillment(of: [dispatched], timeout: 2)
    }

    @MainActor func testBothCarPlayAttemptsFailThenIPhoneReceivesTheNamedBranchWithoutAPlaceID() async throws {
        let origin = CLLocationCoordinate2D(latitude: 40.8, longitude: -74.2)
        let selected = Self.place("FedEx Office Print & Ship Center", 40.81)
        let route = NavigationDirections(origin: origin, destination: selected)
        let carPlayScene = try XCTUnwrap(UIApplication.shared.connectedScenes.first)

        for iPhoneOpened in [true, false] {
            var attempts: [String] = []
            let opened = await NavigationMaps.open(route, carPlayScene: carPlayScene, nativeOpen: { item, options, scene in
                attempts.append(scene == nil ? "iPhone map item" : "CarPlay map item")
                if let scene { XCTAssertTrue(scene === carPlayScene) }
                XCTAssertTrue(item === selected)
                XCTAssertEqual(item.name, "FedEx Office Print & Ship Center")
                XCTAssertEqual(item.location.coordinate.latitude, 40.81)
                XCTAssertEqual(item.location.coordinate.longitude, -74.2)
                XCTAssertEqual(options[MKLaunchOptionsDirectionsModeKey] as? String, MKLaunchOptionsDirectionsModeDriving)
                return scene == nil && iPhoneOpened
            }, openURL: { url, scene in
                attempts.append("CarPlay link")
                XCTAssertTrue(scene === carPlayScene)
                XCTAssertEqual(url.scheme, "maps")
                XCTAssertEqual(URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems, [
                    URLQueryItem(name: "daddr", value: "40.81,-74.2"),
                    URLQueryItem(name: "dirflg", value: "d"),
                ])
                return false
            })
            XCTAssertEqual(opened, iPhoneOpened)
            XCTAssertEqual(attempts, ["CarPlay map item", "CarPlay link", "iPhone map item"])
        }
    }

    @MainActor func testCarPlayBackupStaysOnCarPlayIfTheNamedHandoffIsRejected() async throws {
        let origin = CLLocationCoordinate2D(latitude: 40.8, longitude: -74.2)
        let route = NavigationDirections(origin: origin, destination: Self.place("Library", 40.81))
        let carPlayScene = try XCTUnwrap(UIApplication.shared.connectedScenes.first)
        var attempts: [String] = []

        let opened = await NavigationMaps.open(route, carPlayScene: carPlayScene, nativeOpen: { _, _, scene in
            XCTAssertTrue(scene === carPlayScene)
            attempts.append("CarPlay map item")
            return false
        }, openURL: { url, scene in
            XCTAssertTrue(scene === carPlayScene)
            XCTAssertEqual(url.scheme, "maps")
            attempts.append("CarPlay link")
            return true
        })

        XCTAssertTrue(opened)
        XCTAssertEqual(attempts, ["CarPlay map item", "CarPlay link"])
    }

    /// Perry's case: several Kessler locations plus an unrelated place. The host
    /// says which results are the requested place; the nearest of those opens.
    @MainActor func testHostVerdictOpensNearestMatchingBranchOnce() async throws {
        let session = VoiceSession()
        session.showConversationFixture()
        defer { session.end() }
        var opened: [MKMapItem] = []
        var asked: [(String, [NavigationCandidate])] = []
        let dispatched = expectation(description: "Maps received the selected branch")
        let origin = CLLocation(latitude: 40.8, longitude: -74.2)
        session.navigation = VoiceNavigation(location: { origin }, search: { _, _ in
            [Self.place("Kessler Institute for Rehabilitation", 41.0), Self.place("Kessler Diner", 40.805),
             Self.place("Kessler Institute for Rehabilitation", 40.81), Self.place("Kessler Rehabilitation Center", 40.9)]
        }, match: { query, candidates in
            asked.append((query, candidates))
            // Nearest first: diner, 40.81, 40.9, 41.0. Every Kessler rehab site matches; the diner does not.
            return .matches([1, 2, 3])
        }, open: { directions in
            await NavigationMaps.open(directions, carPlayScene: nil, nativeOpen: { item, options, scene in
                XCTAssertNil(scene)
                XCTAssertEqual(options[MKLaunchOptionsDirectionsModeKey] as? String, MKLaunchOptionsDirectionsModeDriving)
                opened.append(item)
                dispatched.fulfill()
                return true
            }, openURL: { _, _ in
                XCTFail("A map item without a place ID should use the native iPhone handoff")
                return false
            })
        }, say: { _ in })
        session.receiveNavigationIntent(id: "nav-1", intent: .directions("Kessler Rehab Center"))
        session.receiveNavigationIntent(id: "nav-1", intent: .directions("Kessler Rehab Center"))
        await fulfillment(of: [dispatched], timeout: 2)
        XCTAssertEqual(opened.count, 1)
        XCTAssertEqual(asked.count, 1)
        XCTAssertEqual(asked.first?.0, "Kessler Rehab Center")
        XCTAssertEqual(asked.first?.1.map(\.name), ["Kessler Diner", "Kessler Institute for Rehabilitation",
                                                    "Kessler Rehabilitation Center", "Kessler Institute for Rehabilitation"])
        XCTAssertEqual(asked.first?.1.map(\.miles), asked.first?.1.map(\.miles).sorted())
        let item = try XCTUnwrap(opened.first)
        XCTAssertEqual(item.name, "Kessler Institute for Rehabilitation")
        XCTAssertEqual(item.location.coordinate.latitude, 40.81)
        XCTAssertEqual(item.location.coordinate.longitude, -74.2)
    }
    /// Apple's search returns a sample, not every branch: a wide search can omit the
    /// branch next door. Every distance is searched and the results are merged.
    @MainActor func testNearestBranchMissingFromTheWideSearchIsStillFound() async throws {
        let origin = CLLocation(latitude: 40.8, longitude: -74.2)
        let near = Self.place("Kessler Rehabilitation Center", 40.805), mid = Self.place("Kessler Rehabilitation Center", 40.85)
        let far = Self.place("Kessler Institute for Rehabilitation", 40.95)
        var widths: [Double] = []
        let found = try await VoiceNavigation.searchPlaces("Kessler", origin) { _, _, width in
            widths.append(width)
            if width < 6000 { throw NavigationFailure.location }
            return width > 20000 ? [far, mid] : [mid, near, mid]
        }
        XCTAssertGreaterThan(Set(widths).count, 2)
        XCTAssertEqual(found.map { $0.location.coordinate.latitude }.sorted(), [40.805, 40.85, 40.95])
        do {
            _ = try await VoiceNavigation.searchPlaces("Kessler", origin) { _, _, _ in throw NavigationFailure.location }
            XCTFail("A search that failed everywhere is a failure, not an empty result")
        } catch {}
    }
    @MainActor func testSupersededRequestStopsEverySearchItStarted() async {
        let origin = CLLocation(latitude: 40.8, longitude: -74.2)
        var started = 0, stopped = 0
        let allStarted = expectation(description: "every distance is being searched")
        allStarted.expectedFulfillmentCount = VoiceNavigation.searchWidths.count
        let request = Task { @MainActor in
            try await VoiceNavigation.searchPlaces("Kessler", origin) { _, _, _ in
                started += 1; allStarted.fulfill()
                do { try await Task.sleep(for: .seconds(30)) } catch { stopped += 1; throw error }
                return []
            }
        }
        await fulfillment(of: [allStarted], timeout: 2)
        request.cancel()
        do { _ = try await request.value; XCTFail("A cancelled search has no result") } catch { XCTAssertTrue(error is CancellationError) }
        XCTAssertEqual(stopped, started)
    }
    @MainActor func testRequestSupersededBeforeSearchingStartsNoSearch() async {
        let origin = CLLocation(latitude: 40.8, longitude: -74.2)
        var started = 0
        let request = Task { @MainActor in
            withUnsafeCurrentTask { $0?.cancel() }
            return try await VoiceNavigation.searchPlaces("Kessler", origin) { _, _, _ in started += 1; return [] }
        }
        do { _ = try await request.value; XCTFail("A cancelled search has no result") } catch { XCTAssertTrue(error is CancellationError) }
        XCTAssertEqual(started, 0)
        // The real Apple search is not started either: this returns at once, without the network.
        let real = Task { @MainActor in
            withUnsafeCurrentTask { $0?.cancel() }
            return try await VoiceNavigation.searchRegion("Kessler", origin, 5000)
        }
        do { _ = try await real.value; XCTFail("A cancelled search has no result") } catch { XCTAssertTrue(error is CancellationError) }
    }
    @MainActor func testOlderHostsAreSentNoMorePlacesThanTheyAccept() throws {
        XCTAssertEqual(FishVoiceTransport.candidateLimit(nil), 12)
        XCTAssertEqual(FishVoiceTransport.candidateLimit(50), 50)
        XCTAssertEqual(FishVoiceTransport.candidateLimit(500), 50)
        XCTAssertEqual(FishVoiceTransport.candidateLimit(0), 1)
        let old = Data(#"{"session_id":"s","transport":"livekit","livekit_url":"wss://x","token":"t","navigation_version":1}"#.utf8)
        XCTAssertNil(try JSONDecoder().decode(FishSessionToken.self, from: old).navigation_candidates)
    }
    @MainActor func testIPhoneLinkCarriesTheSelectedPlacesIDAndExactCoordinate() async throws {
        let origin = CLLocationCoordinate2D(latitude: 40.8, longitude: -74.2)
        let place = IdentifiedNavigationPlace(location: CLLocation(latitude: 40.81, longitude: -74.2), address: nil)
        place.name = "Named branch"
        let route = NavigationDirections(origin: origin, destination: place)
        let placeID = try XCTUnwrap(place.identifier)
        var attempts: [String] = []

        for linkOpened in [true, false] {
            attempts.removeAll()
            let opened = await NavigationMaps.open(route, carPlayScene: nil, nativeOpen: { item, _, scene in
                XCTAssertNil(scene)
                XCTAssertTrue(item === place)
                XCTAssertEqual(item.name, "Named branch")
                attempts.append("iPhone map item")
                return true
            }, openURL: { url, scene in
                XCTAssertNil(scene)
                XCTAssertEqual(url.host, "maps.apple.com")
                XCTAssertEqual(url.path, "/directions")
                let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems
                XCTAssertEqual(items?.first { $0.name == "destination-place-id" }?.value, placeID.rawValue)
                XCTAssertEqual(items?.first { $0.name == "destination" }?.value, "40.81,-74.2")
                XCTAssertEqual(items?.first { $0.name == "start" }?.value, "3")
                XCTAssertEqual(items?.first { $0.name == "source" }?.value, "40.8,-74.2")
                XCTAssertEqual(items?.first { $0.name == "mode" }?.value, "driving")
                attempts.append("iPhone link")
                return linkOpened
            })
            XCTAssertTrue(opened)
            XCTAssertEqual(attempts, linkOpened ? ["iPhone link"] : ["iPhone link", "iPhone map item"])
        }
    }

    @MainActor func testHostVerdictsDecodeWithoutAnyPhraseMatching() throws {
        let data = Data(#"{"pending":false,"ready":[],"navigation":[{"id":"a","intent":"directions","destination":" Kessler Rehab "},{"id":"b","intent":"choice","option":2},{"id":"c","intent":"cancel"},{"id":"d","intent":"choice","option":0},{"id":"e","intent":"directions","destination":" "},{"id":"f","intent":"other"}]}"#.utf8)
        let verdicts = try XCTUnwrap(JSONDecoder().decode(FishVoiceTransport.DeferredResults.self, from: data).navigation)
        XCTAssertEqual(verdicts.map { NavigationIntent(kind: $0.intent, destination: $0.destination, option: $0.option) },
                       [.directions("Kessler Rehab"), .choice(1), .cancel, nil, nil, nil])
        // Hosts that predate navigation verdicts still decode.
        XCTAssertNil(try JSONDecoder().decode(FishVoiceTransport.DeferredResults.self, from: Data(#"{"pending":false,"ready":[]}"#.utf8)).navigation)
        XCTAssertEqual(try FishVoiceTransport.placeMatch(Data(#"{"matches":[1,3]}"#.utf8), count: 3), .matches([0, 2]))
        XCTAssertEqual(try FishVoiceTransport.placeMatch(Data(#"{"ask":[2,9]}"#.utf8), count: 3), .ask([1]))
        XCTAssertEqual(try FishVoiceTransport.placeMatch(Data(#"{"matches":[]}"#.utf8), count: 3), .matches([]))
        XCTAssertThrowsError(try FishVoiceTransport.placeMatch(Data(#"{"other":1}"#.utf8), count: 3))
    }
    @MainActor func testOfferedVerdictIsLeftUnacknowledgedWhenItCannotBeActedOn() {
        func takes(closed: Bool = false, silenced: Bool = false, prompting: Bool = false, version: Int? = 1, handled: Bool = false) -> Bool {
            FishVoiceTransport.takesNavigation(closed: closed, silenced: silenced, prompting: prompting, version: version, handled: handled)
        }
        XCTAssertTrue(takes())
        XCTAssertFalse(takes(closed: true))
        XCTAssertFalse(takes(silenced: true))
        XCTAssertFalse(takes(prompting: true))
        XCTAssertFalse(takes(version: nil))
        XCTAssertFalse(takes(handled: true))
    }
    @MainActor func testWithoutHostJudgementOnlyAnIdenticalNameStarts() async {
        struct Offline: Error {}
        let opened = expectation(description: "identical name opened")
        let exact = VoiceNavigation(location: { CLLocation(latitude: 40.8, longitude: -74.2) }, search: { _, _ in
            [Self.place("Other Place", 40.805), Self.place("The Library", 40.9), Self.place("Library", 40.81)]
        }, match: { _, _ in throw Offline() }, open: { directions in
            XCTAssertEqual(directions.destination.location.coordinate.latitude, 40.81); opened.fulfill(); return true
        }, say: { _ in XCTFail("An identical name needs no prompt") })
        exact.receive(.directions("library"), id: "a")
        await fulfillment(of: [opened], timeout: 2)
        let refused = expectation(description: "a different name was not started")
        let loose = VoiceNavigation(location: { CLLocation(latitude: 40.8, longitude: -74.2) }, search: { _, _ in
            [Self.place("Unrelated Hospital", 40.81)]
        }, match: { _, _ in throw Offline() }, open: { _ in XCTFail("Unconfirmed place opened"); return true },
        say: { _ in refused.fulfill() })
        loose.receive(.directions("Kessler Rehab Center"), id: "a")
        await fulfillment(of: [refused], timeout: 2)
    }
    @MainActor func testProductionRouterWaitsForAudioBarriersBeforeMaps() async {
        var events: [String] = []
        var release: CheckedContinuation<Void, Never>?
        let barrier = expectation(description: "Provider close is awaited")
        let opened = expectation(description: "Maps opened after provider closed")
        let nav = VoiceNavigation(location: {
            events.append("location"); return CLLocation(latitude:40.8, longitude:-74.2)
        }, search: { _,_ in [Self.place("Library",40.81)] }, match: { _,_ in .matches([0]) }, open: { _ in
            events.append("maps"); opened.fulfill(); return true
        }, say: { _ in XCTFail("Success must not enqueue speech") })
        nav.prepare = { events.append("silence"); return true }
        nav.finish = {
            events.append("closing")
            await withCheckedContinuation { release=$0; barrier.fulfill() }
            events.append("closed")
        }
        nav.receive(.directions("Library"),id:"final")
        await fulfillment(of:[barrier],timeout:2)
        XCTAssertEqual(events,["silence","location","closing"])
        release?.resume()
        await fulfillment(of:[opened],timeout:2)
        XCTAssertEqual(events,["silence","location","closing","closed","maps"])
    }
    @MainActor func testResetWhileClosingPreventsMaps() async {
        var release: CheckedContinuation<Void,Never>?
        let closing=expectation(description:"closing")
        let finished=expectation(description:"finished")
        let nav=VoiceNavigation(location:{ CLLocation(latitude:40.8,longitude:-74.2) },search:{ _,_ in [Self.place("Library",40.81)] },match:{ _,_ in .matches([0]) },open:{ _ in XCTFail("Cancelled route opened"); return true },say:{ _ in })
        nav.finish = { await withCheckedContinuation { release=$0; closing.fulfill() }; finished.fulfill() }
        nav.receive(.directions("Library"),id:"a")
        await fulfillment(of:[closing],timeout:2)
        nav.reset(); release?.resume()
        await fulfillment(of:[finished],timeout:2)
        await Task.yield()
    }
    @MainActor func testFishFinalGateRejectsAssistantPartialAndUnacknowledgedHosts() {
        XCTAssertTrue(FishVoiceTransport.acceptsNavigationFinal(isFinal:true,isOwner:true,version:1))
        XCTAssertFalse(FishVoiceTransport.acceptsNavigationFinal(isFinal:false,isOwner:true,version:1))
        XCTAssertFalse(FishVoiceTransport.acceptsNavigationFinal(isFinal:true,isOwner:false,version:1))
        XCTAssertFalse(FishVoiceTransport.acceptsNavigationFinal(isFinal:true,isOwner:true,version:nil))
    }
    func testOnlyFishSupportsNavigation() {
        XCTAssertTrue(VoiceProvider.fish.supportsSpokenNavigation)
        XCTAssertFalse(VoiceProvider.gptLive.supportsSpokenNavigation)
        XCTAssertFalse(VoiceProvider.elevenLabs.supportsSpokenNavigation)
    }
    @MainActor func testCoordinatorPromptHoldsResultsAndResumesOnlyAfterCompletion() async {
        let audio = NavigationAudioCoordinator()
        let delivery = NavigationResultDelivery()
        var events: [String] = []
        var completion: CheckedContinuation<Void, Never>?
        let speaking = expectation(description: "speech started")
        audio.silence = { events.append("input/output off"); return true }
        audio.resume = { events.append("resume") }
        audio.speak = { _, standalone in
            XCTAssertFalse(standalone)
            events.append("speech")
            await withCheckedContinuation { completion = $0; speaking.fulfill() }
        }
        XCTAssertTrue(audio.prepare())
        let task = Task { await audio.prompt("Which place?") }
        await fulfillment(of: [speaking], timeout: 2)
        XCTAssertEqual(events, ["input/output off", "speech"])
        XCTAssertNil(delivery.take(["result"], suspended: audio.suspended, listening: true, quiet: true))
        completion?.resume(); await task.value
        XCTAssertEqual(events, ["input/output off", "speech", "resume"])
        XCTAssertEqual(delivery.take(["result"], suspended: audio.suspended, listening: true, quiet: true), "result")
        XCTAssertNil(delivery.take(["result"], suspended: false, listening: true, quiet: true))
    }
    @MainActor func testCoordinatorResetDoesNotResumeNewSession() async {
        let audio = NavigationAudioCoordinator()
        var completion: CheckedContinuation<Void, Never>?
        let speaking = expectation(description: "speech")
        audio.silence = { true }
        audio.resume = { XCTFail("Old completion resumed a new session") }
        audio.speak = { _, _ in await withCheckedContinuation { completion = $0; speaking.fulfill() } }
        XCTAssertTrue(audio.prepare())
        let task = Task { await audio.prompt("Cancelled") }
        await fulfillment(of: [speaking], timeout: 2)
        audio.cancel()
        XCTAssertTrue(audio.prepare())
        completion?.resume(); await task.value
        XCTAssertTrue(audio.suspended)
    }
    @MainActor func testRouterCoordinatorTeardownThenMapsFailureSpeaksWithoutSession() async {
        let audio = NavigationAudioCoordinator()
        var events: [String] = []
        var disconnect: CheckedContinuation<Void, Never>?
        let closing = expectation(description: "local disconnect")
        let spoken = expectation(description: "failure speech")
        audio.silence = { events.append("silence"); return true }
        audio.disconnect = {
            events.append("disconnect")
            await withCheckedContinuation { disconnect = $0; closing.fulfill() }
            events.append("disconnected")
        }
        audio.resume = { XCTFail("Ended session resumed") }
        audio.speak = { text, standalone in
            XCTAssertTrue(standalone); XCTAssertTrue(text.contains("couldn't open"))
            events.append("failure speech"); spoken.fulfill()
        }
        let nav = VoiceNavigation(location: { CLLocation(latitude:40.8,longitude:-74.2) },
            search: { _, _ in [Self.place("Library",40.81)] }, match: { _, _ in .matches([0]) },
            open: { _ in events.append("maps"); return false }, say: { await audio.prompt($0) })
        nav.prepare = { audio.prepare() }; nav.finish = { await audio.finish() }
        nav.receive(.directions("Library"), id: "a")
        await fulfillment(of: [closing], timeout: 2)
        XCTAssertEqual(events, ["silence", "disconnect"])
        disconnect?.resume()
        await fulfillment(of: [spoken], timeout: 2)
        XCTAssertEqual(events, ["silence", "disconnect", "disconnected", "maps", "failure speech"])
    }
    @MainActor func testVerdictsDuringAPromptAreIgnoredAndChoicesSurviveIt() async {
        var completion: CheckedContinuation<Void, Never>?
        var opens = 0
        let speaking = expectation(description: "choice prompt")
        let opened = expectation(description: "choice retained")
        let nav = VoiceNavigation(location: { CLLocation(latitude:40.8,longitude:-74.2) },
            search: { _, _ in [Self.place("First Library",40.81), Self.place("Second Library",40.82)] },
            match: { _, _ in .ask([0, 1]) },
            open: { directions in
                XCTAssertEqual(directions.destination.location.coordinate.latitude, 40.82)
                opens += 1; opened.fulfill(); return true
            }, say: { _ in
                await withCheckedContinuation { completion = $0; speaking.fulfill() }
            })
        nav.receive(.directions("Library"), id: "a")
        await fulfillment(of: [speaking], timeout: 2)
        XCTAssertFalse(nav.receive(.choice(0), id: "during-prompt"))
        completion?.resume()
        for _ in 0..<10 { await Task.yield() }
        XCTAssertTrue(nav.receive(.choice(1), id: "b"))
        await fulfillment(of: [opened], timeout: 2)
        XCTAssertFalse(nav.receive(.choice(1), id: "b"))
        XCTAssertEqual(opens, 1)
    }
    @MainActor func testProductionTeardownDoesNotWaitForRemoteNetwork() async {
        var remote: CheckedContinuation<Void, Never>?
        var localFinished = false
        var quiesced = false
        let started = expectation(description: "remote started")
        await NavigationAudioCoordinator.teardown(disconnect: { localFinished = true }, quiesce: {
            XCTAssertTrue(localFinished); quiesced = true
        }, closeRemote: {
            XCTAssertTrue(quiesced)
            await withCheckedContinuation { remote = $0; started.fulfill() }
        })
        XCTAssertTrue(quiesced) // Maps can open even with remote cleanup blocked.
        await fulfillment(of: [started], timeout: 2)
        remote?.resume()
    }
    @MainActor func testCancelAndLookupErrorsResumeAtSpeechCompletion() async {
        for (name, command) in [("cancel", NavigationIntent.cancel), ("choice", .choice(1)), ("directions", .directions("Library"))] {
            let audio = NavigationAudioCoordinator()
            let resumed = expectation(description: name)
            audio.silence = { true }
            audio.speak = { _, standalone in XCTAssertFalse(standalone); XCTAssertTrue(audio.suspended) }
            audio.resume = { resumed.fulfill() }
            let nav = VoiceNavigation(location: { throw NavigationFailure.permission }, search: { _, _ in [] },
                match: { _, _ in .matches([]) }, open: { _ in XCTFail(); return false }, say: { await audio.prompt($0) })
            nav.prepare = { audio.prepare() }
            nav.receive(command, id: name)
            await fulfillment(of: [resumed], timeout: 2)
            XCTAssertFalse(audio.suspended)
        }
    }
    static func place(_ name: String, _ latitude: Double) -> MKMapItem {
        let item = MKMapItem(placemark: MKPlacemark(coordinate: .init(latitude: latitude, longitude: -74.2)))
        item.name = name
        return item
    }
    @MainActor func testDifferentPlacesRequireSpokenChoice() async {
        var opened = 0
        var prompts: [String] = []
        let choice = expectation(description: "Two different places requested a choice")
        let dispatched = expectation(description: "Maps received the selected place")
        let nav = VoiceNavigation(location: { CLLocation(latitude: 40.8, longitude: -74.2) }, search: { _, _ in
            [Self.place("Kessler Rehabilitation Center", 40.81), Self.place("Kessler Institute", 40.82)]
        }, match: { _, _ in .ask([0, 1]) }, open: { directions in
            XCTAssertEqual(directions.destination.location.coordinate.latitude, 40.82)
            opened += 1; dispatched.fulfill(); return true
        }, say: { prompts.append($0); choice.fulfill() })
        XCTAssertTrue(nav.receive(.directions("Kessler"), id: "a"))
        await fulfillment(of: [choice], timeout: 2)
        XCTAssertEqual(opened, 0)
        XCTAssertEqual(prompts.last, "Which place did you mean? 1, Kessler Rehabilitation Center; 2, Kessler Institute.")
        XCTAssertTrue(nav.receive(.choice(1), id: "b"))
        await fulfillment(of: [dispatched], timeout: 2)
        XCTAssertEqual(opened, 1)
    }
    @MainActor func testNoMatchingResultNeverOpensMaps() async {
        var opened = false
        let told = expectation(description: "The owner was told nothing matched")
        let again = expectation(description: "A stale choice was refused")
        var prompts = 0
        let nav = VoiceNavigation(location: { CLLocation(latitude: 40.8, longitude: -74.2) }, search: { _, _ in
            [Self.place("Unrelated Hospital", 40.81)]
        }, match: { _, _ in .matches([]) }, open: { _ in opened = true; return true }, say: { _ in
            prompts += 1; (prompts == 1 ? told : again).fulfill()
        })
        nav.receive(.directions("Kessler Rehab Center"), id: "a")
        await fulfillment(of: [told], timeout: 2)
        XCTAssertFalse(opened)
        nav.receive(.choice(0), id: "b")
        await fulfillment(of: [again], timeout: 2)
        XCTAssertFalse(opened)
    }
    @MainActor func testPartialsNeverNavigate() throws {
        let session = VoiceSession(); session.showConversationFixture()
        defer { session.end() }
        session.navigation = VoiceNavigation(location: { XCTFail("partial requested location"); throw NavigationFailure.location }, search: { _, _ in [] }, match: { _, _ in .matches([]) }, open: { _ in XCTFail(); return true }, say: { _ in })
        try session.handle(WireEvent(type: "partial", text: "take me to Kessler", audio: nil, turn: "partial"))
    }
    @MainActor func testPermissionFailureNeverOpensMaps() async {
        var opened = false
        var prompt = ""
        let refusal = expectation(description: "Missing permission was explained")
        let nav = VoiceNavigation(location: { throw NavigationFailure.permission }, search: { _, _ in XCTFail(); return [] }, match: { _, _ in .matches([]) }, open: { _ in opened = true; return true }, say: { prompt = $0; refusal.fulfill() })
        XCTAssertTrue(nav.receive(.directions("Kessler"), id: "a"))
        await fulfillment(of: [refusal], timeout: 2)
        XCTAssertFalse(opened)
        XCTAssertTrue(prompt.contains("location"))
    }
}

private final class IdentifiedNavigationPlace: MKMapItem {
    override var identifier: MKMapItem.Identifier? { MKMapItem.Identifier(rawValue: "I521E602783BA9605") }
}
