#if os(iOS)
import SwiftUI
import VoiceAudio
import VoiceCore
import VoiceDiagnostics

/// Main screen: connection header, alerts, draft card, primary mic button, live captions and text input.
public struct ContentView: View {
    @Bindable private var coordinator: VoiceCopilotCoordinator
    @State private var showSettingsSheet = false
    @State private var showSoakSheet = false
    @State private var quickTextInput = ""

    public init(coordinator: VoiceCopilotCoordinator) {
        self.coordinator = coordinator
    }

    public var body: some View {
        NavigationStack {
            VStack(spacing: 14) {
                statusHeader
                if let banner = coordinator.lastBannerMessage {
                    bannerView(banner)
                }
                if let alert = coordinator.terminalOnlyAlert {
                    TerminalOnlyAlertView(event: alert) { coordinator.dismissTerminalOnlyAlert() }
                }
                if let draft = coordinator.pendingDraft {
                    DraftCardView(
                        draft: draft,
                        onCommit: { coordinator.commitPendingDraft() },
                        onCancel: { coordinator.cancelPendingDraft() }
                    )
                }
                primaryControlArea
                transcriptSection
                bottomActionBar
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 10)
            .background(Color(.systemGroupedBackground).ignoresSafeArea())
            .navigationTitle(VoiceL10n.string("VoiceCopilot"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button {
                        showSoakSheet = true
                    } label: {
                        HStack(spacing: 4) {
                            Image(systemName: coordinator.soak.isRunning ? "timer.circle.fill" : "waveform.path.ecg")
                            Text(VoiceL10n.string(coordinator.soak.isRunning ? "Soaking" : "Soak test"))
                                .font(.footnote.weight(.semibold))
                        }
                        .foregroundStyle(coordinator.soak.isRunning ? .orange : .primary)
                    }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        showSettingsSheet = true
                    } label: {
                        Image(systemName: "gearshape")
                    }
                    .accessibilityLabel(VoiceL10n.string("Settings"))
                }
            }
            .sheet(isPresented: $showSettingsSheet) {
                SettingsSheetView(coordinator: coordinator)
            }
            .sheet(isPresented: $showSoakSheet) {
                SoakTestSheetView(coordinator: coordinator)
            }
        }
    }

    // MARK: - Header

    private var statusHeader: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                Circle()
                    .fill(connectionDotColor)
                    .frame(width: 10, height: 10)
                VStack(alignment: .leading, spacing: 2) {
                    Text(coordinator.socket.connectionState.label)
                        .font(.subheadline.weight(.semibold))
                    Text(coordinator.focusedSessionName)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                Spacer()
                Button {
                    coordinator.toggleConnection()
                } label: {
                    let connected = coordinator.socket.connectionState.isConnected
                    Text(VoiceL10n.string(connected ? "Disconnect" : "Connect"))
                        .font(.subheadline.weight(.semibold))
                        .padding(.horizontal, 14)
                        .padding(.vertical, 7)
                        .background(connected ? Color.red.opacity(0.14) : Color.accentColor.opacity(0.16))
                        .foregroundStyle(connected ? Color.red : Color.accentColor)
                        .clipShape(Capsule())
                }
            }
            HStack(spacing: 8) {
                Label(
                    coordinator.selectedMode.displayName,
                    systemImage: coordinator.selectedMode == .handsFree ? "mic.badge.plus" : "music.note"
                )
                .font(.caption.weight(.medium))
                .foregroundStyle(.secondary)
                Spacer()
                Text(VoiceL10n.string(coordinator.audio.isEngineRunning ? "Audio engine running" : "Audio engine idle"))
                    .font(.caption)
                    .foregroundStyle(coordinator.audio.isEngineRunning ? .green : .secondary)
            }
            if let status = coordinator.lastServerStatus {
                // The server reports its effective mode and backend in every status frame.
                Text(VoiceL10n.string("Server mode %@ · backend %@%@", status.mode, status.backend, status.realtimeActive ? VoiceL10n.string(" (realtime online)") : ""))
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            if !coordinator.sessions.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        ForEach(coordinator.sessions) { sessionChip($0) }
                    }
                }
            }
        }
        .padding(12)
        .background(Color(.secondarySystemGroupedBackground))
        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
    }

    private func sessionChip(_ session: SessionSummary) -> some View {
        let isFocused = session.id == coordinator.focusedSessionId
        return HStack(spacing: 5) {
            Text(session.displayName)
                .font(.caption.weight(isFocused ? .semibold : .regular))
                .lineLimit(1)
            Text(session.stateLabel)
                .font(.caption2)
                .foregroundStyle(session.needsAttention ? .orange : .secondary)
            if session.pendingApprovalCount > 0 {
                Label("\(session.pendingApprovalCount)", systemImage: "exclamationmark.circle.fill")
                    .labelStyle(.titleAndIcon)
                    .font(.caption2.weight(.bold))
                    .foregroundStyle(.orange)
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 5)
        .background(isFocused ? Color.accentColor.opacity(0.18) : Color(.tertiarySystemGroupedBackground))
        .overlay(Capsule().strokeBorder(isFocused ? Color.accentColor : Color.clear, lineWidth: 1))
        .clipShape(Capsule())
    }

    private var connectionDotColor: Color {
        switch coordinator.socket.connectionState {
        case .connected: return .green
        case .connecting, .reconnecting: return .orange
        case .failed: return .red
        case .disconnected: return .gray
        }
    }

    private func bannerView(_ text: String) -> some View {
        HStack(spacing: 8) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(.orange)
            Text(text)
                .font(.caption)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(10)
        .background(Color.orange.opacity(0.14))
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
    }

    // MARK: - Primary control

    private var primaryControlArea: some View {
        let isSpeaking = coordinator.isServerSpeaking || coordinator.audio.isPlayingRemoteAudio
        let isMicOn = coordinator.audio.isMicCapturing
        let tint: Color = isSpeaking ? .orange : (isMicOn ? .red : .accentColor)
        let icon = isSpeaking ? "hand.raised.fill" : (isMicOn ? "mic.fill" : "mic")
        let title = VoiceL10n.string(isSpeaking ? "Tap to interrupt" : (isMicOn ? "Tap to close mic" : "Tap to talk"))
        return VStack(spacing: 12) {
            Button {
                coordinator.handlePrimaryMicOrBargeInAction()
            } label: {
                ZStack {
                    Circle()
                        .fill(tint)
                        .frame(width: 158, height: 158)
                        .shadow(color: tint.opacity(0.35), radius: 14, y: 6)
                    VStack(spacing: 8) {
                        Image(systemName: icon)
                            .font(.system(size: 46, weight: .semibold))
                        Text(title)
                            .font(.headline.weight(.bold))
                    }
                    .foregroundStyle(.white)
                }
            }
            .buttonStyle(.plain)
            .accessibilityLabel(title)

            HStack(spacing: 12) {
                Text(coordinator.serverStatusText)
                    .font(.footnote.weight(.medium))
                    .foregroundStyle(.secondary)
                if coordinator.followUpRemainingSeconds > 0 {
                    Text(VoiceL10n.string("Follow-up %llds", Int64(coordinator.followUpRemainingSeconds)))
                        .font(.caption.weight(.semibold))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(Color.blue.opacity(0.15))
                        .foregroundStyle(.blue)
                        .clipShape(Capsule())
                }
            }

            HStack(spacing: 10) {
                Picker(VoiceL10n.string("Mode"), selection: Binding(
                    get: { coordinator.selectedMode },
                    set: { coordinator.switchMode($0) }
                )) {
                    ForEach(VoiceAudioMode.allCases) { Text($0.displayName).tag($0) }
                }
                .pickerStyle(.segmented)
                Button {
                    coordinator.triggerBargeIn(andStartMic: false)
                } label: {
                    Label(VoiceL10n.string("Interrupt"), systemImage: "stop.circle.fill")
                        .font(.subheadline.weight(.semibold))
                        .padding(.horizontal, 12)
                        .padding(.vertical, 7)
                        .background(Color.orange.opacity(0.16))
                        .foregroundStyle(.orange)
                        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
                .disabled(!isSpeaking && !coordinator.socket.connectionState.isConnected)
            }
        }
        .padding(.vertical, 4)
    }

    // MARK: - Live captions

    private var transcriptSection: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(VoiceL10n.string("Live captions"))
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                Text(coordinator.audio.currentRouteSummary)
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 8) {
                        if coordinator.transcripts.isEmpty {
                            Text(VoiceL10n.string("After connecting, tap the button to talk, or use the steering-wheel or headset play key on the lock screen."))
                                .font(.footnote)
                                .foregroundStyle(.secondary)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(.vertical, 8)
                        } else {
                            ForEach(coordinator.transcripts) { item in
                                transcriptRow(item).id(item.id)
                            }
                        }
                    }
                    .padding(10)
                }
                .frame(maxWidth: .infinity, minHeight: 110, maxHeight: .infinity)
                .background(Color(.secondarySystemGroupedBackground))
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                .onChange(of: coordinator.transcripts.count) { _, _ in
                    if let lastID = coordinator.transcripts.last?.id {
                        withAnimation(.easeOut(duration: 0.2)) {
                            proxy.scrollTo(lastID, anchor: .bottom)
                        }
                    }
                }
            }
        }
    }

    private func transcriptRow(_ item: TranscriptItem) -> some View {
        let isUser = item.speaker == .user
        return HStack(alignment: .top, spacing: 8) {
            Text(VoiceL10n.string(isUser ? "Me" : "Copilot"))
                .font(.caption.weight(.bold))
                .foregroundStyle(isUser ? Color.accentColor : Color.green)
                .frame(width: 52, alignment: .leading)
            Text(item.text)
                .font(.subheadline)
                .foregroundStyle(item.isFinal ? .primary : .secondary)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    // MARK: - Text input

    private var bottomActionBar: some View {
        HStack(spacing: 8) {
            // Text goes to the voice front desk; messages to a session still need read-back confirmation.
            TextField(VoiceL10n.string("Ask the copilot (messages need read-back)"), text: $quickTextInput)
                .textFieldStyle(.roundedBorder)
                .submitLabel(.send)
                .onSubmit(submitQuickText)
            Button(action: submitQuickText) {
                Image(systemName: "paperplane.fill")
                    .padding(9)
                    .background(Color.accentColor)
                    .foregroundStyle(.white)
                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
            }
            .disabled(
                quickTextInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                    || !coordinator.socket.connectionState.isConnected
            )
        }
    }

    private func submitQuickText() {
        let text = quickTextInput
        quickTextInput = ""
        coordinator.sendQuickText(text)
    }
}

/// Read-back draft card (routine tier-1 permission, question answer or session message).
private struct DraftCardView: View {
    let draft: DraftCard
    let onCommit: () -> Void
    let onCancel: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Image(systemName: "checkmark.shield.fill")
                    .foregroundStyle(.orange)
                Text(VoiceL10n.string("Confirm read-back · %@", draft.actionTitle))
                    .font(.subheadline.weight(.bold))
                Spacer()
                if !draft.sessionName.isEmpty {
                    Text(draft.sessionName)
                        .font(.caption2.weight(.semibold))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(Color.secondary.opacity(0.15))
                        .foregroundStyle(.secondary)
                        .clipShape(Capsule())
                }
            }
            if draft.canCommit {
                Text(draft.readbackText)
                    .font(.subheadline)
            } else {
                Text(VoiceL10n.string("The server sent no read-back text, so this draft cannot be confirmed here. Ask the copilot to read it back again, or cancel."))
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.red)
            }
            HStack(spacing: 12) {
                Button(role: .cancel, action: onCancel) {
                    Text(VoiceL10n.string("Cancel"))
                        .font(.subheadline.weight(.semibold))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 10)
                        .background(Color(.tertiarySystemGroupedBackground))
                        .foregroundStyle(.primary)
                        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                Button(action: onCommit) {
                    Text(VoiceL10n.string("Approve"))
                        .font(.subheadline.weight(.bold))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 10)
                        .background(draft.canCommit ? Color.green : Color.gray.opacity(0.4))
                        .foregroundStyle(.white)
                        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                .disabled(!draft.canCommit)
            }
        }
        .padding(14)
        .background(Color(.secondarySystemGroupedBackground))
        .overlay(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .strokeBorder(Color.orange.opacity(0.45), lineWidth: 1.5)
        )
        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
    }
}

/// Tier-2 alert (high-risk or subagent permission): neither voice nor phone may approve.
private struct TerminalOnlyAlertView: View {
    let event: ServerEvent
    let onDismiss: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Image(systemName: "octagon.fill")
                Text(VoiceL10n.string("Answer in the terminal · voice cannot approve"))
                    .font(.subheadline.weight(.bold))
                Spacer()
                if !event.sessionName.isEmpty {
                    Text(event.sessionName)
                        .font(.caption2.weight(.semibold))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(Color.white.opacity(0.22))
                        .clipShape(Capsule())
                }
            }
            Text(event.displayText)
                .font(.subheadline)
            if !event.detail.isEmpty && event.detail != event.displayText {
                Text(event.detail)
                    .font(.caption)
                    .opacity(0.9)
            }
            Button(action: onDismiss) {
                Text(VoiceL10n.string("Got it"))
                    .font(.subheadline.weight(.semibold))
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 9)
                    .background(Color.white.opacity(0.22))
                    .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
            }
        }
        .foregroundStyle(.white)
        .padding(14)
        .background(Color.red)
        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
    }
}

/// Settings: workspace address, optional cookie, audio mode, diagnostics and recent events.
private struct SettingsSheetView: View {
    @Bindable var coordinator: VoiceCopilotCoordinator
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Form {
                Section(VoiceL10n.string("Workspace voice address")) {
                    TextField(VoiceEndpointURL.exampleBaseURL, text: $coordinator.endpointURLString)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled(true)
                    if let resolved = VoiceEndpointURL.resolve(from: coordinator.endpointURLString) {
                        VStack(alignment: .leading, spacing: 4) {
                            Text("WebSocket: \(resolved.webSocketURL.absoluteString)")
                                .font(.caption2.monospaced())
                                .foregroundStyle(.secondary)
                            Text(VoiceL10n.string("Origin header: %@", resolved.originHeader))
                                .font(.caption2.monospaced())
                                .foregroundStyle(.secondary)
                        }
                    } else if coordinator.endpointURLString.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        Text(VoiceL10n.string("Not set: enter the workspace address before connecting, for example %@", VoiceEndpointURL.exampleBaseURL))
                            .font(.caption)
                            .foregroundStyle(.orange)
                    } else {
                        Text(VoiceL10n.string("Invalid address; example: %@", VoiceEndpointURL.exampleBaseURL))
                            .font(.caption)
                            .foregroundStyle(.red)
                    }
                }

                Section(VoiceL10n.string("Optional auth cookie (leave empty behind Tailscale Serve)")) {
                    TextField(VoiceL10n.string("Optional: workspace_user=..."), text: $coordinator.optionalCookieHeader)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled(true)
                    Text(VoiceL10n.string("Behind Tailscale Serve the server authenticates by tailnet identity and ignores cookies. Without Serve, copy the whole signed workspace_user=... cookie from a signed-in browser. The value is stored in plain text on this device."))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                Section(VoiceL10n.string("Audio mode")) {
                    Picker(VoiceL10n.string("Mode"), selection: Binding(
                        get: { coordinator.selectedMode },
                        set: { coordinator.switchMode($0) }
                    )) {
                        ForEach(VoiceAudioMode.allCases) { Text($0.displayName).tag($0) }
                    }
                    .pickerStyle(.inline)
                    Text(coordinator.selectedMode.shortDescription)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                Section(VoiceL10n.string("Diagnostics")) {
                    LabeledContent(VoiceL10n.string("Audio category"), value: coordinator.audio.currentCategoryName)
                    LabeledContent(VoiceL10n.string("Route"), value: coordinator.audio.currentRouteSummary)
                    LabeledContent(VoiceL10n.string("Audio frames sent"), value: "\(coordinator.socket.sentAudioFramesCount)")
                    LabeledContent(VoiceL10n.string("Audio frames received"), value: "\(coordinator.socket.receivedAudioFramesCount)")
                    LabeledContent(
                        VoiceL10n.string("Interruptions / route changes / media resets"),
                        value: "\(coordinator.audio.counters.interruptionCount) / \(coordinator.audio.counters.routeChangeCount) / \(coordinator.audio.counters.mediaResetCount)"
                    )
                }

                Section(VoiceL10n.string("Recent events")) {
                    if coordinator.recentEvents.isEmpty {
                        Text(VoiceL10n.string("No events yet"))
                            .foregroundStyle(.secondary)
                    } else {
                        ForEach(coordinator.recentEvents.reversed().prefix(15)) { event in
                            VStack(alignment: .leading, spacing: 2) {
                                Text("[\(event.kind)] \(event.message)")
                                    .font(.caption)
                                Text(event.timestamp.formatted(date: .omitted, time: .standard))
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                            }
                        }
                    }
                }
            }
            .navigationTitle(VoiceL10n.string("Voice copilot settings"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button(VoiceL10n.string("Done")) { dismiss() }
                }
            }
        }
    }
}

/// Lock-screen soak test controls, mic-switch probe and the latest report summary.
private struct SoakTestSheetView: View {
    let coordinator: VoiceCopilotCoordinator
    @Environment(\.dismiss) private var dismiss
    @State private var selectedTargetMinutes = 60

    private var soak: SoakTestController { coordinator.soak }

    var body: some View {
        NavigationStack {
            Form {
                Section(VoiceL10n.string("Lock-screen survival soak")) {
                    Text(soak.statusMessage)
                        .font(.subheadline)
                        .foregroundStyle(soak.isRunning ? .orange : .primary)
                    if soak.isRunning {
                        LabeledContent(VoiceL10n.string("Survived"), value: ElapsedTime.format(soak.elapsedSeconds, style: .units))
                        LabeledContent(VoiceL10n.string("Heartbeats"), value: "\(soak.activeReport?.heartbeatCount ?? 0)")
                        LabeledContent(VoiceL10n.string("Max heartbeat gap"), value: String(format: "%.1fs", soak.activeReport?.maxGapSeconds ?? 0))
                        LabeledContent(VoiceL10n.string("Engine"), value: VoiceL10n.string(coordinator.audio.isEngineRunning ? "running" : "stopped"))
                    } else {
                        Picker(VoiceL10n.string("Duration"), selection: $selectedTargetMinutes) {
                            Text(VoiceL10n.string("5 minutes (quick check)")).tag(5)
                            Text(VoiceL10n.string("30 minutes")).tag(30)
                            Text(VoiceL10n.string("60 minutes (M0-1 gate)")).tag(60)
                        }
                    }
                    Toggle(VoiceL10n.string("Play a soft chime every minute"), isOn: Binding(
                        get: { soak.periodicChimeEnabled },
                        set: { soak.periodicChimeEnabled = $0 }
                    ))
                    if soak.isRunning {
                        Button(role: .destructive) {
                            soak.stopSoak(reason: "manual_stop")
                            coordinator.refreshNowPlaying()
                        } label: {
                            Text(VoiceL10n.string("Stop this soak and write the report"))
                                .frame(maxWidth: .infinity)
                        }
                    } else {
                        Button {
                            soak.startSoak(mode: coordinator.selectedMode, targetSeconds: TimeInterval(selectedTargetMinutes * 60))
                            coordinator.refreshNowPlaying()
                        } label: {
                            Text(VoiceL10n.string("Start a %lld-minute lock-screen soak (%@)", Int64(selectedTargetMinutes), coordinator.selectedMode.displayName))
                                .font(.headline)
                                .frame(maxWidth: .infinity)
                        }
                    }
                }

                Section(VoiceL10n.string("Lock-screen mic-switch probe (.playback -> .playAndRecord)")) {
                    Text(VoiceL10n.string("Checks whether iOS allows companion mode to switch to recording while locked; every result goes into the report."))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Button(VoiceL10n.string("Run the mic-switch probe now")) {
                        soak.runCategorySwitchProbeNow()
                    }
                    Button {
                        soak.scheduleDelayedLockScreenProbe()
                    } label: {
                        if soak.probeCountdownRemaining > 0 {
                            Text(VoiceL10n.string("Probe in %llds (lock the screen)", Int64(soak.probeCountdownRemaining)))
                                .foregroundStyle(.orange)
                        } else {
                            Text(VoiceL10n.string("Run the probe in 15 s (lock the screen right after tapping)"))
                        }
                    }
                    Button(VoiceL10n.string("Play one simulated announcement chime")) {
                        soak.triggerSimulatedChimeNow()
                    }
                }

                if let report = soak.activeReport ?? soak.lastCompletedOrKilledReport {
                    Section(VoiceL10n.string("Latest soak summary (survives restarts)")) {
                        LabeledContent(VoiceL10n.string("Ended"), value: VoiceL10n.string(report.finishedCleanly ? "cleanly" : "running, or terminated by the system"))
                        LabeledContent(
                            VoiceL10n.string("Soak summary|Survived"),
                            value: "\(Int(report.survivedSeconds.rounded()))s (\(ElapsedTime.format(report.survivedSeconds, style: .units)))"
                        )
                        LabeledContent(VoiceL10n.string("Mode"), value: report.audioMode)
                        LabeledContent(
                            VoiceL10n.string("Heartbeats / max gap"),
                            value: "\(report.heartbeatCount) / \(String(format: "%.1fs", report.maxGapSeconds))"
                        )
                        LabeledContent(
                            VoiceL10n.string("Interruptions / resumed / failed"),
                            value: "\(report.interruptionCount) / \(report.interruptionResumeSuccessCount) / \(report.interruptionResumeFailureCount)"
                        )
                        LabeledContent(VoiceL10n.string("Probe records"), value: "\(report.categorySwitchRecords.count)")
                        if let probe = report.categorySwitchRecords.last {
                            Text(VoiceL10n.string("Latest probe: %@ [%@] %@ -> %@%@", VoiceL10n.string(probe.succeeded ? "succeeded" : "failed"), probe.appState, probe.fromCategory, probe.toCategory, probe.errorMessage.map { " (\($0))" } ?? ""))
                                .font(.caption)
                                .foregroundStyle(probe.succeeded ? .green : .red)
                        }
                        Button {
                            soak.copyJSONReportToPasteboard()
                        } label: {
                            Label(VoiceL10n.string("Copy the JSON report"), systemImage: "doc.on.doc")
                                .frame(maxWidth: .infinity)
                        }
                    }
                }
            }
            .navigationTitle(VoiceL10n.string("Lock-screen soak test"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button(VoiceL10n.string("Close")) { dismiss() }
                }
            }
        }
    }
}

extension VoiceCopilotCoordinator {
    /// Info.plist key holding the build-time default workspace address (`VOICE_DEFAULT_SERVER_URL`).
    public static let defaultServerURLInfoKey = "VoiceDefaultServerURL"

    /// Production composition: AVAudioSession owner, URLSession WebSocket, media keys and UserDefaults.
    public static func makeDefault(bundle: Bundle = .main, defaults: UserDefaults = .standard) -> VoiceCopilotCoordinator {
        let audio = AudioSessionManager()
        let defaultURL = (bundle.object(forInfoDictionaryKey: defaultServerURLInfoKey) as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return VoiceCopilotCoordinator(
            audio: audio,
            socket: VoiceWebSocketClient(),
            remoteControl: RemoteControlManager(),
            soak: SoakTestController(audio: audio, store: defaults),
            preferences: defaults,
            defaultEndpointURL: defaultURL
        )
    }
}
#endif
