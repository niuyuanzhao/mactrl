#if os(iOS)
import AVFoundation
#if canImport(CoreAudio)
import CoreAudio
#endif
import Foundation
import UIKit
import VoiceCore
#if canImport(Observation)
import Observation
#endif

/// Single owner of `AVAudioSession` and `AVAudioEngine` for 24 kHz mono PCM16 duplex audio.
///
/// - Only the standard `UIBackgroundModes = audio` capability is used.
/// - Capture is converted from any hardware format (HFP 8/16 kHz, AirPods, 48 kHz speaker) with
///   `AVAudioConverter`; playback is scheduled on an `AVAudioPlayerNode` and can be cleared instantly.
/// - Hands-free mode runs `.playAndRecord` + `.voiceChat` with voice processing (hardware AEC);
///   companion mode runs `.playback` mixed with other audio and switches to recording on demand.
/// - Interruptions, route changes and media-services resets are recovered by `AudioRecoveryMachine`.
///
/// Published state lives on the main actor; engine work runs on a private serial queue.
@MainActor
@Observable
public final class AudioSessionManager: VoiceAudioControlling {
    public private(set) var mode: VoiceAudioMode = .handsFree
    public private(set) var isEngineRunning = false
    public private(set) var isMicCapturing = false
    public private(set) var isPlayingRemoteAudio = false
    public private(set) var isInterrupted = false
    public private(set) var currentCategoryName = "inactive"
    public private(set) var currentRouteSummary = VoiceL10n.string("Unknown route")
    public private(set) var lastAudioError: String?
    public private(set) var counters = AudioRecoveryCounters()
    public private(set) var categorySwitchRecords: [CategorySwitchRecord] = []

    @ObservationIgnored public var onCapturedPCM16: ((Data) -> Void)?
    @ObservationIgnored public var onPlaybackDrained: (() -> Void)?
    @ObservationIgnored public var onTelemetryEvent: ((String) -> Void)?
    @ObservationIgnored public var onMicCaptureChanged: ((Bool) -> Void)?

    @ObservationIgnored private var driver: AudioEngineDriver?
    @ObservationIgnored private var nextCallbackID: UInt64 = 0
    @ObservationIgnored private var drainWaiters: [UInt64: () -> Void] = [:]
    @ObservationIgnored private var probeCompletions: [UInt64: (CategorySwitchRecord) -> Void] = [:]

    public init() {
        let driver = AudioEngineDriver { [weak self] event in
            DispatchQueue.main.async {
                MainActor.assumeIsolated { self?.apply(event) }
            }
        }
        self.driver = driver
        driver.installNotificationObservers()
        driver.refreshState()
    }

    public func requestMicrophonePermission() async -> Bool {
        switch AVAudioApplication.shared.recordPermission {
        case .granted: return true
        case .denied: return false
        case .undetermined: return await AVAudioApplication.requestRecordPermission()
        @unknown default: return false
        }
    }

    public func start(mode newMode: VoiceAudioMode? = nil, captureImmediately: Bool = false, keepAliveSilentStream: Bool = true) {
        driver?.start(mode: newMode, captureImmediately: captureImmediately, keepAliveSilentStream: keepAliveSilentStream)
    }

    public func stopAll() {
        driver?.stopAll()
    }

    public func setMode(_ newMode: VoiceAudioMode) {
        driver?.setMode(newMode)
    }

    public func setMicCaptureEnabled(_ enabled: Bool) {
        driver?.setMicCaptureEnabled(enabled)
    }

    public func probePlaybackToPlayAndRecordSwitch(revertToPlaybackAfterSeconds delay: TimeInterval = 2.0, completion: ((CategorySwitchRecord) -> Void)? = nil) {
        var completionID: UInt64?
        if let completion {
            let id = allocateCallbackID()
            probeCompletions[id] = completion
            completionID = id
        }
        driver?.probePlaybackToPlayAndRecordSwitch(revertAfter: delay, completionID: completionID)
    }

    public func enqueuePCM16Playback(_ pcm: Data) {
        guard !pcm.isEmpty else { return }
        driver?.enqueuePlayback(pcm)
    }

    public func clearPlayback() {
        driver?.clearPlayback()
    }

    public func notifyWhenPlaybackDrained(_ block: @escaping () -> Void) {
        let id = allocateCallbackID()
        drainWaiters[id] = block
        driver?.registerDrainWaiter(id)
    }

    public func playSoftChime(frequency: Double = 660, durationSeconds: Double = 0.14, amplitude: Float = 0.06) {
        enqueuePCM16Playback(PCM16.softChime(frequency: frequency, durationSeconds: durationSeconds, amplitude: amplitude))
    }

    public func telemetrySnapshot() -> AudioTelemetrySnapshot {
        // Engine objects are queue-confined; report the published mirror and queue a refresh for the next beat.
        driver?.refreshState()
        let session = AVAudioSession.sharedInstance()
        return AudioTelemetrySnapshot(
            engineRunning: isEngineRunning,
            category: session.category.rawValue,
            route: describeAudioRoute(session.currentRoute),
            counters: counters
        )
    }

    public func currentAppState() -> String {
        describeApplicationState(UIApplication.shared.applicationState)
    }

    private func allocateCallbackID() -> UInt64 {
        nextCallbackID &+= 1
        return nextCallbackID
    }

    private func apply(_ event: AudioEngineEvent) {
        switch event {
        case let .state(state):
            let wasMicCapturing = isMicCapturing
            isEngineRunning = state.isEngineRunning
            isMicCapturing = state.isMicCapturing
            isInterrupted = state.isInterrupted
            currentCategoryName = state.categoryName
            currentRouteSummary = state.routeSummary
            counters = state.counters
            if let error = state.error {
                lastAudioError = error
            } else if state.isEngineRunning {
                lastAudioError = nil
            }
            if wasMicCapturing != isMicCapturing {
                onMicCaptureChanged?(isMicCapturing)
            }
        case let .mode(newMode):
            mode = newMode
        case let .playing(playing):
            if isPlayingRemoteAudio != playing { isPlayingRemoteAudio = playing }
        case let .playbackDrained(waiterIDs):
            isPlayingRemoteAudio = false
            onPlaybackDrained?()
            fireDrainWaiters(waiterIDs)
        case let .drainWaitersReady(waiterIDs):
            fireDrainWaiters(waiterIDs)
        case let .drainWaitersDropped(waiterIDs):
            for id in waiterIDs { drainWaiters[id] = nil }
        case let .categorySwitch(record, completionID):
            categorySwitchRecords.appendBounded(record, capacity: 50)
            if let completionID, let completion = probeCompletions.removeValue(forKey: completionID) {
                completion(record)
            }
        case let .telemetry(text):
            onTelemetryEvent?(text)
        case let .captured(chunk):
            onCapturedPCM16?(chunk)
        }
    }

    private func fireDrainWaiters(_ ids: [UInt64]) {
        for id in ids {
            drainWaiters.removeValue(forKey: id)?()
        }
    }
}

/// State and notifications posted from the engine queue to the main actor.
enum AudioEngineEvent: Sendable {
    struct State: Sendable {
        let isEngineRunning: Bool
        let isMicCapturing: Bool
        let isInterrupted: Bool
        let categoryName: String
        let routeSummary: String
        let counters: AudioRecoveryCounters
        let error: String?
    }

    case state(State)
    case mode(VoiceAudioMode)
    case playing(Bool)
    case playbackDrained([UInt64])
    case drainWaitersReady([UInt64])
    case drainWaitersDropped([UInt64])
    case categorySwitch(CategorySwitchRecord, completionID: UInt64?)
    case telemetry(String)
    case captured(Data)
}

/// Engine owner. Every member below is confined to `queue`, except the capture fields guarded by
/// `captureLock`, which the input tap reads on the real-time audio thread.
final class AudioEngineDriver: @unchecked Sendable {
    private let queue = DispatchQueue(label: "voicecopilot.audio.engine", qos: .userInteractive)
    private let emit: @Sendable (AudioEngineEvent) -> Void
    private let wireFormat: AVAudioFormat
    private let playbackFormat: AVAudioFormat

    private var engine = AVAudioEngine()
    private var playerNode = AVAudioPlayerNode()
    private var keepAliveSourceNode: AVAudioSourceNode?
    private var observers: [any NSObjectProtocol] = []
    private var activeMode: VoiceAudioMode = .handsFree
    private var inputTapInstalled = false
    /// Intent: keep the background session and engine running.
    private var shouldKeepSessionAlive = false
    /// Companion mode has temporarily switched to `.playAndRecord`.
    private var companionInRecordCategory = false
    /// Silent source that keeps an active output graph between announcements.
    private var keepAliveSilentStreamEnabled = false
    private var scheduledBufferCount = 0
    private var playbackGeneration: UInt64 = 0
    private var drainWaiterIDs: [UInt64] = []
    private var recovery = AudioRecoveryMachine()
    /// Message of the most recent failed rebuild, for probe records.
    private var lastFailure: String?

    private let captureLock = NSLock()
    private var wantsMicCapture = false
    private var captureInterrupted = false
    private var inputConverter: AVAudioConverter?
    private var chunker = PCM16ChunkAccumulator()

    init(emit: @escaping @Sendable (AudioEngineEvent) -> Void) {
        self.emit = emit
        guard let wire = AVAudioFormat(
            commonFormat: .pcmFormatInt16, sampleRate: Double(VoiceAudioFormat.sampleRateHz),
            channels: AVAudioChannelCount(VoiceAudioFormat.channels), interleaved: true
        ), let playback = AVAudioFormat(
            commonFormat: .pcmFormatFloat32, sampleRate: Double(VoiceAudioFormat.sampleRateHz),
            channels: AVAudioChannelCount(VoiceAudioFormat.channels), interleaved: false
        ) else {
            preconditionFailure("24 kHz mono PCM formats must be constructible")
        }
        wireFormat = wire
        playbackFormat = playback
    }

    deinit {
        for token in observers {
            NotificationCenter.default.removeObserver(token)
        }
    }

    // MARK: - Commands (all hop onto the engine queue)

    fileprivate func refreshState() {
        queue.async { self.publishState(error: nil) }
    }

    fileprivate func start(mode newMode: VoiceAudioMode?, captureImmediately: Bool, keepAliveSilentStream: Bool) {
        queue.async {
            if let newMode {
                self.activeMode = newMode
                self.emit(.mode(newMode))
            }
            self.shouldKeepSessionAlive = true
            self.setCaptureWanted(captureImmediately)
            self.keepAliveSilentStreamEnabled = keepAliveSilentStream
            self.companionInRecordCategory = self.activeMode == .companion && captureImmediately
            self.rebuildEngine(failure: VoiceL10n.string("Failed to start the audio engine"))
        }
    }

    fileprivate func stopAll() {
        queue.async {
            self.shouldKeepSessionAlive = false
            self.setCaptureWanted(false)
            self.companionInRecordCategory = false
            self.keepAliveSilentStreamEnabled = false
            self.teardownEngine()
            do {
                try AVAudioSession.sharedInstance().setActive(false, options: [.notifyOthersOnDeactivation])
            } catch {
                // Deactivation failure does not block stopping; report it.
                self.emit(.telemetry(VoiceL10n.string("Releasing audio focus failed: %@", error.localizedDescription)))
            }
            self.publishState(error: nil)
        }
    }

    fileprivate func setMode(_ newMode: VoiceAudioMode) {
        queue.async {
            let previousMode = self.activeMode
            guard previousMode != newMode else { return }
            self.activeMode = newMode
            self.emit(.mode(newMode))
            self.companionInRecordCategory = false
            guard self.shouldKeepSessionAlive else {
                self.publishState(error: nil)
                return
            }
            self.rebuildRecordingCategorySwitch(
                target: AudioSessionConfiguration.resolve(mode: newMode, recordRequested: false),
                success: VoiceL10n.string("Mode switched: %@ -> %@", previousMode.displayName, newMode.displayName),
                failure: VoiceL10n.string("Failed to switch audio mode")
            )
        }
    }

    fileprivate func setMicCaptureEnabled(_ enabled: Bool) {
        queue.async {
            self.captureLock.lock()
            self.wantsMicCapture = enabled
            self.chunker.reset()
            self.captureLock.unlock()

            if !self.shouldKeepSessionAlive {
                guard enabled else {
                    self.publishState(error: nil)
                    return
                }
                self.shouldKeepSessionAlive = true
                self.keepAliveSilentStreamEnabled = true
            }

            if self.activeMode == .companion {
                self.switchCompanionCategory(recording: enabled)
                return
            }
            // Hands-free always runs `.playAndRecord`; make sure the engine and the tap are up.
            guard !self.engine.isRunning || (enabled && !self.inputTapInstalled) else {
                self.publishState(error: nil)
                return
            }
            self.rebuildEngine(failure: VoiceL10n.string("Failed to start microphone capture")) { self.setCaptureWanted(false) }
        }
    }

    fileprivate func probePlaybackToPlayAndRecordSwitch(revertAfter delay: TimeInterval, completionID: UInt64?) {
        queue.async {
            let session = AVAudioSession.sharedInstance()
            let fromCategory = session.category.rawValue
            let targetCategory = AVAudioSession.Category.playAndRecord.rawValue
            let wasHandsFree = self.activeMode == .handsFree
            do {
                if !wasHandsFree { self.companionInRecordCategory = true }
                try self.applyCategory(.handsFree)
                try session.setActive(true, options: [])
                if self.shouldKeepSessionAlive {
                    try self.rebuildAndStartEngine(needsInput: true)
                }
                self.recordCategorySwitch(
                    from: fromCategory, to: session.category.rawValue, succeeded: true, error: nil, completionID: completionID
                )
                self.publishState(error: nil)
                self.emit(.telemetry(VoiceL10n.string("Mic-switch probe succeeded: %@ -> %@", fromCategory, session.category.rawValue)))
                if !wasHandsFree && delay > 0 {
                    self.queue.asyncAfter(deadline: .now() + delay) { self.revertProbe() }
                }
            } catch {
                if !wasHandsFree { self.companionInRecordCategory = false }
                self.recordCategorySwitch(
                    from: fromCategory, to: targetCategory, succeeded: false, error: error.localizedDescription,
                    completionID: completionID
                )
                self.publishState(error: VoiceL10n.string("Mic-switch probe failed: %@", error.localizedDescription))
                self.emit(.telemetry(VoiceL10n.string("Mic-switch probe failed (%@ -> %@): %@", fromCategory, targetCategory, error.localizedDescription)))
            }
        }
    }

    fileprivate func enqueuePlayback(_ pcm: Data) {
        queue.async {
            let samples = PCM16.floatSamples(fromLittleEndian: pcm)
            guard !samples.isEmpty else { return }
            if !self.engine.isRunning {
                self.shouldKeepSessionAlive = true
                do {
                    try self.configureAndStartEngine()
                } catch {
                    self.publishState(error: VoiceL10n.string("Starting the engine for playback failed: %@", error.localizedDescription))
                    return
                }
            }
            guard let buffer = AVAudioPCMBuffer(pcmFormat: self.playbackFormat, frameCapacity: AVAudioFrameCount(samples.count)),
                  let channel = buffer.floatChannelData?[0] else {
                self.publishState(error: VoiceL10n.string("Allocating a playback buffer failed"))
                return
            }
            buffer.frameLength = AVAudioFrameCount(samples.count)
            samples.withUnsafeBufferPointer { source in
                channel.update(from: source.baseAddress!, count: samples.count)
            }
            let generation = self.playbackGeneration
            self.scheduledBufferCount += 1
            self.emit(.playing(true))
            if !self.playerNode.isPlaying {
                self.playerNode.play()
            }
            self.playerNode.scheduleBuffer(buffer, completionCallbackType: .dataPlayedBack) { _ in
                self.queue.async { self.completeScheduledBuffer(generation: generation) }
            }
        }
    }

    fileprivate func clearPlayback() {
        queue.async {
            self.invalidatePlaybackGeneration()
            if self.playerNode.engine != nil {
                self.playerNode.stop()
                self.playerNode.reset()
                if self.engine.isRunning {
                    self.playerNode.play()
                }
            }
            self.emit(.playing(false))
        }
    }

    fileprivate func registerDrainWaiter(_ id: UInt64) {
        queue.async {
            if self.scheduledBufferCount == 0 {
                self.emit(.drainWaitersReady([id]))
            } else {
                self.drainWaiterIDs.append(id)
            }
        }
    }

    // MARK: - System notifications

    fileprivate func installNotificationObservers() {
        let center = NotificationCenter.default
        let session = AVAudioSession.sharedInstance()
        observers.append(center.addObserver(
            forName: AVAudioSession.interruptionNotification, object: session, queue: nil
        ) { [weak self] note in
            guard let info = note.userInfo,
                  let typeRaw = info[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: typeRaw) else { return }
            let optionsRaw = info[AVAudioSessionInterruptionOptionKey] as? UInt ?? 0
            let shouldResume = AVAudioSession.InterruptionOptions(rawValue: optionsRaw).contains(.shouldResume)
            guard let self else { return }
            self.queue.async { self.handleInterruption(began: type == .began, shouldResume: shouldResume) }
        })
        observers.append(center.addObserver(
            forName: AVAudioSession.routeChangeNotification, object: session, queue: nil
        ) { [weak self] note in
            let reasonRaw = note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt ?? 0
            let change = mapRouteChange(AVAudioSession.RouteChangeReason(rawValue: reasonRaw) ?? .unknown)
            guard let self else { return }
            self.queue.async { self.handleRouteChange(change) }
        })
        observers.append(center.addObserver(
            forName: AVAudioSession.mediaServicesWereResetNotification, object: session, queue: nil
        ) { [weak self] _ in
            guard let self else { return }
            self.queue.async { self.handleMediaServicesReset() }
        })
    }

    private func handleInterruption(began: Bool, shouldResume: Bool) {
        if began {
            setCaptureInterrupted(true)
            _ = recovery.interruptionBegan()
            if playerNode.engine != nil { playerNode.pause() }
            if engine.isRunning { engine.pause() }
            publishState(error: nil)
            emit(.telemetry(VoiceL10n.string("Audio interruption began (call or system focus); engine paused")))
            return
        }
        setCaptureInterrupted(false)
        switch recovery.interruptionEnded(shouldResume: shouldResume, keepSessionAlive: shouldKeepSessionAlive) {
        case .resumeAfterInterruption:
            // configureAndStartEngine reactivates the session before rebuilding the graph.
            let resumed = rebuildEngine(
                success: VoiceL10n.string("Audio interruption ended (shouldResume); engine rebuilt and resumed"),
                failure: VoiceL10n.string("Resuming after the interruption failed")
            )
            recovery.recordInterruptionResume(succeeded: resumed)
            publishState(error: resumed ? nil : lastFailure)
        default:
            publishState(error: nil)
            if shouldKeepSessionAlive {
                emit(.telemetry(VoiceL10n.string("Audio interruption ended without shouldResume; staying paused until the user acts")))
            }
        }
    }

    private func handleRouteChange(_ change: AudioRouteChange) {
        let step = recovery.routeChanged(change, keepSessionAlive: shouldKeepSessionAlive)
        emit(.telemetry(VoiceL10n.string("Audio route changed (%@): %@", change.label, describeAudioRoute(AVAudioSession.sharedInstance().currentRoute))))
        guard case .rebuildEngine = step else {
            publishState(error: nil)
            return
        }
        rebuildEngine(failure: VoiceL10n.string("Rebuilding the engine after a route change failed"))
    }

    private func handleMediaServicesReset() {
        let step = recovery.mediaServicesReset(keepSessionAlive: shouldKeepSessionAlive)
        emit(.telemetry(VoiceL10n.string("Media services were reset; rebuilding the audio engine")))
        teardownEngine()
        guard case .resetEngine(rebuild: true) = step else {
            publishState(error: nil)
            return
        }
        rebuildEngine(
            success: VoiceL10n.string("Audio engine recovered after the media services reset"),
            failure: VoiceL10n.string("Recovering from the media services reset failed")
        )
    }

    // MARK: - Session and engine assembly

    private func configureAndStartEngine() throws {
        let configuration = AudioSessionConfiguration.resolve(
            mode: activeMode, recordRequested: companionInRecordCategory || isCaptureWanted()
        )
        try applyCategory(configuration)
        let session = AVAudioSession.sharedInstance()
        do {
            try session.setPreferredSampleRate(Double(VoiceAudioFormat.sampleRateHz))
            try session.setPreferredIOBufferDuration(0.02)
        } catch {
            // Preferences are hints; the converter adapts to whatever the hardware runs.
            emit(.telemetry(VoiceL10n.string("Audio session preference rejected: %@", error.localizedDescription)))
        }
        try session.setActive(true, options: [])
        try rebuildAndStartEngine(needsInput: configuration.needsInput)
    }

    private func applyCategory(_ configuration: AudioSessionConfiguration) throws {
        try AVAudioSession.sharedInstance().setCategory(
            configuration.avCategory, mode: configuration.avMode, options: configuration.avOptions
        )
    }

    private func rebuildAndStartEngine(needsInput: Bool) throws {
        teardownEngine()
        let newEngine = AVAudioEngine()
        let newPlayer = AVAudioPlayerNode()
        engine = newEngine
        playerNode = newPlayer
        newEngine.attach(newPlayer)
        newEngine.connect(newPlayer, to: newEngine.mainMixerNode, format: playbackFormat)

        if keepAliveSilentStreamEnabled {
            // Zero-amplitude source: keeps an active output graph so background audio is not reclaimed.
            let silence = AVAudioSourceNode(format: playbackFormat) { _, _, _, audioBufferList -> OSStatus in
                for buffer in UnsafeMutableAudioBufferListPointer(audioBufferList) {
                    guard let data = buffer.mData else { continue }
                    memset(data, 0, Int(buffer.mDataByteSize))
                }
                return noErr
            }
            newEngine.attach(silence)
            newEngine.connect(silence, to: newEngine.mainMixerNode, format: playbackFormat)
            keepAliveSourceNode = silence
        }

        if needsInput {
            let inputNode = newEngine.inputNode
            // Voice processing I/O provides hardware echo cancellation so speaker or car audio does not barge in.
            do {
                try inputNode.setVoiceProcessingEnabled(true)
            } catch {
                emit(.telemetry(VoiceL10n.string("Hardware AEC unavailable; capturing without voice processing: %@", error.localizedDescription)))
            }
            let hardwareFormat = inputNode.outputFormat(forBus: 0)
            if hardwareFormat.sampleRate > 0 && hardwareFormat.channelCount > 0 {
                let converter = AVAudioConverter(from: hardwareFormat, to: wireFormat)
                captureLock.lock()
                inputConverter = converter
                captureLock.unlock()
                // About 40 ms of hardware frames at whatever rate the current route runs.
                let tapFrames = AVAudioFrameCount(max(256, Int(hardwareFormat.sampleRate * 0.04)))
                inputNode.installTap(onBus: 0, bufferSize: tapFrames, format: hardwareFormat) { [weak self] buffer, _ in
                    self?.convertCapturedBuffer(buffer)
                }
                inputTapInstalled = true
            }
        }

        newEngine.prepare()
        try newEngine.start()
        newPlayer.play()
    }

    private func teardownEngine() {
        invalidatePlaybackGeneration()
        if inputTapInstalled {
            engine.inputNode.removeTap(onBus: 0)
            inputTapInstalled = false
        }
        captureLock.lock()
        chunker.reset()
        inputConverter = nil
        captureLock.unlock()
        if playerNode.engine != nil {
            playerNode.stop()
        }
        if engine.isRunning {
            engine.stop()
        }
        engine.reset()
        keepAliveSourceNode = nil
        emit(.playing(false))
    }

    private func switchCompanionCategory(recording enabled: Bool) {
        companionInRecordCategory = enabled
        rebuildRecordingCategorySwitch(
            target: AudioSessionConfiguration.resolve(mode: .companion, recordRequested: enabled),
            success: VoiceL10n.string(enabled ? "Companion mic on" : "Companion mic off"),
            failure: VoiceL10n.string("Background mic switch failed")
        ) {
            self.companionInRecordCategory = false
            self.setCaptureWanted(false)
        }
    }

    private func revertProbe() {
        guard activeMode == .companion, !isCaptureWanted() else { return }
        companionInRecordCategory = false
        rebuildEngine(success: VoiceL10n.string("Mic-switch probe reverted to .playback"), failure: VoiceL10n.string("Reverting the mic-switch probe to .playback failed"))
    }

    /// Rebuild for the current policy; on failure run `rollback`, publish the error and report it.
    @discardableResult
    private func rebuildEngine(success: String? = nil, failure: String, rollback: () -> Void = {}) -> Bool {
        do {
            try configureAndStartEngine()
            lastFailure = nil
            publishState(error: nil)
            if let success { emit(.telemetry(success)) }
            return true
        } catch {
            rollback()
            let message = "\(failure): \(error.localizedDescription)"
            lastFailure = message
            publishState(error: message)
            emit(.telemetry(message))
            return false
        }
    }

    /// Rebuild and record the category switch outcome for the probe report.
    private func rebuildRecordingCategorySwitch(
        target: AudioSessionConfiguration, success: String, failure: String, rollback: () -> Void = {}
    ) {
        let fromCategory = AVAudioSession.sharedInstance().category.rawValue
        let switched = rebuildEngine(failure: failure, rollback: rollback)
        let toCategory = switched ? AVAudioSession.sharedInstance().category.rawValue : target.avCategory.rawValue
        recordCategorySwitch(from: fromCategory, to: toCategory, succeeded: switched, error: switched ? nil : lastFailure)
        if switched {
            emit(.telemetry("\(success) (\(fromCategory) -> \(toCategory))"))
        }
    }

    /// Retire the active playback generation and drop pending drain waiters on the engine queue.
    private func invalidatePlaybackGeneration() {
        playbackGeneration &+= 1
        scheduledBufferCount = 0
        guard !drainWaiterIDs.isEmpty else { return }
        emit(.drainWaitersDropped(drainWaiterIDs))
        drainWaiterIDs.removeAll()
    }

    private func completeScheduledBuffer(generation: UInt64) {
        guard generation == playbackGeneration else { return }
        scheduledBufferCount = max(0, scheduledBufferCount - 1)
        guard scheduledBufferCount == 0 else { return }
        let waiters = drainWaiterIDs
        drainWaiterIDs.removeAll()
        emit(.playbackDrained(waiters))
    }

    // MARK: - Capture conversion (input tap thread)

    private func convertCapturedBuffer(_ inputBuffer: AVAudioPCMBuffer) {
        captureLock.lock()
        let active = wantsMicCapture && !captureInterrupted
        let converter = inputConverter
        captureLock.unlock()
        guard active, inputBuffer.frameLength > 0, let converter else { return }

        let ratio = Double(VoiceAudioFormat.sampleRateHz) / inputBuffer.format.sampleRate
        let estimatedFrames = AVAudioFrameCount(ceil(Double(inputBuffer.frameLength) * ratio)) + 32
        guard let converted = AVAudioPCMBuffer(pcmFormat: wireFormat, frameCapacity: max(64, estimatedFrames)) else { return }
        var conversionError: NSError?
        let input = ConverterInput(buffer: inputBuffer)
        let status = converter.convert(to: converted, error: &conversionError) { _, outStatus in
            guard let buffer = input.take() else {
                outStatus.pointee = .noDataNow
                return nil
            }
            outStatus.pointee = .haveData
            return buffer
        }
        guard conversionError == nil, status == .haveData || status == .inputRanDry,
              converted.frameLength > 0, let samples = converted.int16ChannelData?[0] else { return }
        let chunk = Data(bytes: samples, count: Int(converted.frameLength) * VoiceAudioFormat.bytesPerSample)

        queue.async {
            self.captureLock.lock()
            let chunks = (self.wantsMicCapture && !self.captureInterrupted) ? self.chunker.append(chunk) : []
            self.captureLock.unlock()
            for outgoing in chunks {
                self.emit(.captured(outgoing))
            }
        }
    }

    // MARK: - Helpers

    private func isCaptureWanted() -> Bool {
        captureLock.lock()
        defer { captureLock.unlock() }
        return wantsMicCapture
    }

    private func setCaptureWanted(_ wanted: Bool) {
        captureLock.lock()
        wantsMicCapture = wanted
        captureLock.unlock()
    }

    private func setCaptureInterrupted(_ interrupted: Bool) {
        captureLock.lock()
        captureInterrupted = interrupted
        captureLock.unlock()
    }

    private func recordCategorySwitch(from: String, to: String, succeeded: Bool, error: String?, completionID: UInt64? = nil) {
        let record = CategorySwitchRecord(
            monotonicSeconds: ProcessInfo.processInfo.systemUptime,
            appState: Self.applicationStateFromAnyThread(),
            fromCategory: from,
            toCategory: to,
            succeeded: succeeded,
            errorMessage: error
        )
        emit(.categorySwitch(record, completionID: completionID))
    }

    private func publishState(error: String?) {
        let session = AVAudioSession.sharedInstance()
        let running = engine.isRunning
        captureLock.lock()
        let capturing = running && wantsMicCapture && inputTapInstalled && !captureInterrupted
        captureLock.unlock()
        emit(.state(.init(
            isEngineRunning: running,
            isMicCapturing: capturing,
            isInterrupted: recovery.isInterrupted,
            categoryName: session.category.rawValue,
            routeSummary: describeAudioRoute(session.currentRoute),
            counters: recovery.counters,
            error: error
        )))
    }

    /// `UIApplication` is main-thread only; the engine queue never blocks the main thread, so a sync hop is safe.
    private static func applicationStateFromAnyThread() -> String {
        if Thread.isMainThread {
            return MainActor.assumeIsolated { describeApplicationState(UIApplication.shared.applicationState) }
        }
        return DispatchQueue.main.sync {
            MainActor.assumeIsolated { describeApplicationState(UIApplication.shared.applicationState) }
        }
    }
}

/// Hands one captured buffer to the synchronous converter input block exactly once.
private final class ConverterInput: @unchecked Sendable {
    private var buffer: AVAudioPCMBuffer?

    init(buffer: AVAudioPCMBuffer) {
        self.buffer = buffer
    }

    fileprivate func take() -> AVAudioPCMBuffer? {
        defer { buffer = nil }
        return buffer
    }
}

private extension AudioSessionConfiguration {
    var avCategory: AVAudioSession.Category {
        category == .playAndRecord ? .playAndRecord : .playback
    }

    var avMode: AVAudioSession.Mode {
        mode == .voiceChat ? .voiceChat : .spokenAudio
    }

    var avOptions: AVAudioSession.CategoryOptions {
        var result: AVAudioSession.CategoryOptions = []
        if options.contains(.allowBluetoothHFP) { result.insert(.allowBluetoothHFP) }
        if options.contains(.allowBluetoothA2DP) { result.insert(.allowBluetoothA2DP) }
        if options.contains(.defaultToSpeaker) { result.insert(.defaultToSpeaker) }
        if options.contains(.mixWithOthers) { result.insert(.mixWithOthers) }
        if options.contains(.duckOthers) { result.insert(.duckOthers) }
        return result
    }
}

private func mapRouteChange(_ reason: AVAudioSession.RouteChangeReason) -> AudioRouteChange {
    switch reason {
    case .newDeviceAvailable: return .newDeviceAvailable
    case .oldDeviceUnavailable: return .oldDeviceUnavailable
    case .categoryChange: return .categoryChange
    case .override: return .override
    case .wakeFromSleep: return .wakeFromSleep
    case .noSuitableRouteForCategory: return .noSuitableRouteForCategory
    case .routeConfigurationChange: return .routeConfigurationChange
    case .unknown: return .unknown
    @unknown default: return .other(reason.rawValue)
    }
}

private func describeAudioRoute(_ route: AVAudioSessionRouteDescription) -> String {
    let inputs = route.inputs.map { "\($0.portName)(\($0.portType.rawValue))" }.joined(separator: ",")
    let outputs = route.outputs.map { "\($0.portName)(\($0.portType.rawValue))" }.joined(separator: ",")
    return VoiceL10n.string(
        "In: %@ / Out: %@",
        inputs.isEmpty ? VoiceL10n.string("no input") : inputs, outputs.isEmpty ? VoiceL10n.string("no output") : outputs
    )
}

private func describeApplicationState(_ state: UIApplication.State) -> String {
    switch state {
    case .active: return "active"
    case .inactive: return "inactive"
    case .background: return "background"
    @unknown default: return "unknown"
    }
}
#endif
