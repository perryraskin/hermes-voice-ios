import XCTest
import CoreLocation
import MapKit
@testable import HermesVoice

final class NavigationTests: XCTestCase {
    @MainActor func testFinalVoiceDispatchOpensNearestBranchOnce() async throws {
        let session = VoiceSession()
        session.showConversationFixture()
        defer { session.end() }
        var opened: [URL] = []
        let dispatched = expectation(description: "Maps received the navigation URL")
        let origin = CLLocation(latitude: 40.8, longitude: -74.2)
        session.navigation = VoiceNavigation(location: { origin }, search: { _, _ in
            [Self.place("Kessler Rehabilitation Center", 41.0), Self.place("Kessler Rehabilitation Center", 40.81)]
        }, open: { opened.append($0); dispatched.fulfill(); return true }, say: { _ in })
        session.receiveNavigationTranscript(id: "nav-1", text: "Take me to the Kessler Rehab Center")
        session.receiveNavigationTranscript(id: "nav-1", text: "Take me to the Kessler Rehab Center")
        await fulfillment(of: [dispatched], timeout: 2)
        XCTAssertEqual(opened.count, 1)
        let url = try XCTUnwrap(opened.first)
        let parameters = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems
        XCTAssertEqual(url.host, "maps.apple.com")
        XCTAssertEqual(url.path, "/directions")
        XCTAssertEqual(parameters?.first { $0.name == "source" }?.value, "40.8,-74.2")
        XCTAssertEqual(parameters?.first { $0.name == "destination" }?.value, "40.81,-74.2")
        XCTAssertEqual(parameters?.first { $0.name == "mode" }?.value, "driving")
        XCTAssertEqual(parameters?.first { $0.name == "start" }?.value, "3")
    }
    @MainActor func testProductionRouterWaitsForAudioBarriersBeforeMaps() async {
        var events: [String] = []
        var release: CheckedContinuation<Void, Never>?
        let barrier = expectation(description: "Provider close is awaited")
        let opened = expectation(description: "Maps opened after provider closed")
        let nav = VoiceNavigation(location: {
            events.append("location"); return CLLocation(latitude:40.8, longitude:-74.2)
        }, search: { _,_ in [Self.place("Library",40.81)] }, open: { _ in
            events.append("maps"); opened.fulfill(); return true
        }, say: { _ in XCTFail("Success must not enqueue speech") })
        nav.prepare = { events.append("silence"); return true }
        nav.finish = {
            events.append("closing")
            await withCheckedContinuation { release=$0; barrier.fulfill() }
            events.append("closed")
        }
        nav.receive("Take me to the Library",id:"final")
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
        let nav=VoiceNavigation(location:{ CLLocation(latitude:40.8,longitude:-74.2) },search:{ _,_ in [Self.place("Library",40.81)] },open:{ _ in XCTFail("Cancelled route opened"); return true },say:{ _ in })
        nav.finish = { await withCheckedContinuation { release=$0; closing.fulfill() }; finished.fulfill() }
        nav.receive("take me to Library",id:"a")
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
            search: { _, _ in [Self.place("Library",40.81)] },
            open: { _ in events.append("maps"); return false }, say: { await audio.prompt($0) })
        nav.prepare = { audio.prepare() }; nav.finish = { await audio.finish() }
        nav.receive("Take me to Library", id: "a")
        await fulfillment(of: [closing], timeout: 2)
        XCTAssertEqual(events, ["silence", "disconnect"])
        disconnect?.resume()
        await fulfillment(of: [spoken], timeout: 2)
        XCTAssertEqual(events, ["silence", "disconnect", "disconnected", "maps", "failure speech"])
    }
    @MainActor func testPromptEchoCannotClearChoicesAndOrdinaryTokensStayOrdinary() async {
        var completion: CheckedContinuation<Void, Never>?
        let speaking = expectation(description: "choice prompt")
        let opened = expectation(description: "choice retained")
        let nav = VoiceNavigation(location: { CLLocation(latitude:40.8,longitude:-74.2) },
            search: { _, _ in [Self.place("First Library",40.81), Self.place("Second Library",40.82)] },
            open: { _ in opened.fulfill(); return true }, say: { _ in
                await withCheckedContinuation { completion = $0; speaking.fulfill() }
            })
        nav.receive("Take me to Library", id: "a")
        await fulfillment(of: [speaking], timeout: 2)
        XCTAssertTrue(nav.receive("Which place did you mean?", id: "echo"))
        completion?.resume()
        for _ in 0..<10 { await Task.yield() }
        nav.receive("directions option two", id: "b")
        await fulfillment(of: [opened], timeout: 2)
        XCTAssertFalse(nav.receive("number two", id: "c"))
        XCTAssertFalse(nav.receive("stop", id: "d"))
        XCTAssertFalse(nav.receive("the directions option two", id: "e"))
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
        for command in ["cancel directions", "directions option two", "take me to Library"] {
            let audio = NavigationAudioCoordinator()
            let resumed = expectation(description: command)
            audio.silence = { true }
            audio.speak = { _, standalone in XCTAssertFalse(standalone); XCTAssertTrue(audio.suspended) }
            audio.resume = { resumed.fulfill() }
            let nav = VoiceNavigation(location: { throw NavigationFailure.permission }, search: { _, _ in [] },
                open: { _ in XCTFail(); return false }, say: { await audio.prompt($0) })
            nav.prepare = { audio.prepare() }
            nav.receive(command, id: command)
            await fulfillment(of: [resumed], timeout: 2)
            XCTAssertFalse(audio.suspended)
        }
    }
    static func place(_ name: String, _ latitude: Double) -> MKMapItem {
        let item = MKMapItem(placemark: MKPlacemark(coordinate: .init(latitude: latitude, longitude: -74.2)))
        item.name = name
        return item
    }
    @MainActor func testDifferentNamesRequireSpokenChoice() async {
        var opened = 0
        var prompts: [String] = []
        let choice = expectation(description: "Two different places requested a choice")
        let dispatched = expectation(description: "Maps received the selected place")
        let nav = VoiceNavigation(location: { CLLocation(latitude: 40.8, longitude: -74.2) }, search: { _, _ in
            [Self.place("Kessler Rehabilitation Center", 40.81), Self.place("Kessler Institute", 40.82)]
        }, open: { _ in opened += 1; dispatched.fulfill(); return true }, say: { prompts.append($0); choice.fulfill() })
        XCTAssertTrue(nav.receive("Get me directions for Kessler", id: "a"))
        await fulfillment(of: [choice], timeout: 2)
        XCTAssertEqual(opened, 0)
        XCTAssertTrue(prompts.last?.contains("Which") == true)
        XCTAssertTrue(nav.receive("directions option two", id: "b"))
        await fulfillment(of: [dispatched], timeout: 2)
        XCTAssertEqual(opened, 1)
    }
    @MainActor func testUnrelatedSoleResultCannotAutoLaunch() async {
        var opened = false
        let choice = expectation(description: "A sole nonmatching result required confirmation")
        let nav = VoiceNavigation(location: { CLLocation(latitude: 40.8, longitude: -74.2) }, search: { _, _ in
            [Self.place("Unrelated Hospital", 40.81)]
        }, open: { _ in opened = true; return true }, say: { _ in choice.fulfill() })
        nav.receive("Take me to Kessler Rehab Center", id: "a")
        await fulfillment(of: [choice], timeout: 2)
        XCTAssertFalse(opened)
        XCTAssertFalse(nav.receive("What's the weather?", id: "b"))
        XCTAssertFalse(nav.receive("one", id: "c"))
        XCTAssertFalse(opened)
    }
    @MainActor func testPartialsNeverNavigate() throws {
        let session = VoiceSession(); session.showConversationFixture()
        defer { session.end() }
        session.navigation = VoiceNavigation(location: { XCTFail("partial requested location"); throw NavigationFailure.location }, search: { _, _ in [] }, open: { _ in XCTFail(); return true }, say: { _ in })
        try session.handle(WireEvent(type: "partial", text: "take me to Kessler", audio: nil, turn: "partial"))
    }
    @MainActor func testPermissionFailureNeverOpensMaps() async {
        var opened = false
        var prompt = ""
        let refusal = expectation(description: "Missing permission was explained")
        let nav = VoiceNavigation(location: { throw NavigationFailure.permission }, search: { _, _ in XCTFail(); return [] }, open: { _ in opened = true; return true }, say: { prompt = $0; refusal.fulfill() })
        XCTAssertTrue(nav.receive("get me directions to Kessler", id: "a"))
        await fulfillment(of: [refusal], timeout: 2)
        XCTAssertFalse(opened)
        XCTAssertTrue(prompt.contains("location"))
    }
}
