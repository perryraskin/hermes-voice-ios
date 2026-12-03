import XCTest
@testable import HermesVoice

final class FishLightsTests: XCTestCase {
    func testOnlyTheCurrentFinalOwnerTurnCanBeAcknowledged() {
        var transcripts = WeatherFinalTurn()
        var delivery = FishLightDelivery()
        let draft = FishLightVerdict(id: "draft", ownerTurn: "Turn on the bedroom lamp")
        let final = FishLightVerdict(id: "corrected", ownerTurn: "Turn on the bedroom lamp, no, the living room")
        transcripts.started(id: "owner")
        transcripts.receive(id: "agent", text: draft.ownerTurn, isFinal: true, isOwner: false)
        transcripts.receive(id: "owner", text: draft.ownerTurn, isFinal: false, isOwner: true)
        XCTAssertFalse(delivery.claim(draft, transcripts: transcripts))

        transcripts.receive(id: "owner", text: final.ownerTurn, isFinal: true, isOwner: true)
        XCTAssertFalse(delivery.claim(draft, transcripts: transcripts))
        XCTAssertTrue(delivery.claim(final, transcripts: transcripts))
        XCTAssertFalse(delivery.claim(final, transcripts: transcripts))
        XCTAssertFalse(delivery.claim(FishLightVerdict(id: "provider-retry", ownerTurn: final.ownerTurn),
                                      transcripts: transcripts))
    }

    func testNewPartialInvalidatesAnOlderFinal() {
        var transcripts = WeatherFinalTurn()
        var delivery = FishLightDelivery()
        let verdict = FishLightVerdict(id: "stale", ownerTurn: "Dim the TV light bars to 30 percent")
        transcripts.receive(id: "old", text: verdict.ownerTurn, isFinal: true, isOwner: true)
        transcripts.started(id: "new")
        XCTAssertFalse(delivery.claim(verdict, transcripts: transcripts))
    }
}
