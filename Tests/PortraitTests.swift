import AVFoundation
import WebKit
import XCTest
@testable import HermesVoice

final class PortraitTests: XCTestCase {
    func testOnlyLivePlaybackIsBufferedAndBacklogIsBounded() throws {
        let audio = PortraitAudio()
        let format = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 48000, channels: 2, interleaved: true))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 9600))
        buffer.frameLength = 9600
        let samples = try XCTUnwrap(buffer.int16ChannelData?[0])
        for i in 0..<9600 { samples[i*2] = 16384; samples[i*2+1] = -16384 }
        audio.render(pcmBuffer: buffer)
        XCTAssertTrue(audio.drain().1.isEmpty)
        audio.listen(true)
        audio.render(pcmBuffer: buffer)
        let (hz, bytes) = audio.drain()
        XCTAssertEqual(hz, 48000)
        XCTAssertEqual(bytes.count, 4800*4)
        XCTAssertEqual(bytes.withUnsafeBytes { $0.loadUnaligned(as: Float.self) }, 0.5)
        XCTAssertTrue(audio.drain().1.isEmpty)
        audio.render(pcmBuffer: buffer)
        audio.listen(false)
        XCTAssertTrue(audio.drain().1.isEmpty)
    }

    @MainActor func testBundledPortraitLoadsAndClosesOnInterruption() async throws {
        let url = try XCTUnwrap(Bundle.main.url(forResource: "Portrait", withExtension: "html"))
        let web = WKWebView(frame: CGRect(x: 0,y: 0,width: 204,height: 204))
        web.loadFileURL(url, allowingReadAccessTo: url)
        for _ in 0..<100 {
            if (try? await web.evaluateJavaScript("window.ready === true")) as? Bool == true { break }
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        let closed = try await web.evaluateJavaScript("""
          window.updateFace('speak', 1, 24000, btoa('\\0'.repeat(9600)));
          window.updateFace('listen', 0, 0, '');
          window.pose()[1]
        """)
        XCTAssertEqual(closed as? Double, 0.003)
    }
}
