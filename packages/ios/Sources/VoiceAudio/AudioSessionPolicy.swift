import Foundation
import VoiceCore

/// Audio session category selected by the policy.
public enum AudioCategoryKind: Equatable, Sendable {
    case playback
    case playAndRecord
}

/// Audio session mode selected by the policy.
public enum AudioSessionModeKind: Equatable, Sendable {
    case voiceChat
    case spokenAudio
}

/// Category options selected by the policy.
public struct AudioCategoryOptionSet: OptionSet, Sendable {
    public let rawValue: Int
    public init(rawValue: Int) { self.rawValue = rawValue }

    public static let allowBluetoothHFP = AudioCategoryOptionSet(rawValue: 1 << 0)
    public static let allowBluetoothA2DP = AudioCategoryOptionSet(rawValue: 1 << 1)
    public static let defaultToSpeaker = AudioCategoryOptionSet(rawValue: 1 << 2)
    public static let mixWithOthers = AudioCategoryOptionSet(rawValue: 1 << 3)
    public static let duckOthers = AudioCategoryOptionSet(rawValue: 1 << 4)
}

/// Complete audio session configuration for one engine (re)build.
public struct AudioSessionConfiguration: Equatable, Sendable {
    public let category: AudioCategoryKind
    public let mode: AudioSessionModeKind
    public let options: AudioCategoryOptionSet

    /// Whether the engine graph needs the input node (voice processing tap).
    public var needsInput: Bool { category == .playAndRecord }

    /// Bluetooth HFP input (headset or car mic), A2DP output, speaker when no headset is attached.
    public static let handsFree = AudioSessionConfiguration(
        category: .playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP, .allowBluetoothA2DP, .defaultToSpeaker]
    )
    /// Playback that mixes with and ducks other audio.
    public static let companionPlayback = AudioSessionConfiguration(
        category: .playback, mode: .spokenAudio, options: [.mixWithOthers, .duckOthers]
    )

    /// Select the configuration: hands-free always records; companion records only while the mic is wanted.
    public static func resolve(mode: VoiceAudioMode, recordRequested: Bool) -> AudioSessionConfiguration {
        switch mode {
        case .handsFree: return .handsFree
        case .companion: return recordRequested ? .handsFree : .companionPlayback
        }
    }
}

/// Route change reason mirrored from `AVAudioSession.RouteChangeReason`.
public enum AudioRouteChange: Equatable, Sendable {
    case newDeviceAvailable
    case oldDeviceUnavailable
    case categoryChange
    case override
    case wakeFromSleep
    case noSuitableRouteForCategory
    case routeConfigurationChange
    case unknown
    case other(UInt)

    /// Headset, Bluetooth or CarPlay changes and sample-rate changes need a rebuilt graph and converter.
    public var requiresEngineRebuild: Bool {
        switch self {
        case .newDeviceAvailable, .oldDeviceUnavailable, .override, .wakeFromSleep, .routeConfigurationChange: return true
        case .categoryChange, .noSuitableRouteForCategory, .unknown, .other: return false
        }
    }

    public var label: String {
        switch self {
        case .newDeviceAvailable: return "new_device"
        case .oldDeviceUnavailable: return "device_removed"
        case .categoryChange: return "category_change"
        case .override: return "override"
        case .wakeFromSleep: return "wake_from_sleep"
        case .noSuitableRouteForCategory: return "no_suitable_route"
        case .routeConfigurationChange: return "route_configuration_change"
        case .unknown: return "unknown"
        case let .other(raw): return "other_\(raw)"
        }
    }
}

/// Interruption, route and media-reset counters reported in diagnostics and soak reports.
public struct AudioRecoveryCounters: Equatable, Sendable {
    public var interruptionCount = 0
    public var interruptionResumeSuccessCount = 0
    public var interruptionResumeFailureCount = 0
    public var routeChangeCount = 0
    public var mediaResetCount = 0

    public init() {}
}

/// What the engine owner must do after a system audio notification.
public enum AudioRecoveryStep: Equatable, Sendable {
    /// Leave the engine as it is and republish state.
    case none
    /// Pause the player and engine; never fight for audio focus during a call, alarm or Siri.
    case pauseEngine
    /// Reactivate the session and rebuild the engine; report the outcome with `recordInterruptionResume`.
    case resumeAfterInterruption
    /// Rebuild the engine graph and converter for the current policy.
    case rebuildEngine(reason: String)
    /// Tear the engine down; rebuild it afterwards only when `rebuild` is true.
    case resetEngine(rebuild: Bool)
}

/// Recovery decisions for interruptions, route changes and media-services resets.
public struct AudioRecoveryMachine: Equatable, Sendable {
    public private(set) var counters = AudioRecoveryCounters()
    public private(set) var isInterrupted = false

    public init() {}

    public mutating func interruptionBegan() -> AudioRecoveryStep {
        counters.interruptionCount += 1
        isInterrupted = true
        return .pauseEngine
    }

    /// Resume only when the system allows it and the session is still wanted.
    public mutating func interruptionEnded(shouldResume: Bool, keepSessionAlive: Bool) -> AudioRecoveryStep {
        isInterrupted = false
        guard keepSessionAlive, shouldResume else { return .none }
        return .resumeAfterInterruption
    }

    public mutating func recordInterruptionResume(succeeded: Bool) {
        if succeeded {
            counters.interruptionResumeSuccessCount += 1
        } else {
            counters.interruptionResumeFailureCount += 1
        }
    }

    /// Rebuild on device and configuration changes, never while interrupted or when the session is not wanted.
    public mutating func routeChanged(_ change: AudioRouteChange, keepSessionAlive: Bool) -> AudioRecoveryStep {
        counters.routeChangeCount += 1
        guard change.requiresEngineRebuild, keepSessionAlive, !isInterrupted else { return .none }
        return .rebuildEngine(reason: "route_change_\(change.label)")
    }

    /// After `mediaServicesWereReset` every audio object is invalid: always tear down, rebuild if wanted.
    public mutating func mediaServicesReset(keepSessionAlive: Bool) -> AudioRecoveryStep {
        counters.mediaResetCount += 1
        return .resetEngine(rebuild: keepSessionAlive)
    }
}

/// Result of one audio session category switch, recorded for the lock-screen mic-switch probe.
public struct CategorySwitchRecord: Identifiable, Codable, Equatable, Sendable {
    public let id: String
    public let timestampEpoch: Double
    public let monotonicSeconds: Double
    public let appState: String
    public let fromCategory: String
    public let toCategory: String
    public let succeeded: Bool
    public let errorMessage: String?

    public init(
        id: String = UUID().uuidString,
        timestampEpoch: Double = Date().timeIntervalSince1970,
        monotonicSeconds: Double,
        appState: String,
        fromCategory: String,
        toCategory: String,
        succeeded: Bool,
        errorMessage: String? = nil
    ) {
        self.id = id
        self.timestampEpoch = timestampEpoch
        self.monotonicSeconds = monotonicSeconds
        self.appState = appState
        self.fromCategory = fromCategory
        self.toCategory = toCategory
        self.succeeded = succeeded
        self.errorMessage = errorMessage
    }
}

/// Telemetry read by soak heartbeats.
public struct AudioTelemetrySnapshot: Equatable, Sendable {
    public let engineRunning: Bool
    public let category: String
    public let route: String
    public let counters: AudioRecoveryCounters

    public init(engineRunning: Bool, category: String, route: String, counters: AudioRecoveryCounters) {
        self.engineRunning = engineRunning
        self.category = category
        self.route = route
        self.counters = counters
    }
}
