import SwiftUI

#if DEBUG && targetEnvironment(simulator)
@MainActor
struct AppWindow<Content: View>: Scene {
    @ViewBuilder let content: () -> Content

    var body: some Scene {
        WindowGroup { ReloadingContent(content: content) }
    }
}

@MainActor
private struct ReloadingContent<Content: View>: View {
    let content: () -> Content
    @State private var revision = 0

    var body: some View {
        content()
            .id(revision)
            .onAppear { _ = runtime }
            .onReceive(NotificationCenter.default.publisher(for: .init("INJECTION_BUNDLE_NOTIFICATION"))) { _ in
                revision += 1
            }
    }
}

@MainActor
private let runtime: Void = {
    guard let home = ProcessInfo.processInfo.environment["SIMULATOR_HOST_HOME"],
          let url = Bundle.main.url(forResource: "SimulatorHotReload", withExtension: "paths"),
          let text = try? String(contentsOf: url, encoding: .utf8) else { return }
    let paths = text.split(separator: "\n").map(String.init)
    guard paths.count == 2 else { return }

    // Host compiler subprocesses cannot load the Simulator's inserted libraries.
    unsetenv("DYLD_INSERT_LIBRARIES")
    setenv("INJECTION_DIRECTORIES", paths[0], 1)
    UserDefaults.standard.set(paths[1] + "/current.xcactivitylog", forKey: "HotReloadingBuildLogsDir")
    let products = "Library/Developer/SimulatorHotReload/DerivedData/Build/Products/Debug-iphonesimulator"
    if dlopen("\(home)/\(products)/SimulatorHotReload.framework/SimulatorHotReload", RTLD_NOW | RTLD_GLOBAL) == nil {
        NSLog("Simulator hot reload unavailable. Install the shared runtime on this Mac.")
    }
}()
#else
typealias AppWindow = WindowGroup
#endif
