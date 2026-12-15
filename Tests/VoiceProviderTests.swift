import XCTest
@testable import HermesVoice
final class VoiceProviderTests:XCTestCase {
    func testAlderUsesNativeLiveWithNavigation() {
        let providers = VoiceProvider.available(in: ["voice_providers": ["gpt_live", "gpt_alder"]])
        XCTAssertEqual(VoiceProvider.resolve(preference: "gpt_alder", available: providers), .alder)
        XCTAssertTrue(VoiceProvider.alder.nativeLive)
        XCTAssertTrue(VoiceProvider.alder.supportsSpokenNavigation)
    }

    func testJarvisSupportsPhoneActions() {
        let available = VoiceProvider.available(in: ["voice_providers": ["fish_live3", "gpt_live", "gpt_jarvis"]])
        XCTAssertEqual(VoiceProvider.resolve(preference: "gpt_jarvis", available: available), .jarvis)
        XCTAssertEqual(VoiceProvider.resolve(preference: nil, available: available), .jarvis)
        XCTAssertTrue(VoiceProvider.jarvis.supportsSpokenNavigation)
    }
    func testSelectionAndLegacyCompatibility() {
        XCTAssertEqual(VoiceProvider.resolve(preference:"fish_live3",available:[.fish,.elevenLabs]),.fish)
        XCTAssertEqual(VoiceProvider.resolve(preference:"elevenlabs",available:[.fish,.elevenLabs]),.elevenLabs)
        XCTAssertEqual(VoiceProvider.resolve(preference:"fish_live3",available:[.elevenLabs]),.elevenLabs)
        XCTAssertEqual(VoiceProvider.available(in:["fish_available":true]),[.fish,.elevenLabs])
        XCTAssertTrue(VoiceProvider.available(in:["voice_providers":["unknown"]]).isEmpty)
        XCTAssertTrue(VoiceProvider.available(in:["voice_providers":[String]()]).isEmpty)
        XCTAssertNil(VoiceProvider.resolve(preference:nil,available:[]))
    }
}
