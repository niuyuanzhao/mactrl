// swift-tools-version: 6.0
import Foundation
import PackageDescription

// Some Command Line Tools releases place TestingMacros in a nested plugin directory.
let testingSettings: [SwiftSetting] = {
    #if os(macOS)
    let locateCompiler = Process()
    let output = Pipe()
    locateCompiler.executableURL = URL(fileURLWithPath: "/usr/bin/xcrun")
    locateCompiler.arguments = ["--find", "swiftc"]
    locateCompiler.standardOutput = output
    do { try locateCompiler.run() } catch { return [] }
    let path = String(decoding: output.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        .trimmingCharacters(in: .newlines)
    locateCompiler.waitUntilExit()
    guard locateCompiler.terminationStatus == 0, !path.isEmpty else { return [] }
    let plugins = URL(fileURLWithPath: path).deletingLastPathComponent()
        .appendingPathComponent("../lib/swift/host/plugins/testing").standardizedFileURL
    if FileManager.default.fileExists(atPath: plugins.appendingPathComponent("libTestingMacros.dylib").path) {
        return [.unsafeFlags(["-plugin-path", plugins.path])]
    }
    #endif
    return []
}()

let package = Package(
    name: "Voice",
    defaultLocalization: "en",
    platforms: [.iOS(.v17), .macOS(.v14)],
    products: [
        .library(name: "VoiceCore", targets: ["VoiceCore"]),
        .library(name: "VoiceAudio", targets: ["VoiceAudio"]),
        .library(name: "VoiceDiagnostics", targets: ["VoiceDiagnostics"]),
        .library(name: "VoiceUI", targets: ["VoiceUI"]),
    ],
    targets: [
        .target(name: "VoiceCore", resources: [.process("Resources")]),
        .target(name: "VoiceAudio", dependencies: ["VoiceCore"]),
        .target(name: "VoiceDiagnostics", dependencies: ["VoiceCore", "VoiceAudio"]),
        .target(name: "VoiceUI", dependencies: ["VoiceCore", "VoiceAudio", "VoiceDiagnostics"]),
        .testTarget(
            name: "VoiceCoreTests", dependencies: ["VoiceCore", "VoiceAudio", "VoiceDiagnostics", "VoiceUI"],
            exclude: ["Fixtures"],
            swiftSettings: testingSettings
        ),
    ]
)
