import Foundation
import VoiceCore

/// Conversions for the 24 kHz mono PCM16 little-endian wire format.
public enum PCM16 {
    /// Float samples in [-1, 1); a trailing odd byte is ignored.
    public static func floatSamples(fromLittleEndian data: Data) -> [Float] {
        let frameCount = data.count / VoiceAudioFormat.bytesPerSample
        guard frameCount > 0 else { return [] }
        return data.withUnsafeBytes { bytes in
            (0..<frameCount).map { index in
                let bits = bytes.loadUnaligned(fromByteOffset: index * VoiceAudioFormat.bytesPerSample, as: UInt16.self)
                return Float(Int16(bitPattern: UInt16(littleEndian: bits))) / 32_768
            }
        }
    }

    /// Short sine chime with a half-sine envelope (no clicks) for soak announcements and confirmations.
    public static func softChime(
        frequency: Double = 660, durationSeconds: Double = 0.14, amplitude: Float = 0.06,
        sampleRate: Double = Double(VoiceAudioFormat.sampleRateHz)
    ) -> Data {
        let totalFrames = max(1, Int(sampleRate * durationSeconds))
        var pcm = Data(capacity: totalFrames * VoiceAudioFormat.bytesPerSample)
        let angularFrequency = 2.0 * Double.pi * frequency
        for index in 0..<totalFrames {
            let time = Double(index) / sampleRate
            let envelope = sin(Double.pi * Double(index) / Double(totalFrames))
            let sample = max(-1.0, min(1.0, sin(angularFrequency * time) * Double(amplitude) * envelope))
            withUnsafeBytes(of: Int16(sample * 32_767).littleEndian) { pcm.append(contentsOf: $0) }
        }
        return pcm
    }
}

/// Re-chunks converted capture PCM into 40-60 ms uplink frames (960-1440 samples at 24 kHz).
public struct PCM16ChunkAccumulator: Sendable {
    public static let targetChunkFrames = 960
    public static let maxChunkFrames = 1_440

    private var pending = Data()

    public init() {}

    /// Buffered bytes not yet emitted.
    public var pendingByteCount: Int { pending.count }

    /// Append converted PCM and return every complete chunk.
    public mutating func append(_ data: Data) -> [Data] {
        pending.append(data)
        let targetBytes = Self.targetChunkFrames * VoiceAudioFormat.bytesPerSample
        let maxBytes = Self.maxChunkFrames * VoiceAudioFormat.bytesPerSample
        var chunks: [Data] = []
        while pending.count >= targetBytes {
            let sliceSize = min(pending.count, maxBytes)
            chunks.append(Data(pending.prefix(sliceSize)))
            pending.removeFirst(sliceSize)
        }
        return chunks
    }

    public mutating func reset() {
        pending.removeAll(keepingCapacity: true)
    }
}
