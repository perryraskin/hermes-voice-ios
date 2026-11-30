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

private struct TalkIcon: View {
    @Environment(\.widgetFamily) private var family

    var body: some View {
        if family == .accessoryCircular {
            Image(systemName: "waveform")
                .resizable()
                .scaledToFit()
                .padding(5)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .accessibilityLabel("Talk to Hermes")
        } else {
            Label("Hermes", systemImage: "waveform")
        }
    }
}

@main struct TalkComplication: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "HermesTalk", provider: Provider()) { _ in
            TalkIcon()
                .containerBackground(.clear, for: .widget)
                .widgetURL(URL(string: "hermeswatch://talk"))
        }
        .configurationDisplayName("Talk to Hermes")
        .description("Speak to your agent from your wrist.")
        .supportedFamilies([.accessoryCircular, .accessoryInline, .accessoryRectangular])
    }
}
