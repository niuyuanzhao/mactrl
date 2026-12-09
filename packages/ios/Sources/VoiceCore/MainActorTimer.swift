import Foundation

/// Injectable sleep used by every timer in the app; tests substitute a manually fired clock.
public typealias VoiceSleep = @Sendable (Duration) async throws -> Void

/// Production sleep backed by the continuous clock.
public let systemVoiceSleep: VoiceSleep = { try await Task.sleep(for: $0) }

/// Run `tick` on the main actor after every `interval` until it returns false, the task is cancelled
/// or `sleep` throws. A one-shot delay is a tick that returns false.
@MainActor
@discardableResult
public func scheduleOnMainActor(every interval: Duration, sleep: @escaping VoiceSleep, tick: @escaping @MainActor () -> Bool) -> Task<Void, Never> {
    Task { @MainActor in
        while !Task.isCancelled {
            do {
                try await sleep(interval)
            } catch {
                return
            }
            guard !Task.isCancelled, tick() else { return }
        }
    }
}
