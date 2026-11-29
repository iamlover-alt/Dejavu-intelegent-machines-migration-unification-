import SwiftUI

@main
struct DejavuApp: App {
    @StateObject private var model = AppModel()
    @StateObject private var rail = RailModel()

    var body: some Scene {
        WindowGroup {
            TabView {
                RootView()
                    .tabItem {
                        Label("Mid-plane", systemImage: "point.3.connected.trianglepath.dotted")
                    }
                RailRootView()
                    .tabItem {
                        Label("Rail", systemImage: "tray.full")
                    }
            }
            .tint(Theme.copper)
            .environmentObject(model)
            .environmentObject(rail)
        }
    }
}

enum AppRoute: Hashable {
    case create
    case run(String)
    case episode(String)
    case agents
}
