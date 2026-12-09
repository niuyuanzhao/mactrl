import Foundation
import Testing
import VoiceAudio
import VoiceCore

/// In-memory replacement for UserDefaults.
final class InMemoryStore: VoiceKeyValueStore {
    var values: [String: Any] = [:]

    func string(forKey key: String) -> String? { values[key] as? String }
    func data(forKey key: String) -> Data? { values[key] as? Data }
    func set(_ value: Any?, forKey key: String) { values[key] = value }
    func removeObject(forKey key: String) { values[key] = nil }
}

/// Sleep function whose waiters resume only when the test fires them.
final class ManualSleeper: @unchecked Sendable {
    private struct Waiter {
        let id: UUID
        let duration: Duration
        let continuation: CheckedContinuation<Void, any Error>
    }

    private let lock = NSLock()
    private var waiters: [Waiter] = []
    private var requestedDurations: [Duration] = []

    var sleep: @Sendable (Duration) async throws -> Void {
        { [self] duration in try await self.wait(duration) }
    }

    var pending: [Duration] {
        lock.lock()
        defer { lock.unlock() }
        return waiters.map(\.duration)
    }

    var requested: [Duration] {
        lock.lock()
        defer { lock.unlock() }
        return requestedDurations
    }

    /// Resume the oldest waiter of `duration`; false when none is pending.
    @discardableResult
    func fire(_ duration: Duration) -> Bool {
        lock.lock()
        guard let index = waiters.firstIndex(where: { $0.duration == duration }) else {
            lock.unlock()
            return false
        }
        let waiter = waiters.remove(at: index)
        lock.unlock()
        waiter.continuation.resume()
        return true
    }

    private func wait(_ duration: Duration) async throws {
        let id = UUID()
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, any Error>) in
                lock.lock()
                if Task.isCancelled {
                    lock.unlock()
                    continuation.resume(throwing: CancellationError())
                    return
                }
                waiters.append(Waiter(id: id, duration: duration, continuation: continuation))
                requestedDurations.append(duration)
                lock.unlock()
            }
        } onCancel: {
            lock.lock()
            let index = waiters.firstIndex { $0.id == id }
            let waiter = index.map { waiters.remove(at: $0) }
            lock.unlock()
            waiter?.continuation.resume(throwing: CancellationError())
        }
    }
}

/// Sleep that never completes on its own (cancellation still ends it).
let idleSleep: @Sendable (Duration) async throws -> Void = { _ in try await Task.sleep(for: .seconds(3600)) }

/// Poll a main-actor condition while letting queued work run.
@MainActor
func waitUntil(
    _ description: String = "condition", sourceLocation: SourceLocation = #_sourceLocation,
    _ condition: @MainActor () -> Bool
) async {
    for _ in 0..<2_000 {
        if condition() { return }
        await Task.yield()
        try? await Task.sleep(for: .milliseconds(1))
    }
    Issue.record("Timed out waiting for \(description)", sourceLocation: sourceLocation)
}

/// Let pending main-actor tasks run for a few turns.
@MainActor
func drainMainActor() async {
    for _ in 0..<20 {
        await Task.yield()
        try? await Task.sleep(for: .milliseconds(1))
    }
}

struct FakeSendError: Error, LocalizedError {
    var errorDescription: String? { "fake send failure" }
}

/// Scripted WebSocket attempt.
final class FakeTransport: VoiceSocketTransport, @unchecked Sendable {
    let request: URLRequest
    let events: AsyncStream<VoiceSocketEvent>
    private let continuation: AsyncStream<VoiceSocketEvent>.Continuation
    private let lock = NSLock()
    private var sentFrames: [WebSocketFrame] = []
    private var pingCount = 0
    private var closeCall: (code: Int, reason: String)?
    var failSends = false

    init(request: URLRequest) {
        self.request = request
        (events, continuation) = AsyncStream.makeStream(of: VoiceSocketEvent.self)
    }

    var sent: [WebSocketFrame] {
        lock.lock()
        defer { lock.unlock() }
        return sentFrames
    }

    /// Sent text frames decoded as JSON objects.
    var sentCommands: [[String: String]] {
        sent.compactMap { frame in
            guard case let .text(text) = frame else { return nil }
            return (try? JSONSerialization.jsonObject(with: Data(text.utf8))) as? [String: String]
        }
    }

    var sentTypes: [String] { sentCommands.compactMap { $0["type"] } }

    var pings: Int {
        lock.lock()
        defer { lock.unlock() }
        return pingCount
    }

    var closed: (code: Int, reason: String)? {
        lock.lock()
        defer { lock.unlock() }
        return closeCall
    }

    func emit(_ event: VoiceSocketEvent) {
        continuation.yield(event)
    }

    func send(_ frame: WebSocketFrame, completion: @escaping @Sendable ((any Error)?) -> Void) {
        lock.lock()
        sentFrames.append(frame)
        let fail = failSends
        lock.unlock()
        completion(fail ? FakeSendError() : nil)
    }

    func sendPing(completion: @escaping @Sendable ((any Error)?) -> Void) {
        lock.lock()
        pingCount += 1
        lock.unlock()
        completion(nil)
    }

    func close(code: Int, reason: String) {
        lock.lock()
        closeCall = (code, reason)
        lock.unlock()
        continuation.finish()
    }
}

/// Records every transport the client creates.
@MainActor
final class TransportLog {
    private(set) var transports: [FakeTransport] = []

    var factory: VoiceWebSocketClient.TransportFactory {
        { [self] request in
            let transport = FakeTransport(request: request)
            transports.append(transport)
            return transport
        }
    }

    var last: FakeTransport? { transports.last }
}

/// Recording audio owner.
@MainActor
final class FakeAudio: VoiceAudioControlling {
    var mode: VoiceAudioMode = .handsFree
    var isEngineRunning = false
    var isMicCapturing = false
    var isPlayingRemoteAudio = false
    var isInterrupted = false
    var currentCategoryName = "inactive"
    var currentRouteSummary = "In: none / Out: Speaker(Speaker)"
    var lastAudioError: String?
    var counters = AudioRecoveryCounters()
    var categorySwitchRecords: [CategorySwitchRecord] = []
    var onCapturedPCM16: ((Data) -> Void)?
    var onPlaybackDrained: (() -> Void)?
    var onTelemetryEvent: ((String) -> Void)?
    var onMicCaptureChanged: ((Bool) -> Void)?

    var microphoneGranted = true
    var probeSucceeds = true
    /// When true, `setMicCaptureEnabled` queues the `isMicCapturing` transition until `flushPendingMicCapture()` runs.
    var deferMicCapturePublish = false
    private var pendingMicCaptureStates: [Bool] = []
    private(set) var calls: [String] = []
    private(set) var enqueued: [Data] = []
    private(set) var chimes: [Double] = []
    private var drainWaiters: [() -> Void] = []

    var drainWaiterCount: Int { drainWaiters.count }

    func requestMicrophonePermission() async -> Bool { microphoneGranted }

    func start(mode: VoiceAudioMode?, captureImmediately: Bool, keepAliveSilentStream: Bool) {
        if let mode { self.mode = mode }
        isEngineRunning = true
        calls.append("start(\(mode?.rawValue ?? "nil"),capture=\(captureImmediately),keepAlive=\(keepAliveSilentStream))")
    }

    func stopAll() {
        isEngineRunning = false
        let wasCapturing = isMicCapturing
        isMicCapturing = false
        pendingMicCaptureStates.removeAll()
        calls.append("stopAll")
        if wasCapturing { onMicCaptureChanged?(false) }
    }

    func setMode(_ mode: VoiceAudioMode) {
        self.mode = mode
        calls.append("setMode(\(mode.rawValue))")
    }

    func setMicCaptureEnabled(_ enabled: Bool) {
        calls.append("mic(\(enabled))")
        if deferMicCapturePublish {
            pendingMicCaptureStates.append(enabled)
            return
        }
        let wasCapturing = isMicCapturing
        isMicCapturing = enabled
        if wasCapturing != enabled {
            onMicCaptureChanged?(enabled)
        }
    }

    /// Deliver any queued `setMicCaptureEnabled` transitions (simulating `AudioEngineDriver` -> `DispatchQueue.main.async`).
    func flushPendingMicCapture() {
        let states = pendingMicCaptureStates
        pendingMicCaptureStates.removeAll()
        for enabled in states {
            let wasCapturing = isMicCapturing
            isMicCapturing = enabled
            if wasCapturing != enabled {
                onMicCaptureChanged?(enabled)
            }
        }
    }

    func probePlaybackToPlayAndRecordSwitch(
        revertToPlaybackAfterSeconds delay: TimeInterval, completion: ((CategorySwitchRecord) -> Void)?
    ) {
        calls.append("probe(\(delay))")
        let record = CategorySwitchRecord(
            monotonicSeconds: 1, appState: "background", fromCategory: "AVAudioSessionCategoryPlayback",
            toCategory: "AVAudioSessionCategoryPlayAndRecord", succeeded: probeSucceeds,
            errorMessage: probeSucceeds ? nil : "denied"
        )
        categorySwitchRecords.append(record)
        completion?(record)
    }

    func enqueuePCM16Playback(_ pcm: Data) {
        enqueued.append(pcm)
        isPlayingRemoteAudio = true
    }

    func clearPlayback() {
        calls.append("clearPlayback")
        isPlayingRemoteAudio = false
        drainWaiters.removeAll()
    }

    func notifyWhenPlaybackDrained(_ block: @escaping () -> Void) {
        if isPlayingRemoteAudio {
            drainWaiters.append(block)
        } else {
            block()
        }
    }

    func playSoftChime(frequency: Double, durationSeconds: Double, amplitude: Float) {
        chimes.append(frequency)
    }

    func telemetrySnapshot() -> AudioTelemetrySnapshot {
        AudioTelemetrySnapshot(engineRunning: isEngineRunning, category: currentCategoryName, route: currentRouteSummary, counters: counters)
    }

    func currentAppState() -> String { "background" }

    /// Simulate the hardware finishing every scheduled buffer.
    func finishPlayback() {
        isPlayingRemoteAudio = false
        onPlaybackDrained?()
        let waiters = drainWaiters
        drainWaiters.removeAll()
        waiters.forEach { $0() }
    }
}
