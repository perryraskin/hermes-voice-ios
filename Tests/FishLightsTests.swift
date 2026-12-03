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

    func testQuotesAndQuestionsCannotMatchAnUnquotedCommand() {
        var final = WeatherFinalTurn()
        var delivery = FishLightDelivery()
        let command = FishLightVerdict(id: "same-words", ownerTurn: "Turn on the bedroom lamp")
        final.receive(id: "quoted", text: "“Turn on the bedroom lamp”", isFinal: true, isOwner: true)
        XCTAssertFalse(delivery.claim(command, transcripts: final))
        final.receive(id: "question", text: "Turn on the bedroom lamp?", isFinal: true, isOwner: true)
        XCTAssertFalse(delivery.claim(command, transcripts: final))
        final.receive(id: "command", text: command.ownerTurn, isFinal: true, isOwner: true)
        XCTAssertTrue(delivery.claim(command, transcripts: final))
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
