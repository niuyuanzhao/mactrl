import Foundation
import Testing
@testable import VoiceCore

@Suite(.timeLimit(.minutes(1)))
struct VoiceCoreTests {
    @Test
    func uplinkCommandsCarryOnlyServerFields() throws {
        let cases: [(VoiceClientCommand, [String: String])] = [
            (.hello(client: "ios-voice-copilot", mode: .handsFree), ["type": "hello", "client": "ios-voice-copilot", "mode": "handsfree"]),
            (.hello(client: "c", mode: .companion), ["type": "hello", "client": "c", "mode": "ptt"]),
            (.ping, ["type": "ping"]),
            (.micStart, ["type": "mic_start"]),
            (.micStop, ["type": "mic_stop"]),
            (.bargeIn, ["type": "barge_in"]),
            (.text("  hello \n"), ["type": "text", "text": "hello"]),
            (.commitDraft(id: "dr_1"), ["type": "commit_draft", "draft_id": "dr_1"]),
            (.cancelDraft(id: "dr_2"), ["type": "cancel_draft", "draft_id": "dr_2"]),
            (.setMode(.companion), ["type": "set_mode", "mode": "ptt"]),
            (.setMode(.handsFree), ["type": "set_mode", "mode": "handsfree"]),
            (.requestState, ["type": "request_state"]),
        ]
        for (command, expected) in cases {
            let text = try #require(command.encodedText())
            let decoded = try JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: String]
            #expect(decoded == expected, "\(command)")
        }
        #expect(VoiceClientCommand.text(" \n\t").encodedText() == nil)
    }

    @Test
    func audioModesMapToServerVocabularyAndPersistedValues() {
        #expect(VoiceAudioMode.handsFree.rawValue == "hands_free")
        #expect(VoiceAudioMode.companion.rawValue == "companion")
        #expect(VoiceAudioMode.allCases.map(\.serverMode) == ["handsfree", "ptt"])
        #expect(VoiceAudioMode(rawValue: "handsfree") == nil)
        #expect(VoiceAudioFormat.sampleRateHz == 24_000 && VoiceAudioFormat.channels == 1)
        #expect(VoiceAudioFormat.bytesPerSample == 2 && VoiceAudioFormat.encoding == "pcm16le")
    }

    @Test
    func endpointResolutionDerivesWebSocketURLAndOrigin() throws {
        let cases: [(String, String, String)] = [
            ("https://host.example:8850", "wss://host.example:8850/ws/voice", "https://host.example:8850"),
            ("  host.example:8850  ", "wss://host.example:8850/ws/voice", "https://host.example:8850"),
            ("http://10.0.0.5:8850", "ws://10.0.0.5:8850/ws/voice", "http://10.0.0.5:8850"),
            ("wss://host.example:8850/ws/voice", "wss://host.example:8850/ws/voice", "https://host.example:8850"),
            ("https://host.example:443/", "wss://host.example:443/ws/voice", "https://host.example"),
            ("http://host.example:80", "ws://host.example:80/ws/voice", "http://host.example"),
            ("https://host.example/base", "wss://host.example/base/ws/voice", "https://host.example"),
            ("https://host.example/base/", "wss://host.example/base/ws/voice", "https://host.example"),
            ("https://[::1]:8850", "wss://[::1]:8850/ws/voice", "https://[::1]:8850"),
            ("HTTPS://host.example:8850", "wss://host.example:8850/ws/voice", "https://host.example:8850"),
        ]
        for (input, url, origin) in cases {
            let resolved = try #require(VoiceEndpointURL.resolve(from: input), "\(input)")
            #expect(resolved.webSocketURL.absoluteString == url, "\(input)")
            #expect(resolved.originHeader == origin, "\(input)")
        }
        for invalid in ["", "   ", "ftp://host.example", "https://", "://nohost"] {
            #expect(VoiceEndpointURL.resolve(from: invalid) == nil, "\(invalid)")
        }
    }

    @Test
    func transcriptAssemblyFollowsServerOrder() {
        var log = TranscriptLog(capacity: 3)
        log.apply(speaker: .assistant, text: "alpha is ", isFinal: false)
        log.apply(speaker: .user, text: "What is alpha doing?", isFinal: true)
        log.apply(speaker: .assistant, text: "running tests.", isFinal: false)
        #expect(log.items.map(\.text) == ["alpha is running tests.", "What is alpha doing?"])
        log.apply(speaker: .assistant, text: "alpha is running tests.", isFinal: true)
        #expect(log.items.allSatisfy { $0.isFinal })
        log.apply(speaker: .assistant, text: "half", isFinal: false)
        log.sealOpenItems()
        log.apply(speaker: .assistant, text: "next turn", isFinal: false)
        #expect(log.items.map(\.text) == ["What is alpha doing?", "half", "next turn"])
        log.apply(speaker: .assistant, text: "", isFinal: false)
        log.apply(speaker: .user, text: "", isFinal: true)
        #expect(log.items.count == 3)
    }

    @Test
    func boundedAppendKeepsNewest() {
        var values = [1, 2]
        values.appendBounded(3, capacity: 2)
        #expect(values == [2, 3])
        values.appendBounded(4, capacity: 5)
        #expect(values == [2, 3, 4])
    }

    @Test
    func displayLabelsAndCommitGate() throws {
        func decode<T: Decodable>(_ json: String) throws -> T { try JSONDecoder().decode(T.self, from: Data(json.utf8)) }
        let waiting: SessionSummary = try decode(#"{"sid":"abcdef1234","state":"waiting_approval"}"#)
        #expect(waiting.needsAttention && waiting.stateLabel == "Needs approval" && waiting.displayName == "abcdef12")
        let other: SessionSummary = try decode(#"{"sid":"s","name":"beta","state":"custom"}"#)
        #expect(!other.needsAttention && other.stateLabel == "custom" && other.displayName == "beta")
        let sent: DraftCard = try decode(#"{"draft_id":"d","status":"sent","readback_text":"x","action_kind":"zzz"}"#)
        #expect(!sent.canCommit && sent.actionTitle == "Pending action (zzz)")
        let blank: DraftCard = try decode(#"{"draft_id":"d","status":"pending","readback_text":"  "}"#)
        #expect(!blank.canCommit && blank.actionTitle == "Pending action")
        let event: ServerEvent = try decode(#"{"kind":"stop","detail":"done"}"#)
        #expect(event.displayText == "done" && event.priority == 4 && !event.isTerminalOnly)
        #expect(ServerStatus(state: "thinking", detail: "", mode: "ptt", backend: "auto", realtimeActive: false).displayText == "Thinking")
        #expect(ServerActionResult(ok: false, spokenResult: nil, error: nil, cancelled: nil, detail: nil).displayText == "Not executed: unknown reason")
        #expect(ServerActionResult(ok: true, spokenResult: nil, error: nil, cancelled: true, detail: nil).displayText == "Draft cancelled")
        #expect(ServerActionResult(ok: true, spokenResult: nil, error: nil, cancelled: false, detail: "none").displayText == "none")
        #expect(ServerActionResult(ok: true, spokenResult: "", error: nil, cancelled: nil, detail: nil).displayText == "Done")
    }

    @Test
    func connectionStateLabels() {
        #expect(VoiceConnectionState.reconnecting(attempt: 3, nextDelaySeconds: 3.6).label == "Reconnecting (attempt 3, 4s)")
        #expect(VoiceConnectionState.failed("x").label == "Connection error: x")
        #expect(VoiceConnectionState.connected.isConnected)
        #expect(!VoiceConnectionState.connecting.isConnected)
    }

    @Test
    func elapsedTimeFormatsClockAndUnits() {
        #expect(ElapsedTime.format(65.4, style: .clock) == "01:05")
        #expect(ElapsedTime.format(65.4, style: .units) == "1m 5s")
        #expect(ElapsedTime.format(3600, style: .clock) == "1:00:00")
        #expect(ElapsedTime.format(3725, style: .units) == "1h 2m 5s")
        for seconds in [Double.nan, .infinity, -.infinity, -5] {
            #expect(ElapsedTime.format(seconds, style: .clock) == "00:00")
            #expect(ElapsedTime.format(seconds, style: .units) == "0s")
        }
        #expect(ElapsedTime.format(.greatestFiniteMagnitude, style: .units) == "2562047788015215h 30m 7s")
    }
}
