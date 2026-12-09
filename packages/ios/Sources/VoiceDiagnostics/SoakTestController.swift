import Foundation
import VoiceAudio
import VoiceCore
#if canImport(Observation)
import Observation
#endif
#if canImport(UIKit)
import UIKit
#endif

/// Built-in lock-screen soak test (M0-1 gate) for `UIBackgroundModes = audio`.
///
/// 1. Every 5 s a heartbeat with monotonic time, engine state, route and recovery counters is
///    persisted; if iOS terminates the app, the next launch reports how long the run survived.
/// 2. Optional periodic chime (silent keep-alive stream plus a short tone) and a delayed
///    `.playback -> .playAndRecord` probe for testing the mic switch on the lock screen.
/// 3. The report exports as pretty-printed JSON with sorted keys.
@MainActor
@Observable
public final class SoakTestController {
    public static let defaultTargetDurationSeconds: TimeInterval = 3600
    public static let heartbeatIntervalSeconds: TimeInterval = 5
    /// Report events retained in the JSON report.
    public static let recentEventCapacity = 80

    public private(set) var isRunning = false
    public private(set) var elapsedSeconds: TimeInterval = 0
    public private(set) var targetDurationSeconds: TimeInterval = defaultTargetDurationSeconds
    public private(set) var activeReport: SoakSessionReport?
    public private(set) var lastCompletedOrKilledReport: SoakSessionReport?
    public var periodicChimeEnabled = true
    public var chimeIntervalSeconds: TimeInterval = 60
    public var delayedProbeSeconds: TimeInterval = 15
    public private(set) var probeCountdownRemaining = 0
    public private(set) var statusMessage = VoiceL10n.string("Soak test not started")

    @ObservationIgnored private let audio: any VoiceAudioControlling
    @ObservationIgnored private let store: any VoiceKeyValueStore
    @ObservationIgnored private let uptime: @MainActor () -> TimeInterval
    @ObservationIgnored private let now: @MainActor () -> Date
    @ObservationIgnored private let sleep: VoiceSleep
    @ObservationIgnored private let copyToPasteboard: @MainActor (String) -> Bool
    @ObservationIgnored private var heartbeatTask: Task<Void, Never>?
    @ObservationIgnored private var probeCountdownTask: Task<Void, Never>?
    @ObservationIgnored private var startMonotonic: TimeInterval = 0
    @ObservationIgnored private var lastTickMonotonic: TimeInterval = 0
    @ObservationIgnored private var lastChimeMonotonic: TimeInterval = 0
    @ObservationIgnored private var sequence = 0
    @ObservationIgnored private let isoFormatter: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    public init(
        audio: any VoiceAudioControlling,
        store: any VoiceKeyValueStore,
        uptime: @escaping @MainActor () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        now: @escaping @MainActor () -> Date = { Date() },
        sleep: @escaping VoiceSleep = systemVoiceSleep,
        copyToPasteboard: @escaping @MainActor (String) -> Bool = SoakTestController.writeSystemPasteboard
    ) {
        self.audio = audio
        self.store = store
        self.uptime = uptime
        self.now = now
        self.sleep = sleep
        self.copyToPasteboard = copyToPasteboard
        loadPersistedReports()
    }

    /// Write text to the system pasteboard; false where no pasteboard is available.
    public static func writeSystemPasteboard(_ text: String) -> Bool {
        #if canImport(UIKit)
        UIPasteboard.general.string = text
        return true
        #else
        return false
        #endif
    }

    // MARK: - Control

    /// Start a soak run; the engine keeps a silent output stream so iOS does not reclaim the session.
    public func startSoak(mode: VoiceAudioMode, targetSeconds: TimeInterval = defaultTargetDurationSeconds) {
        stopTimers()
        targetDurationSeconds = targetSeconds
        startMonotonic = uptime()
        lastTickMonotonic = startMonotonic
        lastChimeMonotonic = startMonotonic
        sequence = 0
        elapsedSeconds = 0
        isRunning = true
        audio.start(mode: mode, captureImmediately: false, keepAliveSilentStream: true)

        let startedAt = now()
        var report = SoakSessionReport(
            runId: UUID().uuidString,
            startedAtISO: isoFormatter.string(from: startedAt),
            startedAtEpoch: startedAt.timeIntervalSince1970,
            startedMonotonicSeconds: startMonotonic,
            targetDurationSeconds: targetSeconds,
            audioMode: mode.rawValue,
            periodicChimeEnabled: periodicChimeEnabled,
            finishedCleanly: false,
            finishedAtISO: nil,
            lastHeartbeat: nil,
            heartbeatCount: 0,
            maxGapSeconds: 0,
            interruptionCount: 0,
            interruptionResumeSuccessCount: 0,
            interruptionResumeFailureCount: 0,
            routeChangeCount: 0,
            mediaResetCount: 0,
            categorySwitchRecords: [],
            recentEvents: []
        )
        report.absorb(counters: audio.counters, records: audio.categorySwitchRecords)
        activeReport = report
        save(report, forKey: VoicePreferenceKey.activeSoakReport)
        statusMessage = VoiceL10n.string("Soak running (target %lld min); you can lock the screen now", Int64(targetSeconds / 60))
        recordHeartbeat(note: "soak_started")
        startHeartbeatLoop()
    }

    /// End the run cleanly, either manually or because the target duration was reached.
    public func stopSoak(reason: String = "manual_stop", completedTarget: Bool = false) {
        guard isRunning else { return }
        stopTimers()
        isRunning = false
        recordHeartbeat(note: reason)
        if var report = activeReport {
            report.finishedCleanly = true
            report.finishedAtISO = isoFormatter.string(from: now())
            report.absorb(counters: audio.counters, records: audio.categorySwitchRecords)
            activeReport = report
            lastCompletedOrKilledReport = report
            save(report, forKey: VoicePreferenceKey.previousSoakReport)
            store.removeObject(forKey: VoicePreferenceKey.activeSoakReport)
        }
        if completedTarget {
            audio.playSoftChime(frequency: 880, durationSeconds: 0.25, amplitude: 0.08)
            statusMessage = VoiceL10n.string("Soak target reached; copy the JSON report")
        } else {
            statusMessage = VoiceL10n.string("Soak stopped manually after %@", ElapsedTime.format(elapsedSeconds, style: .units))
        }
    }

    /// Play one simulated announcement chime now (verifies background audio output).
    public func triggerSimulatedChimeNow() {
        audio.playSoftChime(frequency: 660, durationSeconds: 0.16, amplitude: 0.06)
        recordHeartbeat(note: "manual_chime")
    }

    /// Run the `.playback -> .playAndRecord` mic-switch probe now.
    public func runCategorySwitchProbeNow() {
        statusMessage = VoiceL10n.string("Running the .playback -> .playAndRecord mic-switch probe...")
        audio.probePlaybackToPlayAndRecordSwitch(revertToPlaybackAfterSeconds: 2.0) { [weak self] record in
            guard let self else { return }
            self.statusMessage = record.succeeded
                ? VoiceL10n.string("Mic-switch probe succeeded (appState=%@, %@ -> %@)", record.appState, record.fromCategory, record.toCategory)
                : VoiceL10n.string("Mic-switch probe failed (appState=%@): %@", record.appState, record.errorMessage ?? VoiceL10n.string("unknown error"))
            self.syncProbeRecordsIntoReport(note: record.succeeded ? "probe_ok" : "probe_fail")
        }
    }

    /// Count down, then run the probe; lock the screen right after tapping to test the locked state.
    public func scheduleDelayedLockScreenProbe() {
        probeCountdownTask?.cancel()
        let seconds = max(3, Int(delayedProbeSeconds.rounded()))
        probeCountdownRemaining = seconds
        statusMessage = VoiceL10n.string("The mic-switch probe runs in %lld s; lock the screen now", Int64(seconds))
        if !audio.isEngineRunning {
            audio.start(mode: audio.mode, captureImmediately: false, keepAliveSilentStream: true)
        }
        probeCountdownTask = scheduleOnMainActor(every: .seconds(1), sleep: sleep) { [weak self] in
            guard let self else { return false }
            self.probeCountdownRemaining -= 1
            guard self.probeCountdownRemaining <= 0 else { return true }
            self.probeCountdownRemaining = 0
            self.probeCountdownTask = nil
            self.runCategorySwitchProbeNow()
            return false
        }
    }

    /// Append an external audio or remote-control note to the running report.
    public func recordExternalNote(_ note: String) {
        guard isRunning else { return }
        recordHeartbeat(note: note)
    }

    /// Current or last report as pretty-printed JSON with sorted keys.
    public func exportJSONReport() -> String {
        guard let report = activeReport ?? lastCompletedOrKilledReport else {
            return "{\n  \"status\": \"no_soak_report_yet\"\n}"
        }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        guard let data = try? encoder.encode(report) else {
            return "{\n  \"error\": \"encode_failed\"\n}"
        }
        return String(decoding: data, as: UTF8.self)
    }

    public func copyJSONReportToPasteboard() {
        let json = exportJSONReport()
        statusMessage = copyToPasteboard(json)
            ? VoiceL10n.string("Copied the soak JSON report (%lld characters)", Int64(json.count))
            : VoiceL10n.string("No pasteboard is available on this platform; the report was not copied")
    }

    /// One heartbeat period: optional chime, persisted heartbeat, and completion at the target duration.
    public func heartbeatTick() {
        guard isRunning else { return }
        let nowMonotonic = uptime()
        var note: String?
        if periodicChimeEnabled && nowMonotonic - lastChimeMonotonic >= chimeIntervalSeconds {
            lastChimeMonotonic = nowMonotonic
            audio.playSoftChime(frequency: 660, durationSeconds: 0.12, amplitude: 0.04)
            note = "periodic_chime"
        }
        recordHeartbeat(note: note)
        if elapsedSeconds >= targetDurationSeconds {
            stopSoak(reason: "target_duration_reached", completedTarget: true)
        }
    }

    // MARK: - Internals

    /// A report still marked unfinished at launch means the process died mid-run.
    private func loadPersistedReports() {
        let decoder = JSONDecoder()
        if let data = store.data(forKey: VoicePreferenceKey.previousSoakReport),
           let previous = try? decoder.decode(SoakSessionReport.self, from: data) {
            lastCompletedOrKilledReport = previous
        }
        if let data = store.data(forKey: VoicePreferenceKey.activeSoakReport),
           let interrupted = try? decoder.decode(SoakSessionReport.self, from: data),
           !interrupted.finishedCleanly {
            lastCompletedOrKilledReport = interrupted
            save(interrupted, forKey: VoicePreferenceKey.previousSoakReport)
            store.removeObject(forKey: VoicePreferenceKey.activeSoakReport)
            statusMessage = VoiceL10n.string(
                "The previous soak ended abnormally after %lld s (%@)",
                Int64(interrupted.survivedSeconds.rounded()), ElapsedTime.format(interrupted.survivedSeconds, style: .units)
            )
        }
    }

    private func startHeartbeatLoop() {
        heartbeatTask = scheduleOnMainActor(every: .seconds(Self.heartbeatIntervalSeconds), sleep: sleep) { [weak self] in
            guard let self, self.isRunning else { return false }
            self.heartbeatTick()
            return self.isRunning
        }
    }

    private func stopTimers() {
        heartbeatTask?.cancel()
        heartbeatTask = nil
        probeCountdownTask?.cancel()
        probeCountdownTask = nil
        probeCountdownRemaining = 0
    }

    private func recordHeartbeat(note: String?) {
        let wallClock = now()
        let nowMonotonic = uptime()
        let elapsed = max(0, nowMonotonic - startMonotonic)
        let gap = sequence == 0 ? 0 : max(0, nowMonotonic - lastTickMonotonic)
        lastTickMonotonic = nowMonotonic
        elapsedSeconds = elapsed
        sequence += 1

        let snapshot = audio.telemetrySnapshot()
        let entry = SoakLogEntry(
            seq: sequence,
            wallClockISO: isoFormatter.string(from: wallClock),
            epochSeconds: wallClock.timeIntervalSince1970,
            monotonicSeconds: nowMonotonic,
            elapsedSeconds: elapsed,
            engineRunning: snapshot.engineRunning,
            audioMode: audio.mode.rawValue,
            audioCategory: snapshot.category,
            routeSummary: snapshot.route,
            appState: audio.currentAppState(),
            interruptionCount: snapshot.counters.interruptionCount,
            routeChangeCount: snapshot.counters.routeChangeCount,
            mediaResetCount: snapshot.counters.mediaResetCount,
            note: note
        )
        guard var report = activeReport else { return }
        report.lastHeartbeat = entry
        report.heartbeatCount += 1
        report.maxGapSeconds = max(report.maxGapSeconds, gap)
        report.absorb(counters: audio.counters, records: audio.categorySwitchRecords)
        // Keep notes, the first 20 beats and every 12th beat (one per minute).
        if note != nil || report.recentEvents.count < 20 || sequence % 12 == 0 {
            report.recentEvents.appendBounded(entry, capacity: Self.recentEventCapacity)
        }
        activeReport = report
        save(report, forKey: VoicePreferenceKey.activeSoakReport)
    }

    private func syncProbeRecordsIntoReport(note: String) {
        if isRunning {
            recordHeartbeat(note: note)
        } else if var previous = lastCompletedOrKilledReport {
            previous.categorySwitchRecords = audio.categorySwitchRecords
            lastCompletedOrKilledReport = previous
            save(previous, forKey: VoicePreferenceKey.previousSoakReport)
        }
    }

    private func save(_ report: SoakSessionReport, forKey key: String) {
        do {
            store.set(try JSONEncoder().encode(report), forKey: key)
        } catch {
            statusMessage = VoiceL10n.string("Saving the soak report failed: %@", error.localizedDescription)
        }
    }
}
