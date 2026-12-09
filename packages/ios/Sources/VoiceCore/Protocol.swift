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
    guard let data = raw.data(using: .utf8),
          let object = (try? JSONSerialization.jsonObject(with: data, options: [])) as? [String: Any] else {
        return .unknown(type: "invalid_json", raw: raw)
    }
    let type = object["type"] as? String ?? ""
    switch type {
    case "state":
        guard let snapshot: ServerStateSnapshot = decodeNestedObject(object["state"]) else {
            return .unknown(type: "state(undecodable)", raw: raw)
        }
        return .state(snapshot)
    case "event":
        guard let event: ServerEvent = decodeNestedObject(object["event"]) else {
            return .unknown(type: "event(undecodable)", raw: raw)
        }
        return .event(event)
    case "audio_start":
        return .audioStart(purpose: object["purpose"] as? String)
    case "audio_end":
        return .audioEnd(
            interrupted: (object["interrupted"] as? Bool) ?? false,
            openFollowUpSeconds: (object["open_followup_s"] as? NSNumber)?.doubleValue ?? 0
        )
    case "clear_audio":
        return .clearAudio
    case "transcript":
        let speaker: TranscriptItem.Speaker = (object["role"] as? String) == "user" ? .user : .assistant
        if let delta = object["delta"] as? String {
            return .transcriptDelta(speaker: speaker, delta: delta)
        }
        return .transcript(speaker: speaker, text: (object["text"] as? String) ?? "")
    case "draft":
        let card: DraftCard? = decodeNestedObject(object["draft"])
        return .draftChanged(draft: card, reason: object["reason"] as? String)
    case "status":
        return .status(ServerStatus(
            state: (object["state"] as? String) ?? "",
            detail: (object["detail"] as? String) ?? "",
            mode: (object["mode"] as? String) ?? "",
            backend: (object["backend"] as? String) ?? "",
            realtimeActive: (object["realtime_active"] as? Bool) ?? false
        ))
    case "action_result":
        let result = (object["result"] as? [String: Any]) ?? [:]
        return .actionResult(ServerActionResult(
            ok: (result["ok"] as? Bool) ?? false,
            spokenResult: result["spoken_result"] as? String,
            error: result["error"] as? String,
            cancelled: result["cancelled"] as? Bool,
            detail: result["detail"] as? String
        ))
    case "approval_dismissed":
        return .approvalDismissed(
            approvalIds: (object["approval_ids"] as? [String]) ?? [],
            reason: (object["reason"] as? String) ?? ""
        )
    case "ping":
        return .serverPing
    case "pong":
        return .pong
    case "error":
        return .error(message: (object["message"] as? String) ?? VoiceL10n.string("Unknown server error"))
    default:
        return .unknown(type: type.isEmpty ? "missing_type" : type, raw: raw)
    }
}

/// Re-encode a nested JSON object and decode it; `null`, absence and decode failure all yield nil.
private func decodeNestedObject<T: Decodable>(_ value: Any?) -> T? {
    guard let value, !(value is NSNull),
          JSONSerialization.isValidJSONObject(value),
          let data = try? JSONSerialization.data(withJSONObject: value, options: []) else {
        return nil
    }
    return try? JSONDecoder().decode(T.self, from: data)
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
