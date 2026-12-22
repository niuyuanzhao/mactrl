import Foundation

/// Array element wrapper that drops only the element that fails to decode.
public struct LossyElement<T: Decodable>: Decodable {
    public let value: T?

    public init(from decoder: any Decoder) throws {
        value = try? T(from: decoder)
    }
}

/// One row of the server session list (`state.sessions[]`).
public struct SessionSummary: Identifiable, Decodable, Equatable, Sendable {
    /// Server `sid`.
    public let id: String
    public let name: String
    public let project: String
    /// Server verdict: `waiting_approval` | `blocked` | `busy` | `idle`.
    public let state: String
    public let pendingTool: String
    /// Number of unresolved tier-1 approvals or questions for this session.
    public let pendingApprovalCount: Int

    private enum CodingKeys: String, CodingKey {
        case sid, name, project, state
        case pendingTool = "pending_tool"
        case pendingApprovals = "pending_approvals"
    }

    private struct PendingApprovalRef: Decodable {
        let approvalId: String

        enum CodingKeys: String, CodingKey {
            case approvalId = "approval_id"
        }
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .sid)
        name = try c.decodeIfPresent(String.self, forKey: .name) ?? ""
        project = try c.decodeIfPresent(String.self, forKey: .project) ?? ""
        state = try c.decodeIfPresent(String.self, forKey: .state) ?? ""
        pendingTool = try c.decodeIfPresent(String.self, forKey: .pendingTool) ?? ""
        pendingApprovalCount = (try c.decodeIfPresent([LossyElement<PendingApprovalRef>].self, forKey: .pendingApprovals))?.count ?? 0
    }

    public var displayName: String {
        name.isEmpty ? String(id.prefix(8)) : name
    }

    /// Waiting for an approval or stuck on a dialog.
    public var needsAttention: Bool {
        state == "waiting_approval" || state == "blocked"
    }

    public var stateLabel: String {
        switch state {
        case "waiting_approval": return VoiceL10n.string("Needs approval")
        case "blocked": return VoiceL10n.string("Blocked on dialog")
        case "busy": return VoiceL10n.string("Busy")
        case "idle": return VoiceL10n.string("Idle")
        default: return state
        }
    }
}

/// Draft awaiting spoken read-back confirmation (`draft.draft` and `state.active_draft`).
public struct DraftCard: Identifiable, Decodable, Equatable, Sendable {
    /// Server `draft_id`.
    public let id: String
    /// `message` | `tier1_allow` | `tier1_deny` | `ask_user_answer`.
    public let actionKind: String
    /// Server `sid`.
    public let sessionId: String
    public let sessionName: String
    /// Server-generated read-back text; a draft without it cannot be committed.
    public let readbackText: String
    public let approvalId: String
    /// Server wall-clock epoch seconds.
    public let expiresAt: Double
    /// `pending` | `sending` | `sent` | `cancelled` | `expired` | `failed`; `state.active_draft` is always `pending`.
    public let status: String

    private enum CodingKeys: String, CodingKey {
        case draftId = "draft_id"
        case actionKind = "action_kind"
        case sid
        case sessionName = "session_name"
        case readbackText = "readback_text"
        case approvalId = "approval_id"
        case expiresAt = "expires_at"
        case status
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .draftId)
        actionKind = try c.decodeIfPresent(String.self, forKey: .actionKind) ?? ""
        sessionId = try c.decodeIfPresent(String.self, forKey: .sid) ?? ""
        sessionName = try c.decodeIfPresent(String.self, forKey: .sessionName) ?? ""
        readbackText = try c.decodeIfPresent(String.self, forKey: .readbackText) ?? ""
        approvalId = try c.decodeIfPresent(String.self, forKey: .approvalId) ?? ""
        expiresAt = try c.decodeIfPresent(Double.self, forKey: .expiresAt) ?? 0
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? ""
    }

    public var actionTitle: String {
        switch actionKind {
        case "message": return VoiceL10n.string("Send message to session")
        case "tier1_allow": return VoiceL10n.string("Approve routine permission")
        case "tier1_deny": return VoiceL10n.string("Deny routine permission")
        case "ask_user_answer": return VoiceL10n.string("Answer session question")
        default:
            return actionKind.isEmpty ? VoiceL10n.string("Pending action") : VoiceL10n.string("Pending action (%@)", actionKind)
        }
    }

    /// Only a pending draft with server read-back text may be committed.
    public var canCommit: Bool {
        status == "pending" && !readbackText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }
}

/// Server event (`event.event`).
public struct ServerEvent: Decodable, Equatable, Sendable {
    public let eventId: String
    /// 1 question, 2 permission or high risk, 3 failure, 4 routine.
    public let priority: Int
    /// For example `permission_tier2`, `permission_tier1`, `ask_user_question`, `stop`, `push_bell`.
    public let kind: String
    public let sid: String
    public let sessionName: String
    public let project: String
    public let headline: String
    public let detail: String
    public let approvalId: String
    /// 0 routine; 1 confirmable by voice read-back; 2 terminal only (high risk or subagent permission).
    public let tier: Int
    public let createdAt: Double

    private enum CodingKeys: String, CodingKey {
        case eventId = "event_id"
        case priority, kind, sid
        case sessionName = "session_name"
        case project, headline, detail
        case approvalId = "approval_id"
        case tier
        case createdAt = "created_at"
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        eventId = try c.decodeIfPresent(String.self, forKey: .eventId) ?? ""
        priority = try c.decodeIfPresent(Int.self, forKey: .priority) ?? 4
        kind = try c.decodeIfPresent(String.self, forKey: .kind) ?? ""
        sid = try c.decodeIfPresent(String.self, forKey: .sid) ?? ""
        sessionName = try c.decodeIfPresent(String.self, forKey: .sessionName) ?? ""
        project = try c.decodeIfPresent(String.self, forKey: .project) ?? ""
        headline = try c.decodeIfPresent(String.self, forKey: .headline) ?? ""
        detail = try c.decodeIfPresent(String.self, forKey: .detail) ?? ""
        approvalId = try c.decodeIfPresent(String.self, forKey: .approvalId) ?? ""
        tier = try c.decodeIfPresent(Int.self, forKey: .tier) ?? 0
        createdAt = try c.decodeIfPresent(Double.self, forKey: .createdAt) ?? 0
    }

    /// Neither voice nor phone may approve; the user must answer in the terminal.
    public var isTerminalOnly: Bool { tier == 2 }

    public var displayText: String {
        if !headline.isEmpty { return headline }
        if !detail.isEmpty { return detail }
        return kind
    }
}

/// Snapshot carried by a `state` frame.
public struct ServerStateSnapshot: Decodable, Equatable, Sendable {
    /// Session of the most recent event that carried a sid; clients cannot choose the focus.
    public let focusedSid: String
    public let sessions: [SessionSummary]
    /// Pending draft owned by this connection's client key, or nil.
    public let activeDraft: DraftCard?
    public let activeClients: Int

    private enum CodingKeys: String, CodingKey {
        case focusedSid = "focused_sid"
        case sessions
        case activeDraft = "active_draft"
        case activeClients = "active_clients"
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        focusedSid = try c.decodeIfPresent(String.self, forKey: .focusedSid) ?? ""
        sessions = try c.decode([LossyElement<SessionSummary>].self, forKey: .sessions).compactMap(\.value)
        activeDraft = try? c.decodeIfPresent(DraftCard.self, forKey: .activeDraft)
        activeClients = try c.decodeIfPresent(Int.self, forKey: .activeClients) ?? 0
    }
}

/// Payload of a `status` frame.
public struct ServerStatus: Equatable, Sendable {
    /// `standby` | `listening` | `thinking` | `speaking`.
    public let state: String
    /// Optional server-provided description.
    public let detail: String
    /// Effective server mode: `standby` | `handsfree` | `ptt`.
    public let mode: String
    /// `auto` | `realtime` | `fallback`.
    public let backend: String
    public let realtimeActive: Bool

    public init(state: String, detail: String, mode: String, backend: String, realtimeActive: Bool) {
        self.state = state
        self.detail = detail
        self.mode = mode
        self.backend = backend
        self.realtimeActive = realtimeActive
    }

    public var displayText: String {
        if !detail.isEmpty { return detail }
        switch state {
        case "standby": return VoiceL10n.string("Standing by")
        case "listening": return VoiceL10n.string("Listening")
        case "thinking": return VoiceL10n.string("Thinking")
        case "speaking": return VoiceL10n.string("Speaking")
        default: return state
        }
    }
}

/// Payload of an `action_result` frame (result of `commit_draft` or `cancel_draft`).
public struct ServerActionResult: Decodable, Equatable, Sendable {
    public let ok: Bool
    public let spokenResult: String?
    public let error: String?
    public let cancelled: Bool?
    public let detail: String?

    private enum CodingKeys: String, CodingKey {
        case ok
        case spokenResult = "spoken_result"
        case error, cancelled, detail
    }

    public init(ok: Bool, spokenResult: String?, error: String?, cancelled: Bool?, detail: String?) {
        self.ok = ok
        self.spokenResult = spokenResult
        self.error = error
        self.cancelled = cancelled
        self.detail = detail
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = (try? c.decodeIfPresent(Bool.self, forKey: .ok)) ?? false
        spokenResult = try? c.decodeIfPresent(String.self, forKey: .spokenResult)
        error = try? c.decodeIfPresent(String.self, forKey: .error)
        cancelled = try? c.decodeIfPresent(Bool.self, forKey: .cancelled)
        detail = try? c.decodeIfPresent(String.self, forKey: .detail)
    }

    public var displayText: String {
        if !ok { return VoiceL10n.string("Not executed: %@", error ?? VoiceL10n.string("unknown reason")) }
        if let spokenResult, !spokenResult.isEmpty { return spokenResult }
        if cancelled == true { return VoiceL10n.string("Draft cancelled") }
        if let detail, !detail.isEmpty { return detail }
        return VoiceL10n.string("Done")
    }
}
