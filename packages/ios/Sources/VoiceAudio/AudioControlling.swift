import Foundation
import VoiceCore

/// Main-actor contract of the single audio owner: session category, engine, capture, playback and recovery.
///
/// `AudioSessionManager` is the iOS implementation; tests substitute a recording double.
@MainActor
public protocol VoiceAudioControlling: AnyObject {
    var mode: VoiceAudioMode { get }
    var isEngineRunning: Bool { get }
    var isMicCapturing: Bool { get }
    var isPlayingRemoteAudio: Bool { get }
    var isInterrupted: Bool { get }
    var currentCategoryName: String { get }
    var currentRouteSummary: String { get }
    var lastAudioError: String? { get }
    var counters: AudioRecoveryCounters { get }
    var categorySwitchRecords: [CategorySwitchRecord] { get }

    /// Captured 40-60 ms chunks of 24 kHz mono PCM16, delivered on the main actor in capture order.
    var onCapturedPCM16: ((Data) -> Void)? { get set }
    /// Called when every scheduled remote buffer has played back.
    var onPlaybackDrained: (() -> Void)? { get set }
    /// Interruption, route, probe and reset notes for the event log and the soak report.
    var onTelemetryEvent: ((String) -> Void)? { get set }
    /// Fired on the main actor whenever `isMicCapturing` transitions (including after async engine startup).
    var onMicCaptureChanged: ((Bool) -> Void)? { get set }

    func requestMicrophonePermission() async -> Bool
    /// Activate the background audio session and engine; a silent source keeps background audio alive.
    func start(mode: VoiceAudioMode?, captureImmediately: Bool, keepAliveSilentStream: Bool)
    /// Stop capture and playback and release audio focus.
    func stopAll()
    func setMode(_ mode: VoiceAudioMode)
    /// Companion mode switches `.playback` to `.playAndRecord` and records the switch outcome.
    func setMicCaptureEnabled(_ enabled: Bool)
    /// Try `.playback` to `.playAndRecord` once, record the result and revert after `delay` in companion mode.
    func probePlaybackToPlayAndRecordSwitch(
        revertToPlaybackAfterSeconds delay: TimeInterval, completion: ((CategorySwitchRecord) -> Void)?
    )
    func enqueuePCM16Playback(_ pcm: Data)
    /// Barge-in: drop every scheduled buffer immediately.
    func clearPlayback()
    /// Run `block` once all audio enqueued before this call has played; dropped if playback is cleared first.
    func notifyWhenPlaybackDrained(_ block: @escaping () -> Void)
    func playSoftChime(frequency: Double, durationSeconds: Double, amplitude: Float)
    func telemetrySnapshot() -> AudioTelemetrySnapshot
    /// `active`, `inactive` or `background`.
    func currentAppState() -> String
}
