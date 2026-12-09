import Foundation

extension Array {
    /// Append and drop the oldest elements beyond `capacity`.
    public mutating func appendBounded(_ element: Element, capacity: Int) {
        append(element)
        if count > capacity {
            removeFirst(count - capacity)
        }
    }
}

/// One live-caption row.
public struct TranscriptItem: Identifiable, Equatable, Sendable {
    public enum Speaker: String, Codable, Sendable {
        case user
        case assistant
    }

    public let id: String
    public let speaker: Speaker
    public var text: String
    public var isFinal: Bool
    public let timestamp: Date

    public init(
        id: String = UUID().uuidString, speaker: Speaker, text: String, isFinal: Bool = true, timestamp: Date = Date()
    ) {
        self.id = id
        self.speaker = speaker
        self.text = text
        self.isFinal = isFinal
        self.timestamp = timestamp
    }
}

/// Live-caption assembly that follows the server's output order.
///
/// - Realtime replies stream `{"role":"assistant","delta":...,"final":false}` and end with one
///   `{"role":"assistant","text":<full line>,"final":true}` that replaces the partial row.
/// - Fallback replies, announcements, action results and user lines arrive only as final lines.
/// - A user transcription can arrive in the middle of assistant deltas, so a delta extends the last
///   open row of the same speaker rather than the last row.
/// - After a disconnect or an `error` frame the server sends no final line; `sealOpenItems()` closes
///   partial rows so the next turn cannot continue them.
public struct TranscriptLog: Equatable, Sendable {
    public private(set) var items: [TranscriptItem] = []
    public let capacity: Int

    public init(capacity: Int = 80) {
        self.capacity = capacity
    }

    public mutating func applyDelta(speaker: TranscriptItem.Speaker, delta: String) {
        guard !delta.isEmpty else { return }
        if let index = items.lastIndex(where: { $0.speaker == speaker && !$0.isFinal }) {
            items[index].text += delta
        } else {
            items.appendBounded(TranscriptItem(speaker: speaker, text: delta, isFinal: false), capacity: capacity)
        }
    }

    public mutating func applyFinal(speaker: TranscriptItem.Speaker, text: String) {
        guard !text.isEmpty else { return }
        if let index = items.lastIndex(where: { $0.speaker == speaker && !$0.isFinal }) {
            items[index].text = text
            items[index].isFinal = true
        } else {
            items.appendBounded(TranscriptItem(speaker: speaker, text: text, isFinal: true), capacity: capacity)
        }
    }

    public mutating func sealOpenItems() {
        for index in items.indices where !items[index].isFinal {
            items[index].isFinal = true
        }
    }
}

/// One row of the client-side event log shown in settings.
public struct VoiceEvent: Identifiable, Equatable, Sendable {
    public let id: String
    public let kind: String
    public let sessionId: String?
    public let message: String
    public let timestamp: Date

    public init(
        id: String = UUID().uuidString, kind: String, sessionId: String? = nil, message: String, timestamp: Date = Date()
    ) {
        self.id = id
        self.kind = kind
        self.sessionId = sessionId
        self.message = message
        self.timestamp = timestamp
    }
}
