import Foundation
import Testing
import VoiceAudio
import VoiceCore
import VoiceDiagnostics
@testable import VoiceUI

@MainActor
@Suite(.timeLimit(.minutes(1)))
struct CoordinatorTests {
    @MainActor
    private struct Harness {
        let coordinator: VoiceCopilotCoordinator
        let audio: FakeAudio
        let log: TransportLog
        let sleeper: ManualSleeper
        let remote: RemoteControlManager

        var transport: FakeTransport { log.transports.last! }

        func emit(_ json: String) {
            transport.emit(.frame(.text(json)))
        }
    }

    private func makeHarness(store: InMemoryStore = InMemoryStore(), defaultURL: String = "https://host.example:8850") -> Harness {
        let audio = FakeAudio()
        let log = TransportLog()
        let sleeper = ManualSleeper()
        let remote = RemoteControlManager()
        let socket = VoiceWebSocketClient(makeTransport: log.factory, sleep: idleSleep, now: { Date(timeIntervalSince1970: 0) })
        let soak = SoakTestController(audio: audio, store: InMemoryStore(), sleep: idleSleep, copyToPasteboard: { _ in true })
        let coordinator = VoiceCopilotCoordinator(
            audio: audio, socket: socket, remoteControl: remote, soak: soak, preferences: store,
            defaultEndpointURL: defaultURL, sleep: sleeper.sleep, now: { Date(timeIntervalSince1970: 65) }
        )
        return Harness(coordinator: coordinator, audio: audio, log: log, sleeper: sleeper, remote: remote)
    }

    private func connected(_ harness: Harness) async {
        harness.coordinator.connect()
        await waitUntil("transport") { !harness.log.transports.isEmpty }
        harness.transport.emit(.opened)
        await waitUntil("connected") { harness.coordinator.socket.connectionState.isConnected }
    }

    @Test
    func settingsPersistAndEmptyAddressFallsBackToBuildDefault() {
        let store = InMemoryStore()
        store.set("", forKey: VoicePreferenceKey.endpointURL)
        store.set("companion", forKey: VoicePreferenceKey.audioMode)
        store.set("workspace_user=abc", forKey: VoicePreferenceKey.optionalCookie)
        let harness = makeHarness(store: store, defaultURL: "https://default.example:8850")
        #expect(harness.coordinator.endpointURLString == "https://default.example:8850")
        #expect(harness.coordinator.selectedMode == .companion)
        #expect(harness.coordinator.optionalCookieHeader == "workspace_user=abc")

        harness.coordinator.endpointURLString = "https://saved.example:8850"
        harness.coordinator.switchMode(.handsFree)
        harness.coordinator.optionalCookieHeader = ""
        #expect(store.string(forKey: VoicePreferenceKey.endpointURL) == "https://saved.example:8850")
        #expect(store.string(forKey: VoicePreferenceKey.audioMode) == "hands_free")
        #expect(store.string(forKey: VoicePreferenceKey.optionalCookie) == "")
        #expect(harness.audio.calls == ["setMode(hands_free)"])

        let reloaded = makeHarness(store: store, defaultURL: "https://default.example:8850")
        #expect(reloaded.coordinator.endpointURLString == "https://saved.example:8850")
        store.set("bogus", forKey: VoicePreferenceKey.audioMode)
        #expect(makeHarness(store: store).coordinator.selectedMode == .handsFree)
    }

    @Test
    func connectRequiresAValidAddress() async {
        let harness = makeHarness(defaultURL: "")
        harness.coordinator.connect()
        #expect(harness.coordinator.lastBannerMessage?.hasPrefix("No workspace address yet") == true)
        harness.coordinator.endpointURLString = "ftp://host.example"
        harness.coordinator.connect()
        #expect(harness.coordinator.lastBannerMessage?.hasPrefix("The workspace address is invalid") == true)
        await drainMainActor()
        #expect(harness.log.transports.isEmpty)
        #expect(harness.audio.calls.isEmpty)
    }

    @Test
    func connectStartsKeepAliveAudioThenSocketAndReportsDeniedMicrophone() async {
        let harness = makeHarness()
        harness.audio.microphoneGranted = false
        await connected(harness)
        #expect(harness.audio.calls == ["start(hands_free,capture=false,keepAlive=true)"])
        #expect(harness.transport.sentCommands.first == ["type": "hello", "client": "ios-voice-copilot", "mode": "handsfree"])
        #expect(harness.coordinator.serverStatusText == "Connected to workspace")
        #expect(harness.coordinator.lastBannerMessage == nil)
        #expect(harness.coordinator.recentEvents.last?.kind == "ws")
        #expect(harness.remote.nowPlaying?.subtitle == "Standing by · connected 01:05")
    }

    @Test
    func stateEventsAndResultsDriveTheScreen() async throws {
        let harness = makeHarness()
        await connected(harness)
        harness.emit("""
        {"type":"state","state":{"focused_sid":"s1","active_clients":1,
         "sessions":[{"sid":"s1","name":"alpha","state":"waiting_approval","pending_approvals":[{"approval_id":"a1"}]}],
         "active_draft":{"draft_id":"d1","action_kind":"tier1_allow","sid":"s1","session_name":"alpha",
                         "readback_text":"Approve git status?","status":"pending"}}}
        """)
        await waitUntil("state applied") { harness.coordinator.pendingDraft != nil }
        #expect(harness.coordinator.sessions.map(\.id) == ["s1"])
        #expect(harness.coordinator.focusedSessionName == "Focus: alpha")
        #expect(harness.remote.nowPlaying?.title == "[Confirm] Approve routine permission · alpha")

        harness.emit(#"{"type":"event","event":{"kind":"permission_tier2","tier":2,"sid":"s2","session_name":"beta","headline":"Force push needs the terminal"}}"#)
        await waitUntil("alert") { harness.coordinator.terminalOnlyAlert != nil }
        #expect(harness.coordinator.focusedSessionId == "s2")
        #expect(harness.coordinator.focusedSessionName == "Focus: beta")

        harness.emit(#"{"type":"draft","draft":null,"reason":"expired"}"#)
        harness.emit(#"{"type":"approval_dismissed","approval_ids":["a1"],"reason":"answered_in_terminal"}"#)
        await waitUntil("state requests") { harness.transport.sentTypes.filter { $0 == "request_state" }.count == 2 }
        #expect(harness.coordinator.recentEvents.contains { $0.message == "Draft ended: expired" })
        #expect(harness.coordinator.recentEvents.contains { $0.message == "Approval closed (answered in terminal): a1" })

        harness.emit(#"{"type":"action_result","result":{"ok":false,"error":"draft expired"}}"#)
        await waitUntil("banner") { harness.coordinator.lastBannerMessage == "Not executed: draft expired" }
        harness.emit(#"{"type":"transcript","role":"assistant","delta":"half","final":false}"#)
        harness.emit(#"{"type":"error","message":"upstream failed"}"#)
        await waitUntil("error banner") { harness.coordinator.lastBannerMessage == "upstream failed" }
        #expect(harness.coordinator.transcripts.allSatisfy { $0.isFinal })
        harness.emit(#"{"type":"session.ready"}"#)
        await waitUntil("unknown logged") { harness.coordinator.recentEvents.last?.kind == "unknown" }
        harness.emit(#"{"type":"status","state":"thinking","detail":"","mode":"ptt","backend":"fallback"}"#)
        await waitUntil("status") { harness.coordinator.serverStatusText == "Thinking" }
        harness.coordinator.dismissTerminalOnlyAlert()
        #expect(harness.coordinator.terminalOnlyAlert == nil)
    }

    @Test
    func draftsNeedReadbackBeforeCommit() async throws {
        let harness = makeHarness()
        await connected(harness)
        harness.emit(#"{"type":"state","state":{"focused_sid":"","sessions":[],"active_draft":{"draft_id":"d0","status":"pending"}}}"#)
        await waitUntil("draft") { harness.coordinator.pendingDraft?.id == "d0" }
        harness.coordinator.resolvePendingDraft(.commit)
        #expect(harness.coordinator.lastBannerMessage?.hasPrefix("This draft has no server read-back text") == true)
        #expect(harness.coordinator.pendingDraft?.id == "d0")
        #expect(!harness.transport.sentTypes.contains("commit_draft"))

        harness.emit(#"{"type":"state","state":{"focused_sid":"","sessions":[],"active_draft":{"draft_id":"d1","status":"pending","readback_text":"Send it?"}}}"#)
        await waitUntil("draft d1") { harness.coordinator.pendingDraft?.id == "d1" }
        harness.coordinator.resolvePendingDraft(.commit)
        #expect(harness.coordinator.pendingDraft == nil)
        #expect(harness.transport.sentCommands.last == ["type": "commit_draft", "draft_id": "d1"])

        harness.emit(#"{"type":"state","state":{"focused_sid":"","sessions":[],"active_draft":{"draft_id":"d2","status":"pending"}}}"#)
        await waitUntil("draft d2") { harness.coordinator.pendingDraft?.id == "d2" }
        harness.coordinator.resolvePendingDraft(.cancel)
        #expect(harness.transport.sentCommands.last == ["type": "cancel_draft", "draft_id": "d2"])
        harness.coordinator.resolvePendingDraft(.cancel)
        #expect(harness.transport.sentTypes.filter { $0 == "cancel_draft" }.count == 1)
    }

    @Test
    func followUpOpensOnlyAfterPlaybackDrainsInHandsFree() async throws {
        let harness = makeHarness()
        await connected(harness)
        harness.emit(#"{"type":"audio_start","purpose":"reply"}"#)
        harness.transport.emit(.frame(.binary(Data([1, 0, 2, 0]))))
        harness.emit(#"{"type":"audio_end","interrupted":false,"open_followup_s":8.0}"#)
        await waitUntil("audio end handled") { harness.audio.drainWaiterCount == 1 }
        #expect(harness.coordinator.isServerSpeaking)
        #expect(harness.audio.enqueued == [Data([1, 0, 2, 0])])
        #expect(!harness.transport.sentTypes.contains("mic_start"))

        harness.audio.finishPlayback()
        #expect(harness.audio.isMicCapturing)
        #expect(harness.transport.sentTypes.last == "mic_start")
        #expect(harness.coordinator.followUpRemainingSeconds == 8)
        #expect(harness.coordinator.serverStatusText == "Follow-up window (8s)...")
        #expect(!harness.coordinator.isServerSpeaking)

        await waitUntil("countdown armed") { harness.sleeper.pending.contains(.seconds(1)) }
        harness.sleeper.fire(.seconds(1))
        await waitUntil("countdown") { harness.coordinator.followUpRemainingSeconds == 7 }
        for expected in stride(from: 6, through: 1, by: -1) {
            await waitUntil("tick \(expected)") { harness.sleeper.pending.contains(.seconds(1)) }
            harness.sleeper.fire(.seconds(1))
            await waitUntil("remaining \(expected)") { harness.coordinator.followUpRemainingSeconds == expected }
        }
        await waitUntil("final tick armed") { harness.sleeper.pending.contains(.seconds(1)) }
        harness.sleeper.fire(.seconds(1))
        await waitUntil("window closed") { harness.transport.sentTypes.last == "mic_stop" }
        #expect(!harness.audio.isMicCapturing)
        #expect(harness.coordinator.followUpRemainingSeconds == 0)
        #expect(harness.coordinator.serverStatusText == "Standing by")
        await waitUntil("countdown cancelled") { !harness.sleeper.pending.contains(.seconds(1)) }
    }

    @Test
    func followUpIsSkippedInCompanionModeAndRetiredByClearAudio() async throws {
        let harness = makeHarness()
        harness.coordinator.switchMode(.companion)
        await connected(harness)
        harness.transport.emit(.frame(.binary(Data([0, 0]))))
        harness.emit(#"{"type":"audio_end","interrupted":false,"open_followup_s":10.0}"#)
        await waitUntil("armed") { harness.audio.drainWaiterCount == 1 }
        harness.audio.finishPlayback()
        #expect(!harness.audio.isMicCapturing)
        #expect(!harness.transport.sentTypes.contains("mic_start"))

        harness.coordinator.switchMode(.handsFree)
        harness.transport.emit(.frame(.binary(Data([0, 0]))))
        harness.emit(#"{"type":"audio_end","interrupted":false,"open_followup_s":10.0}"#)
        await waitUntil("armed again") { harness.audio.drainWaiterCount == 1 }
        harness.emit(#"{"type":"clear_audio"}"#)
        await waitUntil("cleared") { harness.audio.calls.last == "clearPlayback" }
        harness.audio.finishPlayback()
        #expect(!harness.transport.sentTypes.contains("mic_start"))

        harness.transport.emit(.frame(.binary(Data([0, 0]))))
        harness.emit(#"{"type":"audio_end","interrupted":true,"open_followup_s":10.0}"#)
        await drainMainActor()
        #expect(harness.audio.drainWaiterCount == 0)
    }

    @Test
    func remoteKeysAndBargeInNeverOpenTheMicUnlessAsked() async throws {
        let harness = makeHarness()
        await connected(harness)
        harness.transport.emit(.frame(.binary(Data([0, 0]))))
        await waitUntil("speaking") { harness.coordinator.isServerSpeaking }

        harness.coordinator.handleRemoteIntent(.pause)
        #expect(harness.transport.sentTypes.last == "barge_in")
        #expect(!harness.audio.isMicCapturing)
        #expect(harness.coordinator.recentEvents.contains { $0.kind == "remote" && $0.message.contains("Pause") })

        harness.coordinator.handleRemoteIntent(.toggleMic)
        await waitUntil("mic open") { harness.transport.sentTypes.last == "mic_start" }
        #expect(harness.audio.isMicCapturing)
        harness.coordinator.handleRemoteIntent(.startMic)
        await drainMainActor()
        #expect(harness.transport.sentTypes.filter { $0 == "mic_start" }.count == 1)
        harness.coordinator.handleRemoteIntent(.pause)
        #expect(harness.transport.sentTypes.last == "mic_stop")
        #expect(harness.coordinator.serverStatusText == "Thinking...")

        harness.coordinator.handleRemoteIntent(.pause)
        #expect(harness.transport.sentTypes.last == "mic_stop")

        harness.transport.emit(.frame(.binary(Data([0, 0]))))
        await waitUntil("speaking again") { harness.coordinator.isServerSpeaking }
        harness.coordinator.handlePrimaryMicOrBargeInAction()
        await waitUntil("barge then mic") { harness.transport.sentTypes.suffix(2) == ["barge_in", "mic_start"] }
        harness.coordinator.handleRemoteIntent(.bargeIn)
        #expect(harness.transport.sentTypes.last == "barge_in")
        #expect(harness.coordinator.recentEvents.last?.kind == "barge_in")
    }

    @Test
    func uplinkAudioTextAndModeChanges() async throws {
        let harness = makeHarness()
        harness.coordinator.switchMode(.companion)
        #expect(harness.log.transports.isEmpty)
        await connected(harness)
        harness.audio.onCapturedPCM16?(Data([9, 0]))
        #expect(harness.transport.sent.last == .binary(Data([9, 0])))
        harness.coordinator.sendQuickText("  status?  ")
        harness.coordinator.sendQuickText("   ")
        #expect(harness.transport.sentCommands.last == ["type": "text", "text": "status?"])
        harness.coordinator.switchMode(.handsFree)
        #expect(harness.transport.sentCommands.last == ["type": "set_mode", "mode": "handsfree"])
        harness.audio.onTelemetryEvent?("route changed")
        #expect(harness.coordinator.recentEvents.last?.kind == "audio")
    }

    @Test
    func disconnectStopsAudioUnlessASoakIsRunning() async throws {
        let harness = makeHarness()
        await connected(harness)
        harness.coordinator.disconnect()
        #expect(harness.audio.calls.suffix(3) == ["mic(false)", "clearPlayback", "stopAll"])
        #expect(harness.coordinator.socket.connectionState == .disconnected)
        #expect(harness.coordinator.serverStatusText == "Disconnected")
        #expect(harness.remote.nowPlaying?.subtitle == "Disconnected")

        harness.coordinator.soak.startSoak(mode: .handsFree, targetSeconds: 60)
        harness.coordinator.toggleConnection()
        await waitUntil("reconnected transport") { harness.log.transports.count == 2 }
        harness.coordinator.toggleConnection()
        #expect(harness.audio.calls.last == "clearPlayback")
        harness.coordinator.refreshNowPlaying()
        #expect(harness.remote.nowPlaying?.title.hasPrefix("Soak test: ") == true)
    }

    @Test
    func coldStartMicWaitsForOpenedAndReconnectResendsMicStartWhileCapturing() async throws {
        let audio = FakeAudio()
        let log = TransportLog()
        let sleeper = ManualSleeper()
        let remote = RemoteControlManager()
        let socket = VoiceWebSocketClient(makeTransport: log.factory, sleep: sleeper.sleep, now: { Date(timeIntervalSince1970: 0) })
        let soak = SoakTestController(audio: audio, store: InMemoryStore(), sleep: idleSleep, copyToPasteboard: { _ in true })
        let coordinator = VoiceCopilotCoordinator(
            audio: audio, socket: socket, remoteControl: remote, soak: soak, preferences: InMemoryStore(),
            defaultEndpointURL: "https://host.example:8850", sleep: idleSleep, now: { Date(timeIntervalSince1970: 65) }
        )

        coordinator.startMic()
        await waitUntil("cold transport") { log.transports.count == 1 }
        // Before .opened, mic_start must not have been sent pre-open.
        #expect(!log.transports[0].sentTypes.contains("mic_start"))
        #expect(audio.isMicCapturing)

        log.transports[0].emit(.opened)
        await waitUntil("hello then mic_start") { log.transports[0].sentTypes == ["hello", "mic_start"] }
        #expect(coordinator.serverStatusText == "Listening...")

        // Mid-capture transport failure and reconnect must resend mic_start after hello.
        log.transports[0].emit(.failed("network drop"))
        await waitUntil("reconnect sleep") { sleeper.pending.contains(.milliseconds(1000)) }
        sleeper.fire(.milliseconds(1000))
        await waitUntil("reconnected transport") { log.transports.count == 2 }
        #expect(!log.transports[1].sentTypes.contains("mic_start"))
        log.transports[1].emit(.opened)
        await waitUntil("reconnect resends mic_start") { log.transports[1].sentTypes == ["hello", "mic_start"] }
        #expect(coordinator.serverStatusText == "Listening...")
    }

    @Test
    func coldStartMicSendsMicStartExactlyOnceWhenOpenedWinsAsyncAudioRace() async throws {
        let harness = makeHarness()
        harness.audio.deferMicCapturePublish = true

        harness.coordinator.startMic()
        await waitUntil("cold transport") { harness.log.transports.count == 1 && harness.audio.calls == ["mic(true)"] }
        // AudioEngineDriver has not yet published isMicCapturing = true on main.
        #expect(!harness.audio.isMicCapturing)
        #expect(!harness.log.transports[0].sentTypes.contains("mic_start"))

        // WS .opened arrives FIRST on fast LAN/Tailnet before audio.isMicCapturing flips true.
        harness.log.transports[0].emit(.opened)
        await waitUntil("hello then mic_start despite delayed audio") {
            harness.log.transports[0].sentTypes == ["hello", "mic_start"]
        }
        #expect(harness.coordinator.serverStatusText == "Listening...")

        // Later, AudioEngineDriver publishes isMicCapturing = true: must NOT double-send mic_start.
        harness.audio.flushPendingMicCapture()
        await drainMainActor()
        #expect(harness.audio.isMicCapturing)
        #expect(harness.log.transports[0].sentTypes == ["hello", "mic_start"])

        // Explicit stop clears intent so a subsequent reconnect does NOT re-send mic_start.
        harness.coordinator.stopMic()
        harness.audio.flushPendingMicCapture()
        #expect(!harness.audio.isMicCapturing)
        #expect(harness.log.transports[0].sentTypes == ["hello", "mic_start", "mic_stop"])
    }

    @Test
    func startMicWhileConnectingDoesNotTearDownInFlightHandshake() async throws {
        let harness = makeHarness()
        harness.audio.deferMicCapturePublish = true

        // Start a connection; handshake is now in flight (.connecting).
        harness.coordinator.connect()
        await waitUntil("first transport connecting") {
            harness.log.transports.count == 1 && harness.coordinator.socket.connectionState == .connecting
        }
        let firstTransport = harness.log.transports[0]

        // User taps mic while WS is still .connecting: must NOT tear down or open a second transport.
        harness.coordinator.startMic()
        await waitUntil("mic requested") { harness.audio.calls.contains("mic(true)") }
        await drainMainActor()
        #expect(harness.log.transports.count == 1)
        #expect(firstTransport.closed == nil)
        #expect(firstTransport.sentTypes.isEmpty)

        // When the original handshake opens, it sends hello then mic_start once (even before audio publishes).
        firstTransport.emit(.opened)
        await waitUntil("single handshake opens and starts mic") {
            firstTransport.sentTypes == ["hello", "mic_start"]
        }
        harness.audio.flushPendingMicCapture()
        await drainMainActor()
        #expect(harness.log.transports.count == 1)
        #expect(firstTransport.sentTypes == ["hello", "mic_start"])
    }

    @Test
    func followUpOpenWindowSurvivesOwnClearAudioAndFencesStaleTimersAndDisconnect() async throws {
        var currentTime = Date(timeIntervalSince1970: 100)
        let audio = FakeAudio()
        let log = TransportLog()
        let sleeper = ManualSleeper()
        let remote = RemoteControlManager()
        let socket = VoiceWebSocketClient(makeTransport: log.factory, sleep: idleSleep, now: { currentTime })
        let soak = SoakTestController(audio: audio, store: InMemoryStore(), sleep: idleSleep, copyToPasteboard: { _ in true })
        let coordinator = VoiceCopilotCoordinator(
            audio: audio, socket: socket, remoteControl: remote, soak: soak, preferences: InMemoryStore(),
            defaultEndpointURL: "https://host.example:8850", sleep: sleeper.sleep, now: { currentTime }
        )
        let harness = Harness(coordinator: coordinator, audio: audio, log: log, sleeper: sleeper, remote: remote)
        await connected(harness)

        // Fractional window: rounded display is 3s while exact deadline is 2.6s.
        harness.transport.emit(.frame(.binary(Data([1, 0]))))
        harness.emit(#"{"type":"audio_end","interrupted":false,"open_followup_s":2.6}"#)
        await waitUntil("armed") { harness.audio.drainWaiterCount == 1 }
        harness.audio.finishPlayback()
        #expect(harness.audio.isMicCapturing)
        #expect(harness.coordinator.followUpRemainingSeconds == 3)
        #expect(harness.transport.sentTypes.last == "mic_start")

        // Server echoes clear_audio in response to the follow-up window's own mic_start:
        // an already-open follow-up window must stay open.
        harness.emit(#"{"type":"clear_audio"}"#)
        await waitUntil("clear applied") { harness.audio.calls.last == "clearPlayback" }
        #expect(harness.coordinator.followUpRemainingSeconds == 3)
        #expect(harness.audio.isMicCapturing)

        // Lagging wall clock past the exact 2.6s deadline closes on the next wake without extra ticks.
        await waitUntil("tick armed") { harness.sleeper.pending.contains(.seconds(1)) }
        currentTime = Date(timeIntervalSince1970: 102.7)
        harness.sleeper.fire(.seconds(1))
        await waitUntil("closed by exact deadline") { harness.transport.sentTypes.last == "mic_stop" }
        #expect(!harness.audio.isMicCapturing)
        #expect(harness.coordinator.followUpRemainingSeconds == 0)

        // Socket disconnect retires an awaiting-drain follow-up so a late drain cannot reopen a stale mic.
        harness.transport.emit(.frame(.binary(Data([1, 0]))))
        harness.emit(#"{"type":"audio_end","interrupted":false,"open_followup_s":5.0}"#)
        await waitUntil("armed before disconnect") { harness.audio.drainWaiterCount == 1 }
        harness.transport.emit(.failed("link dropped"))
        await waitUntil("disconnected") { !harness.coordinator.socket.connectionState.isConnected }
        let micStartsBefore = harness.transport.sentTypes.filter { $0 == "mic_start" }.count
        harness.audio.finishPlayback()
        await drainMainActor()
        #expect(!harness.audio.isMicCapturing)
        #expect(harness.transport.sentTypes.filter { $0 == "mic_start" }.count == micStartsBefore)
    }
}
