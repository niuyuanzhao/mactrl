import Foundation
import VoiceAudio

/// One persisted soak heartbeat. Field names are the JSON report keys.
public struct SoakLogEntry: Identifiable, Codable, Equatable, Sendable {
    public let id: String
    public let seq: Int
    public let wallClockISO: String
    public let epochSeconds: Double
    public let monotonicSeconds: Double
    public let elapsedSeconds: Double
    public let engineRunning: Bool
    public let audioMode: String
    public let audioCategory: String
    public let routeSummary: String
    public let appState: String
    public let interruptionCount: Int
    public let routeChangeCount: Int
    public let mediaResetCount: Int
    public let note: String?

    public init(
        id: String = UUID().uuidString,
        seq: Int,
        wallClockISO: String,
        epochSeconds: Double,
        monotonicSeconds: Double,
        elapsedSeconds: Double,
        engineRunning: Bool,
        audioMode: String,
        audioCategory: String,
        routeSummary: String,
        appState: String,
        interruptionCount: Int,
        routeChangeCount: Int,
        mediaResetCount: Int,
        note: String? = nil
    ) {
        self.id = id
        self.seq = seq
        self.wallClockISO = wallClockISO
        self.epochSeconds = epochSeconds
        self.monotonicSeconds = monotonicSeconds
        self.elapsedSeconds = elapsedSeconds
        self.engineRunning = engineRunning
        self.audioMode = audioMode
        self.audioCategory = audioCategory
        self.routeSummary = routeSummary
        self.appState = appState
        self.interruptionCount = interruptionCount
        self.routeChangeCount = routeChangeCount
        self.mediaResetCount = mediaResetCount
        self.note = note
    }
}

/// Persisted soak run report. Field names are the JSON report keys.
public struct SoakSessionReport: Codable, Equatable, Sendable {
    public let runId: String
    public let startedAtISO: String
    public let startedAtEpoch: Double
    public let startedMonotonicSeconds: Double
    public let targetDurationSeconds: Double
    public let audioMode: String
    public let periodicChimeEnabled: Bool
    public var finishedCleanly: Bool
    public var finishedAtISO: String?
    public var lastHeartbeat: SoakLogEntry?
    public var heartbeatCount: Int
    public var maxGapSeconds: Double
    public var interruptionCount: Int
    public var interruptionResumeSuccessCount: Int
    public var interruptionResumeFailureCount: Int
    public var routeChangeCount: Int
    public var mediaResetCount: Int
    public var categorySwitchRecords: [CategorySwitchRecord]
    public var recentEvents: [SoakLogEntry]

    /// Elapsed seconds at the last persisted heartbeat; after a kill this is how long the run survived.
    public var survivedSeconds: Double {
        lastHeartbeat?.elapsedSeconds ?? 0
    }

    /// Copy the audio recovery counters and probe records into the report.
    public mutating func absorb(counters: AudioRecoveryCounters, records: [CategorySwitchRecord]) {
        interruptionCount = counters.interruptionCount
        interruptionResumeSuccessCount = counters.interruptionResumeSuccessCount
        interruptionResumeFailureCount = counters.interruptionResumeFailureCount
        routeChangeCount = counters.routeChangeCount
        mediaResetCount = counters.mediaResetCount
        categorySwitchRecords = records
    }
}
