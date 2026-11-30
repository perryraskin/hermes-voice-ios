import SwiftUI
import WidgetKit

struct Entry: TimelineEntry { let date = Date() }

struct Provider: TimelineProvider {
    func placeholder(in context: Context) -> Entry { Entry() }
    func getSnapshot(in context: Context, completion: @escaping (Entry) -> Void) { completion(Entry()) }
    func getTimeline(in context: Context, completion: @escaping (Timeline<Entry>) -> Void) {
        completion(Timeline(entries: [Entry()], policy: .never))
    }
}

@main struct TalkComplication: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "HermesTalk", provider: Provider()) { _ in
            Label("Hermes", systemImage: "waveform")
                .containerBackground(.clear, for: .widget)
                .widgetURL(URL(string: "hermeswatch://talk"))
        }
        .configurationDisplayName("Talk to Hermes")
        .description("Speak to your agent from your wrist.")
        .supportedFamilies([.accessoryCircular, .accessoryInline, .accessoryRectangular])
    }
}
