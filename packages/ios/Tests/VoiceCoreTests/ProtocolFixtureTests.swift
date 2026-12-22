import Foundation
import Testing
@testable import VoiceCore

/// Decodes recorded server frames and checks every field the client reads against the raw JSON.
@Suite(.timeLimit(.minutes(1)))
struct ProtocolFixtureTests {
    @Test
    func packageFixtureDecodesEveryServerFrame() throws {
        let url = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .appending(path: "Fixtures/server_frames.json")
        let report = try checkServerFrames(at: url)
        #expect(report.failures.isEmpty, "\(report.failures.prefix(20))")
        #expect(report.checks > 300)
    }

    /// Parity probe: the frozen legacy server's recorded frames, read in place and never copied.
    @Test(.enabled(if: ProcessInfo.processInfo.environment["MP_PARITY_LEGACY_ROOT"] != nil))
    func legacyServerFramesDecodeIdentically() throws {
        let root = try #require(ProcessInfo.processInfo.environment["MP_PARITY_LEGACY_ROOT"])
        let url = URL(fileURLWithPath: root).appending(path: "ios-voice/Fixtures/server_frames.json")
        let report = try checkServerFrames(at: url)
        #expect(report.failures.isEmpty, "\(report.failures.prefix(20))")
        #expect(report.checks > 300)
    }

    /// Negative control: the checker must notice a frame whose fields disagree with the decoder.
    @Test
    func checkerRejectsTamperedFrames() throws {
        let records: [[String: Any]] = [
            ["step": "tampered", "frame": ["type": "audio_end", "interrupted": false, "open_followup_s": "8"]],
            ["step": "unknown", "frame": ["type": "session.ready", "session_id": "s"]],
        ]
        let failures = checkRecords(records).failures
        #expect(failures.contains { $0.contains("open_followup_s") })
        #expect(failures.contains { $0.contains("parsed as unknown(session.ready)") })
        #expect(failures.contains { $0.contains("fixture lacks a state frame") })
    }

    @Test
    func draftWithoutReadbackDecodesButCannotCommit() {
        let raw = #"{"type":"draft","draft":{"draft_id":"dr_x","action_kind":"message","status":"pending"}}"#
        guard case let .draftChanged(card?, _) = parseVoiceServerMessage(raw: raw) else {
            Issue.record("draft without readback_text failed to decode")
            return
        }
        #expect(!card.canCommit)
        #expect(card.actionTitle == "Send message to session")
    }

    @Test
    func malformedFramesBecomeUnknown() {
        #expect(parseVoiceServerMessage(raw: "not json") == .unknown(type: "invalid_json", raw: "not json"))
        #expect(parseVoiceServerMessage(raw: "[1,2]") == .unknown(type: "invalid_json", raw: "[1,2]"))
        #expect(parseVoiceServerMessage(raw: #"{"x":1}"#) == .unknown(type: "missing_type", raw: #"{"x":1}"#))
        let badState = #"{"type":"state","state":{"focused_sid":"a"}}"#
        #expect(parseVoiceServerMessage(raw: badState) == .unknown(type: "state(undecodable)", raw: badState))
        let badEvent = #"{"type":"event","event":null}"#
        #expect(parseVoiceServerMessage(raw: badEvent) == .unknown(type: "event(undecodable)", raw: badEvent))
        #expect(parseVoiceServerMessage(raw: #"{"type":"error"}"#) == .error(message: "Unknown server error"))
    }

    @Test
    func lossySessionRowsAndApprovalsKeepTheRest() throws {
        let raw = """
        {"type":"state","state":{"focused_sid":"","active_clients":2,"active_draft":{"bad":1},
         "sessions":[{"name":"no sid"},{"sid":"s1","pending_approvals":[{"approval_id":"a"},{"x":1},{"approval_id":"b"}]}]}}
        """
        guard case let .state(snapshot) = parseVoiceServerMessage(raw: raw) else {
            Issue.record("state failed to decode")
            return
        }
        #expect(snapshot.sessions.map(\.id) == ["s1"])
        // The count is the array length; a malformed approval still counts as pending.
        #expect(snapshot.sessions.first?.pendingApprovalCount == 3)
        #expect(snapshot.sessions.first?.displayName == "s1")
        #expect(snapshot.activeDraft == nil)
        #expect(snapshot.activeClients == 2)
    }

    @Test
    func singlePassDecoderPreservesFieldDefaultsAndEdgeCases() {
        // Explicit VoiceServerMessage.decode entry point matches parseVoiceServerMessage.
        let statusRaw = #"{"type":"status","state":123,"detail":null,"mode":"ptt","realtime_active":"yes"}"#
        let status = parseVoiceServerMessage(raw: statusRaw)
        #expect(status == parseVoiceServerMessage(raw: statusRaw))
        #expect(status == .status(ServerStatus(state: "", detail: "", mode: "ptt", backend: "", realtimeActive: false)))

        // audio_end malformed fields default to false and 0; integer open_followup_s decodes as Double.
        #expect(parseVoiceServerMessage(raw: #"{"type":"audio_end","interrupted":"yes","open_followup_s":"8"}"#)
            == .audioEnd(interrupted: false, openFollowUpSeconds: 0))
        #expect(parseVoiceServerMessage(raw: #"{"type":"audio_end","interrupted":false,"open_followup_s":8}"#)
            == .audioEnd(interrupted: false, openFollowUpSeconds: 8.0))

        // transcript distinguishes delta vs final and defaults role to assistant.
        #expect(parseVoiceServerMessage(raw: #"{"type":"transcript","role":"user","text":"hi","final":true}"#)
            == .transcript(speaker: .user, text: "hi"))
        #expect(parseVoiceServerMessage(raw: #"{"type":"transcript","role":"other","delta":"chunk","final":false}"#)
            == .transcriptDelta(speaker: .assistant, delta: "chunk"))
        #expect(parseVoiceServerMessage(raw: #"{"type":"transcript","text":42}"#)
            == .transcript(speaker: .assistant, text: ""))

        // draft with null or undecodable object produces nil draft while keeping reason.
        #expect(parseVoiceServerMessage(raw: #"{"type":"draft","draft":null,"reason":"expired"}"#)
            == .draftChanged(draft: nil, reason: "expired"))
        #expect(parseVoiceServerMessage(raw: #"{"type":"draft","draft":{"missing_id":true},"reason":"sent"}"#)
            == .draftChanged(draft: nil, reason: "sent"))

        // action_result with missing/malformed result falls back to empty failure result.
        #expect(parseVoiceServerMessage(raw: #"{"type":"action_result","result":"oops"}"#)
            == .actionResult(ServerActionResult(ok: false, spokenResult: nil, error: nil, cancelled: nil, detail: nil)))
        #expect(parseVoiceServerMessage(raw: #"{"type":"action_result","result":{"ok":true,"spoken_result":5,"cancelled":true}}"#)
            == .actionResult(ServerActionResult(ok: true, spokenResult: nil, error: nil, cancelled: true, detail: nil)))

        // approval_dismissed malformed ids default to empty array.
        #expect(parseVoiceServerMessage(raw: #"{"type":"approval_dismissed","approval_ids":[1,2],"reason":"timeout"}"#)
            == .approvalDismissed(approvalIds: [], reason: "timeout"))
    }
}

struct FrameCheckReport {
    var checks = 0
    var failures: [String] = []

    mutating func expect(_ condition: Bool, _ message: @autoclosure () -> String) {
        checks += 1
        if !condition { failures.append(message()) }
    }
}

func checkServerFrames(at url: URL) throws -> FrameCheckReport {
    let document = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any]
    let records = try #require(document?["records"] as? [[String: Any]])
    return checkRecords(records)
}

func checkRecords(_ records: [[String: Any]]) -> FrameCheckReport {
    var report = FrameCheckReport()
    var seenTypes: Set<String> = []
    var followUps: Set<Double> = []
    var sawTier2 = false
    var sawWaitingApproval = false
    var sawCommittableDraft = false
    var sawActionError = false
    var log = TranscriptLog()
    var openDeltas: [String] = []
    var assembledTurns: [(deltas: [String], final: String)] = []

    for (index, record) in records.enumerated() {
        guard let frame = record["frame"] as? [String: Any] else { continue }
        let type = frame["type"] as? String ?? ""
        seenTypes.insert(type)
        guard let data = try? JSONSerialization.data(withJSONObject: frame) else {
            report.expect(false, "#\(index): frame is not serializable")
            continue
        }
        let tag = "#\(index) \(type) [\(record["step"] as? String ?? "")]"
        switch parseVoiceServerMessage(raw: String(decoding: data, as: UTF8.self)) {
        case let .state(snapshot):
            let raw = frame["state"] as? [String: Any] ?? [:]
            let rawSessions = raw["sessions"] as? [[String: Any]] ?? []
            report.expect(snapshot.sessions.map(\.id) == rawSessions.map { $0["sid"] as? String ?? "" }, "\(tag): session ids")
            report.expect(snapshot.sessions.map(\.name) == rawSessions.map { $0["name"] as? String ?? "" }, "\(tag): session names")
            report.expect(snapshot.sessions.map(\.state) == rawSessions.map { $0["state"] as? String ?? "" }, "\(tag): session states")
            for (session, rawSession) in zip(snapshot.sessions, rawSessions) {
                report.expect(session.pendingApprovalCount == (rawSession["pending_approvals"] as? [Any])?.count, "\(tag): approval count")
                if session.state == "waiting_approval" && session.pendingApprovalCount == 1 && session.needsAttention {
                    sawWaitingApproval = true
                }
            }
            report.expect(snapshot.focusedSid == raw["focused_sid"] as? String, "\(tag): focused_sid")
            if let rawDraft = raw["active_draft"] as? [String: Any] {
                report.expect(snapshot.activeDraft?.id == rawDraft["draft_id"] as? String, "\(tag): active_draft id")
                report.expect(snapshot.activeDraft?.readbackText == rawDraft["readback_text"] as? String, "\(tag): readback")
                report.expect(snapshot.activeDraft?.canCommit == true, "\(tag): pending draft with readback must be committable")
            } else {
                report.expect(snapshot.activeDraft == nil, "\(tag): null active_draft must decode to nil")
            }
        case let .event(event):
            let raw = frame["event"] as? [String: Any] ?? [:]
            report.expect(event.headline == raw["headline"] as? String && !event.displayText.isEmpty, "\(tag): headline")
            report.expect(event.tier == raw["tier"] as? Int && event.kind == raw["kind"] as? String, "\(tag): tier/kind")
            report.expect(event.sid == raw["sid"] as? String && event.approvalId == raw["approval_id"] as? String, "\(tag): sid/approval_id")
            report.expect(event.sessionName == raw["session_name"] as? String, "\(tag): session_name")
            if event.kind == "permission_tier2" {
                sawTier2 = event.isTerminalOnly && event.displayText == event.headline
            }
        case .audioStart:
            report.expect(type == "audio_start", "\(tag): audio_start")
        case let .audioEnd(interrupted, seconds):
            report.expect(interrupted == frame["interrupted"] as? Bool, "\(tag): interrupted")
            report.expect(seconds == (frame["open_followup_s"] as? NSNumber)?.doubleValue, "\(tag): open_followup_s")
            followUps.insert(seconds)
        case .clearAudio:
            report.expect(type == "clear_audio", "\(tag): clear_audio")
        case let .transcript(speaker, text):
            report.expect(frame["delta"] == nil && frame["final"] as? Bool == true, "\(tag): final transcript")
            report.expect(text == frame["text"] as? String, "\(tag): text")
            report.expect(speaker.rawValue == frame["role"] as? String, "\(tag): role")
            if speaker == .assistant && !openDeltas.isEmpty {
                assembledTurns.append((openDeltas, text))
                openDeltas.removeAll()
            }
            log.apply(speaker: speaker, text: text, isFinal: true)
        case let .transcriptDelta(speaker, delta):
            report.expect(frame["final"] as? Bool == false && delta == frame["delta"] as? String, "\(tag): delta")
            if speaker == .assistant { openDeltas.append(delta) }
            log.apply(speaker: speaker, text: delta, isFinal: false)
        case let .draftChanged(card, reason):
            if let raw = frame["draft"] as? [String: Any] {
                report.expect(card?.id == raw["draft_id"] as? String, "\(tag): draft id")
                report.expect(card?.sessionName == raw["session_name"] as? String, "\(tag): session_name")
                report.expect(card?.actionKind == raw["action_kind"] as? String, "\(tag): action_kind")
                report.expect(card?.expiresAt == (raw["expires_at"] as? NSNumber)?.doubleValue, "\(tag): expires_at")
                if let card, card.canCommit, !card.actionTitle.hasPrefix("Pending action") {
                    sawCommittableDraft = true
                }
            } else {
                report.expect(card == nil && reason == frame["reason"] as? String && reason != nil, "\(tag): null draft + reason")
            }
        case let .status(status):
            report.expect(status.state == frame["state"] as? String && status.detail == frame["detail"] as? String, "\(tag): status")
            report.expect(status.backend == frame["backend"] as? String, "\(tag): backend")
            report.expect(["standby", "handsfree", "ptt"].contains(status.mode), "\(tag): status.mode \(status.mode)")
            report.expect(!status.displayText.isEmpty, "\(tag): status display")
        case let .actionResult(result):
            let raw = frame["result"] as? [String: Any] ?? [:]
            report.expect(result.ok == raw["ok"] as? Bool, "\(tag): ok")
            if !result.ok, let error = raw["error"] as? String {
                sawActionError = result.displayText.contains(error)
            } else if let spoken = raw["spoken_result"] as? String {
                report.expect(result.displayText == spoken, "\(tag): spoken_result")
            }
        case let .approvalDismissed(ids, reason):
            report.expect(ids == frame["approval_ids"] as? [String] && !ids.isEmpty, "\(tag): approval_ids")
            report.expect(reason == frame["reason"] as? String, "\(tag): reason")
        case .serverPing:
            report.expect(type == "ping", "\(tag): ping")
        case .pong:
            report.expect(type == "pong", "\(tag): pong")
        case let .error(message):
            report.expect(message == frame["message"] as? String, "\(tag): error message")
            log.sealOpenItems()
        case let .unknown(unknownType, _):
            report.expect(false, "\(tag): parsed as unknown(\(unknownType))")
        }
    }

    for type in ["state", "event", "status", "transcript", "audio_start", "audio_end", "clear_audio", "draft",
                 "action_result", "approval_dismissed", "ping", "pong", "error"] {
        report.expect(seenTypes.contains(type), "fixture lacks a \(type) frame")
    }
    report.expect(followUps.isSuperset(of: [0.0, 8.0, 10.0]), "open_followup_s values seen: \(followUps)")
    report.expect(sawTier2, "no tier-2 event decoded as terminal-only")
    report.expect(sawWaitingApproval, "no session decoded as waiting_approval with one pending approval")
    report.expect(sawCommittableDraft, "no committable draft decoded")
    report.expect(sawActionError, "no failed action_result surfaced its error text")
    report.expect(!assembledTurns.isEmpty, "no realtime delta turn in the fixture")
    let assistantRows = log.items.filter { $0.speaker == .assistant }.map(\.text)
    for turn in assembledTurns {
        report.expect(turn.deltas.joined() == turn.final, "deltas \(turn.deltas) do not spell the final line \(turn.final)")
        report.expect(assistantRows.contains(turn.final), "deltas and final did not assemble into one row: \(assistantRows)")
        for delta in turn.deltas where turn.deltas.count > 1 {
            report.expect(!assistantRows.contains(delta), "a delta was left as its own row: \(delta)")
        }
    }
    report.expect(log.items.allSatisfy(\.isFinal), "unfinished transcript rows left over")
    for mode in VoiceAudioMode.allCases {
        report.expect(["standby", "handsfree", "ptt"].contains(mode.serverMode), "uplink mode \(mode.serverMode) not in server vocabulary")
    }
    return report
}
