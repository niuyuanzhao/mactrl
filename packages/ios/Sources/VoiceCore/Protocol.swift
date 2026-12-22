import Foundation

/// Binary audio framing used in both directions: 24 kHz mono signed 16-bit little-endian PCM.
public enum VoiceAudioFormat {
    public static let sampleRateHz = 24_000
    public static let channels = 1
    public static let bytesPerSample = 2
    public static let encoding = "pcm16le"
}

/// Local audio-session mode.
///
/// The raw value is persisted locally and written into soak reports; it is not a server value.
/// The server accepts `standby`, `handsfree` and `ptt` in `hello.mode` and `set_mode.mode` and
/// silently ignores anything else. `handsfree` enables server VAD only when a new realtime upstream
/// connection is created; `standby` and `ptt` behave the same (the turn commits on `mic_stop`).
public enum VoiceAudioMode: String, Codable, CaseIterable, Identifiable, Sendable {
    /// `.playAndRecord` + `.voiceChat` with hardware echo cancellation; server mode `handsfree`.
    case handsFree = "hands_free"
    /// `.playback` mixed with other audio, switching to `.playAndRecord` on demand; server mode `ptt`.
    case companion = "companion"

    public var id: String { rawValue }

    /// Value sent upstream in `hello` and `set_mode`.
    public var serverMode: String {
        switch self {
        case .handsFree: return "handsfree"
        case .companion: return "ptt"
        }
    }

    public var displayName: String {
        switch self {
        case .handsFree: return VoiceL10n.string("Hands-free")
        case .companion: return VoiceL10n.string("Companion")
        }
    }

    public var shortDescription: String {
        switch self {
        case .handsFree:
            return VoiceL10n.string("Two-way audio with hardware echo cancellation; the mic reopens for a follow-up window after each reply. Server mode handsfree: the realtime channel enables automatic turn detection when it connects; the fallback channel still commits only when the mic closes.")
        case .companion:
            return VoiceL10n.string("Mixes with music and switches to recording only while you talk. Server mode ptt: press again to close the mic and commit the turn; no automatic follow-up.")
        }
    }
}

/// Server-to-client `/ws/voice` JSON frame.
public enum VoiceServerMessage: Equatable, Sendable {
    /// `{"type":"state","state":{...}}`
    case state(ServerStateSnapshot)
    /// `{"type":"event","event":{...}}`
    case event(ServerEvent)
    /// `{"type":"audio_start","sample_rate":24000,"channels":1,"format":"pcm16le","purpose":...}`
    case audioStart(purpose: String?)
    /// `{"type":"audio_end","interrupted":bool,"open_followup_s":float}`
    case audioEnd(interrupted: Bool, openFollowUpSeconds: Double)
    /// `{"type":"clear_audio"}`
    case clearAudio
    /// `{"type":"transcript","role":...,"text":...,"final":true}`; a final assistant line also ends the turn's deltas.
    case transcript(speaker: TranscriptItem.Speaker, text: String)
    /// `{"type":"transcript","role":"assistant","delta":...,"final":false}` from the realtime channel.
    case transcriptDelta(speaker: TranscriptItem.Speaker, delta: String)
    /// `{"type":"draft","draft":{...}|null,"reason"?:...}`; broadcast to every voice client.
    case draftChanged(draft: DraftCard?, reason: String?)
    /// `{"type":"status",...}`
    case status(ServerStatus)
    /// `{"type":"action_result","result":{...}}`
    case actionResult(ServerActionResult)
    /// `{"type":"approval_dismissed","approval_ids":[...],"reason":...}`
    case approvalDismissed(approvalIds: [String], reason: String)
    /// Application keepalive `{"type":"ping","ts":...}` sent every 25 s; no reply is expected.
    case serverPing
    /// Reply to a client `ping`: `{"type":"pong","ts":...}`.
    case pong
    /// `{"type":"error","message":...}`
    case error(message: String)
    case unknown(type: String, raw: String)
}

/// Decode one server text frame. Malformed or unrecognized frames become `.unknown` instead of failing.
public func parseVoiceServerMessage(raw: String) -> VoiceServerMessage {
    guard let data = raw.data(using: .utf8) else {
        return .unknown(type: "invalid_json", raw: raw)
    }
    let decoder = JSONDecoder()
    decoder.userInfo[.voiceRawServerFrame] = raw
    guard let envelope = try? decoder.decode(ServerMessageEnvelope.self, from: data) else {
        return .unknown(type: "invalid_json", raw: raw)
    }
    return envelope.message
}

private extension CodingUserInfoKey {
    static let voiceRawServerFrame = CodingUserInfoKey(rawValue: "voice.rawServerFrame")!
}

/// Keyed single-pass envelope decoder matching the legacy wire vocabulary and malformed-field defaults.
private struct ServerMessageEnvelope: Decodable {
    let message: VoiceServerMessage

    private enum CodingKeys: String, CodingKey {
        case type, state, event, purpose, interrupted, role, delta, text, draft, reason, detail, mode, backend, result, message
        case openFollowUpSeconds = "open_followup_s", realtimeActive = "realtime_active", approvalIds = "approval_ids"
    }

    init(from decoder: any Decoder) throws {
        let raw = (decoder.userInfo[.voiceRawServerFrame] as? String) ?? ""
        let c = try decoder.container(keyedBy: CodingKeys.self)
        func opt<T: Decodable>(_ k: CodingKeys, _ t: T.Type = T.self) -> T? { try? c.decodeIfPresent(t, forKey: k) }
        let type = opt(.type, String.self) ?? ""
        switch type {
        case "state":
            message = (try? c.decode(ServerStateSnapshot.self, forKey: .state)).map(VoiceServerMessage.state)
                ?? .unknown(type: "state(undecodable)", raw: raw)
        case "event":
            message = (try? c.decode(ServerEvent.self, forKey: .event)).map(VoiceServerMessage.event)
                ?? .unknown(type: "event(undecodable)", raw: raw)
        case "audio_start": message = .audioStart(purpose: opt(.purpose))
        case "audio_end": message = .audioEnd(interrupted: opt(.interrupted) ?? false, openFollowUpSeconds: opt(.openFollowUpSeconds) ?? 0)
        case "clear_audio": message = .clearAudio
        case "transcript":
            let speaker: TranscriptItem.Speaker = opt(.role, String.self) == "user" ? .user : .assistant
            message = opt(.delta, String.self).map { .transcriptDelta(speaker: speaker, delta: $0) }
                ?? .transcript(speaker: speaker, text: opt(.text) ?? "")
        case "draft": message = .draftChanged(draft: opt(.draft), reason: opt(.reason))
        case "status":
            message = .status(ServerStatus(state: opt(.state) ?? "", detail: opt(.detail) ?? "", mode: opt(.mode) ?? "",
                                           backend: opt(.backend) ?? "", realtimeActive: opt(.realtimeActive) ?? false))
        case "action_result":
            message = .actionResult(opt(.result) ?? ServerActionResult(ok: false, spokenResult: nil, error: nil, cancelled: nil, detail: nil))
        case "approval_dismissed":
            message = .approvalDismissed(approvalIds: opt(.approvalIds) ?? [], reason: opt(.reason) ?? "")
        case "ping": message = .serverPing
        case "pong": message = .pong
        case "error": message = .error(message: opt(.message) ?? VoiceL10n.string("Unknown server error"))
        default: message = .unknown(type: type.isEmpty ? "missing_type" : type, raw: raw)
        }
    }
}

/// Client-to-server JSON command; only the fields the server reads are sent.
public enum VoiceClientCommand: Equatable, Sendable {
    /// The server reads `client` (truncated to 24 characters) and `mode`.
    case hello(client: String, mode: VoiceAudioMode)
    case ping
    case micStart
    case micStop
    case bargeIn
    /// Free text for the voice front desk; the server echoes it back as a user transcript line.
    case text(String)
    case commitDraft(id: String)
    case cancelDraft(id: String)
    /// The server answers with a `status` frame carrying the effective mode.
    case setMode(VoiceAudioMode)
    case requestState

    /// JSON text for this command, or nil for a text command that is blank after trimming.
    public func encodedText() -> String? {
        var fields: [String: String]
        switch self {
        case let .hello(client, mode): fields = ["type": "hello", "client": client, "mode": mode.serverMode]
        case .ping: fields = ["type": "ping"]
        case .micStart: fields = ["type": "mic_start"]
        case .micStop: fields = ["type": "mic_stop"]
        case .bargeIn: fields = ["type": "barge_in"]
        case let .text(text):
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty else { return nil }
            fields = ["type": "text", "text": trimmed]
        case let .commitDraft(id): fields = ["type": "commit_draft", "draft_id": id]
        case let .cancelDraft(id): fields = ["type": "cancel_draft", "draft_id": id]
        case let .setMode(mode): fields = ["type": "set_mode", "mode": mode.serverMode]
        case .requestState: fields = ["type": "request_state"]
        }
        guard let data = try? JSONSerialization.data(withJSONObject: fields, options: [.sortedKeys]) else {
            return nil
        }
        return String(decoding: data, as: UTF8.self)
    }
}
