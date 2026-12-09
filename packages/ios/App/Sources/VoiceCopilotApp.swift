import SwiftUI
import VoiceUI

@main
struct VoiceCopilotApp: App {
    @State private var coordinator = VoiceCopilotCoordinator.makeDefault()

    var body: some Scene {
        WindowGroup {
            ContentView(coordinator: coordinator)
        }
    }
}
