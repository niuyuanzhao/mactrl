import Foundation
import VoiceAudio
import VoiceCore
import VoiceDiagnostics
#if canImport(Observation)
import Observation
#endif

/// Coordinates the audio owner, the `/ws/voice` client, remote media keys and the soak test.
@MainActor
@Observable
public final class VoiceCopilotCoordinator {
    public static let eventLogCapacity = 100
    public static let nowPlayingRefreshSeconds: TimeInterval = 5

    public let audio: any VoiceAudioControlling
    public let socket: VoiceWebSocketClient
    public let remoteControl: RemoteControlManager
    public let soak: SoakTestController

    // MARK: - Settings (persisted)

    public var endpointURLString: String {
        didSet { preferences.set(endpointURLString, forKey: VoicePreferenceKey.endpointURL) }
    }

    /// Stored in plain text in app preferences. Requests through Tailscale Serve are authenticated by tailnet identity.
    public var optionalCookieHeader: String {
        didSet { preferences.set(optionalCookieHeader, forKey: VoicePreferenceKey.optionalCookie) }
    }

    public var selectedMode: VoiceAudioMode {
        didSet { preferences.set(selectedMode.rawValue, forKey: VoicePreferenceKey.audioMode) }
    }

    // MARK: - Session state

    public private(set) var sessions: [SessionSummary] = []
    /// Server `focused_sid`: session of the latest event that carried a sid.
    public private(set) var focusedSessionId: String?
    public private(set) var focusedSessionName = VoiceL10n.string("Not connected")
    /// Taken only from this connection's `state.active_draft`; `draft` broadcasts only trigger a refresh.
    public private(set) var pendingDraft: DraftCard?
    /// Latest tier-2 event: voice cannot approve it, the user must answer in the terminal.
    public private(set) var terminalOnlyAlert: ServerEvent?
    public private(set) var transcriptLog = TranscriptLog()
    public private(set) var recentEvents: [VoiceEvent] = []
    public private(set) var serverStatusText = VoiceL10n.string("Standing by")
    public private(set) var lastServerStatus: ServerStatus?
    public private(set) var isServerSpeaking = false
    public private(set) var followUpRemainingSeconds = 0
    public private(set) var lastBannerMessage: String?

    public var transcripts: [TranscriptItem] { transcriptLog.items }

    public var isEndpointConfigured: Bool {
        VoiceEndpointURL.resolve(from: endpointURLString) != nil
    }

    private enum FollowUpState: Equatable {
        case none
        case awaitingDrain
        case open(deadline: Date)
    }

    @ObservationIgnored private let preferences: any VoiceKeyValueStore
    @ObservationIgnored private let sleep: VoiceSleep
    @ObservationIgnored private let now: @MainActor () -> Date
    @ObservationIgnored private var followUpState: FollowUpState = .none
    @ObservationIgnored private var followUpTask: Task<Void, Never>?
    /// Monotonic generation fencing both drain waiters and the active deadline task.
    @ObservationIgnored private var followUpGeneration: UInt64 = 0
    @ObservationIgnored private var nowPlayingRefreshTask: Task<Void, Never>?
    /// Explicit capture intent independent of `AudioSessionManager`'s async engine-queue publish latency.
    @ObservationIgnored private var micCaptureWanted = false
    /// Guards against double-sending `.micStart` on the current WebSocket connection.
    @ObservationIgnored private var micStartSentForCurrentConnection = false
    /// Monotonic token retiring in-flight `startMic()` permission tasks when cancelled by `stopMic()`/`disconnect()`.
    @ObservationIgnored private var micRequestToken: UInt64 = 0

    public init(
        audio: any VoiceAudioControlling,
        socket: VoiceWebSocketClient,
        remoteControl: RemoteControlManager,
        soak: SoakTestController,
        preferences: any VoiceKeyValueStore,
        defaultEndpointURL: String = "",
        sleep: @escaping VoiceSleep = systemVoiceSleep,
        now: @escaping @MainActor () -> Date = { Date() }
    ) {
        self.audio = audio
        self.socket = socket
        self.remoteControl = remoteControl
        self.soak = soak
        self.preferences = preferences
        self.sleep = sleep
        self.now = now
        let savedURL = preferences.string(forKey: VoicePreferenceKey.endpointURL) ?? ""
        endpointURLString = savedURL.isEmpty ? defaultEndpointURL : savedURL
        optionalCookieHeader = preferences.string(forKey: VoicePreferenceKey.optionalCookie) ?? ""
        selectedMode = preferences.string(forKey: VoicePreferenceKey.audioMode).flatMap(VoiceAudioMode.init(rawValue:)) ?? .handsFree
        wireCallbacks()
        #if os(iOS)
        remoteControl.install { [weak self] intent in self?.handleRemoteIntent(intent) }
        #endif
        nowPlayingRefreshTask = scheduleOnMainActor(every: .seconds(Self.nowPlayingRefreshSeconds), sleep: sleep) { [weak self] in
            self?.refreshNowPlaying()
            return self != nil
        }
    }

    // MARK: - Connection

    public func toggleConnection() {
        switch socket.connectionState {
        case .connected, .connecting, .reconnecting: disconnect()
        case .disconnected, .failed: connect()
        }
    }

    /// Start the background audio engine (silent keep-alive) and connect.
    public func connect() {
        guard isEndpointConfigured else {
            lastBannerMessage = endpointURLString.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                ? VoiceL10n.string("No workspace address yet: open settings and enter something like %@.", VoiceEndpointURL.exampleBaseURL)
                : VoiceL10n.string("The workspace address is invalid: change it in settings to something like %@.", VoiceEndpointURL.exampleBaseURL)
            return
        }
        Task {
            if !(await audio.requestMicrophonePermission()) {
                lastBannerMessage = VoiceL10n.string("Microphone access was not granted; enable it in Settings. Playback and text still work.")
            }
            audio.start(mode: selectedMode, captureImmediately: false, keepAliveSilentStream: true)
            socket.connect(rawBaseURL: endpointURLString, mode: selectedMode, optionalCookie: optionalCookieHeader)
            refreshNowPlaying()
        }
    }

    public func disconnect() {
        cancelFollowUpWindow()
        micRequestToken &+= 1
        micCaptureWanted = false
        micStartSentForCurrentConnection = false
        audio.setMicCaptureEnabled(false)
        audio.clearPlayback()
        socket.disconnect()
        if !soak.isRunning {
            audio.stopAll()
        }
        isServerSpeaking = false
        transcriptLog.sealOpenItems()
        serverStatusText = VoiceL10n.string("Disconnected")
        refreshNowPlaying()
    }

    // MARK: - Mic and barge-in

    /// Primary button: barge in (and open the mic) while speaking; otherwise toggle the mic.
    public func handlePrimaryMicOrBargeInAction() {
        if isServerSpeaking || audio.isPlayingRemoteAudio {
            triggerBargeIn(andStartMic: true)
            return
        }
        toggleMic()
    }

    public func toggleMic() {
        if micCaptureWanted || audio.isMicCapturing {
            stopMic()
        } else {
            startMic()
        }
    }

    public func startMic() {
        cancelFollowUpWindow()
        micRequestToken &+= 1
        let requestToken = micRequestToken
        Task {
            guard await audio.requestMicrophonePermission() else {
                lastBannerMessage = VoiceL10n.string("Cannot open the mic: microphone access is denied. Allow VoiceCopilot in Settings > Privacy > Microphone.")
                return
            }
            guard self.micRequestToken == requestToken else { return }
            let state = socket.connectionState
            if !state.isConnected && !state.isConnectingOrReconnecting {
                guard isEndpointConfigured else {
                    lastBannerMessage = VoiceL10n.string("No workspace address yet: open settings and enter one before using the mic.")
                    return
                }
                socket.connect(rawBaseURL: endpointURLString, mode: selectedMode, optionalCookie: optionalCookieHeader)
            }
            micCaptureWanted = true
            audio.setMicCaptureEnabled(true)
            sendMicStartIfConnectedAndNeeded()
            serverStatusText = VoiceL10n.string("Listening...")
            refreshNowPlaying()
        }
    }

    public func stopMic() {
        cancelFollowUpWindow()
        micRequestToken &+= 1
        micCaptureWanted = false
        micStartSentForCurrentConnection = false
        audio.setMicCaptureEnabled(false)
        socket.send(.micStop)
        serverStatusText = VoiceL10n.string("Thinking...")
        refreshNowPlaying()
    }

    /// Map a media-key intent to the matching action and log it.
    public func handleRemoteIntent(_ intent: RemoteCommandIntent) {
        appendEvent(VoiceEvent(kind: "remote", message: intent.logText))
        soak.recordExternalNote(intent.logText)
        switch intent {
        case .toggleMic: toggleMic()
        case .startMic: if !micCaptureWanted && !audio.isMicCapturing { startMic() }
        case .pause:
            if micCaptureWanted || audio.isMicCapturing {
                stopMic()
            } else if isServerSpeaking || audio.isPlayingRemoteAudio {
                triggerBargeIn(andStartMic: false)
            }
        case .bargeIn: triggerBargeIn(andStartMic: false)
        }
    }

    /// Clear queued playback immediately and send `barge_in`.
    public func triggerBargeIn(andStartMic: Bool = false) {
        cancelFollowUpWindow()
        audio.clearPlayback()
        isServerSpeaking = false
        socket.send(.bargeIn)
        appendEvent(VoiceEvent(kind: "barge_in", message: VoiceL10n.string("Interrupted the current announcement")))
        if andStartMic {
            startMic()
        } else {
            refreshNowPlaying()
        }
    }

    public func switchMode(_ newMode: VoiceAudioMode) {
        selectedMode = newMode
        audio.setMode(newMode)
        if socket.connectionState.isConnected {
            socket.send(.setMode(newMode))
        }
        refreshNowPlaying()
    }

    /// Text goes to the voice front desk; the server echoes it as a user transcript line.
    public func sendQuickText(_ text: String) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        socket.send(.text(trimmed))
    }

    // MARK: - Drafts and alerts

    public enum DraftResolution { case commit, cancel }

    /// Resolve a pending draft; confirmation requires the server's read-back text.
    public func resolvePendingDraft(_ resolution: DraftResolution) {
        guard let draft = pendingDraft else { return }
        let kind: String
        let message: String
        switch resolution {
        case .commit:
            guard draft.canCommit else {
                lastBannerMessage = VoiceL10n.string("This draft has no server read-back text and cannot be confirmed; ask the copilot to read it back again.")
                return
            }
            socket.send(.commitDraft(id: draft.id))
            kind = "commit_draft"
            message = VoiceL10n.string("Confirmed: %@ (%@)", draft.actionTitle, draft.sessionName)
        case .cancel:
            socket.send(.cancelDraft(id: draft.id))
            kind = "cancel_draft"
            message = VoiceL10n.string("Cancelled: %@ (%@)", draft.actionTitle, draft.sessionName)
        }
        appendEvent(VoiceEvent(kind: kind, sessionId: draft.sessionId, message: message))
        pendingDraft = nil
        refreshNowPlaying()
    }

    public func dismissTerminalOnlyAlert() {
        terminalOnlyAlert = nil
        refreshNowPlaying()
    }

    // MARK: - Server messages

    public func handleServerMessage(_ message: VoiceServerMessage) {
        switch message {
        case let .state(snapshot):
            sessions = snapshot.sessions
            focusedSessionId = snapshot.focusedSid.isEmpty ? nil : snapshot.focusedSid
            refreshFocusedSessionName()
            pendingDraft = snapshot.activeDraft
            refreshNowPlaying()
        case let .event(event):
            appendEvent(VoiceEvent(kind: event.kind, sessionId: event.sid.isEmpty ? nil : event.sid, message: event.displayText))
            // Same rule as the server: an event with a sid moves the focus to its session.
            if !event.sid.isEmpty {
                focusedSessionId = event.sid
                refreshFocusedSessionName(fallback: event.sessionName)
            }
            if event.isTerminalOnly {
                terminalOnlyAlert = event
            }
            refreshNowPlaying()
        case .audioStart:
            cancelFollowUpWindow()
            isServerSpeaking = true
            refreshNowPlaying()
        case let .audioEnd(interrupted, followUpSeconds):
            // `audio_end` follows the last chunk while local buffers are still playing; opening the mic now
            // would make the server clear the unplayed reply, so wait for playback to drain.
            if !interrupted && followUpSeconds > 0 {
                armFollowUpAfterPlayback(seconds: followUpSeconds)
            }
            refreshNowPlaying()
        case .clearAudio:
            audio.clearPlayback()
            isServerSpeaking = false
            // Retire only a window still waiting for drain; an open window's own mic_start also yields clear_audio.
            if followUpState == .awaitingDrain {
                cancelFollowUpWindow()
            }
            refreshNowPlaying()
        case let .transcript(speaker, text):
            transcriptLog.apply(speaker: speaker, text: text, isFinal: true)
        case let .transcriptDelta(speaker, delta):
            transcriptLog.apply(speaker: speaker, text: delta, isFinal: false)
        case let .draftChanged(card, reason):
            // Draft frames are broadcast without a client key; the real draft comes from this client's state.
            if let card {
                appendEvent(VoiceEvent(kind: "draft", sessionId: card.sessionId, message: VoiceL10n.string("Server staged a draft: %@ (%@)", card.actionTitle, card.sessionName)))
            } else {
                appendEvent(VoiceEvent(kind: "draft", message: VoiceL10n.string("Draft ended: %@", Self.draftReasonLabel(reason))))
            }
            socket.send(.requestState)
        case let .status(status):
            lastServerStatus = status
            serverStatusText = status.displayText
            refreshNowPlaying()
        case let .actionResult(result):
            appendEvent(VoiceEvent(kind: "action_result", message: result.displayText))
            if !result.ok {
                lastBannerMessage = result.displayText
            }
        case let .approvalDismissed(ids, reason):
            appendEvent(VoiceEvent(
                kind: "approval_dismissed",
                message: VoiceL10n.string("Approval closed (%@): %@", Self.dismissReasonLabel(reason), ids.joined(separator: ", "))
            ))
            socket.send(.requestState)
        case .serverPing, .pong:
            // The server keepalive needs no reply; the client heartbeat runs separately.
            break
        case let .error(text):
            lastBannerMessage = text
            transcriptLog.sealOpenItems()
            appendEvent(VoiceEvent(kind: "error", message: text))
        case let .unknown(type, _):
            appendEvent(VoiceEvent(kind: "unknown", message: VoiceL10n.string("Unrecognized message type: %@", type)))
        }
    }

    // MARK: - Now Playing

    public func refreshNowPlaying() {
        let connectedSeconds: TimeInterval? = socket.connectionState.isConnected
            ? socket.connectedSince.map { now().timeIntervalSince($0) } ?? 0
            : nil
        let soakLabel: String? = soak.isRunning
            ? "\(ElapsedTime.format(soak.elapsedSeconds, style: .units)) / \(Int(soak.targetDurationSeconds / 60)) min"
            : nil
        remoteControl.updateNowPlaying(.make(
            focusedSessionName: focusedSessionName,
            pendingDraft: pendingDraft,
            terminalOnlyHeadline: terminalOnlyAlert?.displayText,
            isMicCapturing: audio.isMicCapturing,
            isSpeaking: isServerSpeaking || audio.isPlayingRemoteAudio,
            connectedSeconds: connectedSeconds,
            soakElapsedSeconds: soak.isRunning ? soak.elapsedSeconds : nil,
            soakStatusLabel: soakLabel
        ))
    }

    // MARK: - Internals

    private func wireCallbacks() {
        audio.onCapturedPCM16 = { [weak self] chunk in
            self?.socket.sendPCM16Audio(chunk)
        }
        audio.onTelemetryEvent = { [weak self] text in
            guard let self else { return }
            self.appendEvent(VoiceEvent(kind: "audio", message: text))
            self.soak.recordExternalNote(text)
            self.refreshNowPlaying()
        }
        audio.onPlaybackDrained = { [weak self] in
            self?.isServerSpeaking = false
            self?.refreshNowPlaying()
        }
        audio.onMicCaptureChanged = { [weak self] capturing in
            guard let self else { return }
            if capturing {
                self.sendMicStartIfConnectedAndNeeded()
            } else if !self.micCaptureWanted {
                self.micStartSentForCurrentConnection = false
            }
            self.refreshNowPlaying()
        }
        socket.onBinaryAudio = { [weak self] data in
            guard let self else { return }
            self.audio.enqueuePCM16Playback(data)
            self.isServerSpeaking = true
        }
        socket.onConnected = { [weak self] in
            guard let self else { return }
            self.lastBannerMessage = nil
            self.micStartSentForCurrentConnection = false
            self.appendEvent(VoiceEvent(kind: "ws", message: VoiceL10n.string("Connected to /ws/voice (Origin: %@)", self.socket.lastOriginHeader)))
            if self.micCaptureWanted || self.audio.isMicCapturing {
                self.sendMicStartIfConnectedAndNeeded()
                self.serverStatusText = VoiceL10n.string("Listening...")
            } else {
                self.serverStatusText = VoiceL10n.string("Connected to workspace")
            }
            self.refreshNowPlaying()
        }
        socket.onDisconnected = { [weak self] reason in
            guard let self else { return }
            self.cancelFollowUpWindow()
            self.micStartSentForCurrentConnection = false
            self.isServerSpeaking = false
            self.transcriptLog.sealOpenItems()
            if let reason, !reason.isEmpty {
                self.appendEvent(VoiceEvent(kind: "ws", message: VoiceL10n.string("Connection lost: %@", reason)))
            }
            self.refreshNowPlaying()
        }
        socket.onMessage = { [weak self] message in
            self?.handleServerMessage(message)
        }
    }

    private func sendMicStartIfConnectedAndNeeded() {
        guard socket.connectionState.isConnected, !micStartSentForCurrentConnection else { return }
        guard micCaptureWanted || audio.isMicCapturing else { return }
        micStartSentForCurrentConnection = true
        socket.send(.micStart)
    }

    private func refreshFocusedSessionName(fallback: String = "") {
        if let focusedSessionId, let session = sessions.first(where: { $0.id == focusedSessionId }) {
            focusedSessionName = VoiceL10n.string("Focus: %@", session.displayName)
        } else if !fallback.isEmpty {
            focusedSessionName = VoiceL10n.string("Focus: %@", fallback)
        } else if sessions.isEmpty {
            focusedSessionName = VoiceL10n.string("No active sessions")
        } else {
            focusedSessionName = VoiceL10n.string("%lld active sessions", Int64(sessions.count))
        }
    }

    private static func draftReasonLabel(_ reason: String?) -> String {
        switch reason {
        case "expired": return VoiceL10n.string("expired")
        case "cancelled": return VoiceL10n.string("cancelled")
        case "sent": return VoiceL10n.string("submitted")
        case "failed": return VoiceL10n.string("submission failed")
        case let other?: return other
        case nil: return VoiceL10n.string("no reason given")
        }
    }

    private static func dismissReasonLabel(_ reason: String) -> String {
        switch reason {
        case "answered_in_terminal": return VoiceL10n.string("answered in terminal")
        case "timeout": return VoiceL10n.string("timed out, left to the terminal")
        case "tier1_allow": return VoiceL10n.string("approved")
        case "tier1_deny": return VoiceL10n.string("denied")
        case "ask_user_answer": return VoiceL10n.string("answer submitted")
        default: return reason
        }
    }

    private func armFollowUpAfterPlayback(seconds: Double) {
        cancelFollowUpWindow()
        followUpState = .awaitingDrain
        let generation = followUpGeneration
        audio.notifyWhenPlaybackDrained { [weak self] in
            guard let self, self.followUpGeneration == generation, self.followUpState == .awaitingDrain else { return }
            self.startFollowUpWindow(seconds: seconds)
        }
    }

    private func startFollowUpWindow(seconds: Double) {
        cancelFollowUpWindow()
        // Only hands-free mode (or an already open mic) takes the follow-up; companion mode never grabs the mic.
        guard selectedMode == .handsFree || micCaptureWanted || audio.isMicCapturing else { return }
        micCaptureWanted = true
        audio.setMicCaptureEnabled(true)
        if socket.connectionState.isConnected {
            micStartSentForCurrentConnection = true
            socket.send(.micStart)
        }
        let durationSeconds = max(0, seconds)
        let deadline = now().addingTimeInterval(durationSeconds)
        let generation = followUpGeneration
        followUpState = .open(deadline: deadline)
        let displayTotal = max(2, Int(durationSeconds.rounded()))
        followUpRemainingSeconds = displayTotal
        serverStatusText = VoiceL10n.string("Follow-up window (%llds)...", Int64(displayTotal))
        followUpTask = Task { @MainActor [weak self] in
            var remainingExact = durationSeconds
            while let self, !Task.isCancelled, self.followUpGeneration == generation,
                  case let .open(activeDeadline) = self.followUpState {
                let remaining = min(remainingExact, max(0, activeDeadline.timeIntervalSince(self.now())))
                if remaining <= 0 { self.cancelFollowUpWindow(expiring: generation); return }
                let step = min(1.0, remaining)
                let dur: Duration = step == 1.0 ? .seconds(1) : .milliseconds(max(1, Int64((step * 1000).rounded())))
                if (try? await self.sleep(dur)) == nil { return }
                guard !Task.isCancelled, self.followUpGeneration == generation,
                      case let .open(latestDeadline) = self.followUpState else { return }
                remainingExact = max(0, remainingExact - step)
                let after = min(remainingExact, max(0, latestDeadline.timeIntervalSince(self.now())))
                if after <= 0 { self.cancelFollowUpWindow(expiring: generation); return }
                self.followUpRemainingSeconds = min(max(0, self.followUpRemainingSeconds - 1), max(1, Int(after.rounded(.up))))
            }
        }
    }

    private func cancelFollowUpWindow(expiring generation: UInt64? = nil) {
        if let generation {
            guard followUpGeneration == generation, case .open = followUpState else { return }
        }
        followUpGeneration &+= 1
        followUpState = .none
        followUpTask?.cancel()
        followUpTask = nil
        followUpRemainingSeconds = 0
        // Expiry closes the mic unless the user kept talking over a reply.
        guard generation != nil, (micCaptureWanted || audio.isMicCapturing), !isServerSpeaking else { return }
        micCaptureWanted = false
        micStartSentForCurrentConnection = false
        audio.setMicCaptureEnabled(false)
        socket.send(.micStop)
        serverStatusText = VoiceL10n.string("Standing by")
        refreshNowPlaying()
    }

    private func appendEvent(_ event: VoiceEvent) {
        recentEvents.appendBounded(event, capacity: Self.eventLogCapacity)
    }
}
