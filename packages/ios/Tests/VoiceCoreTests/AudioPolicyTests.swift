import Foundation
import Testing
@testable import VoiceAudio
import VoiceCore

@Suite(.timeLimit(.minutes(1)))
struct AudioPolicyTests {
    @Test
    func sessionPolicySelectsCategoryModeAndOptions() {
        #expect(AudioSessionConfiguration.resolve(mode: .handsFree, recordRequested: false) == .handsFree)
        #expect(AudioSessionConfiguration.resolve(mode: .handsFree, recordRequested: true) == .handsFree)
        #expect(AudioSessionConfiguration.resolve(mode: .companion, recordRequested: false) == .companionPlayback)
        #expect(AudioSessionConfiguration.resolve(mode: .companion, recordRequested: true) == .handsFree)
        #expect(AudioSessionConfiguration.handsFree.category == .playAndRecord)
        #expect(AudioSessionConfiguration.handsFree.mode == .voiceChat)
        #expect(AudioSessionConfiguration.handsFree.options == [.allowBluetoothHFP, .allowBluetoothA2DP, .defaultToSpeaker])
        #expect(AudioSessionConfiguration.handsFree.needsInput)
        #expect(AudioSessionConfiguration.companionPlayback.category == .playback)
        #expect(AudioSessionConfiguration.companionPlayback.mode == .spokenAudio)
        #expect(AudioSessionConfiguration.companionPlayback.options == [.mixWithOthers, .duckOthers])
        #expect(!AudioSessionConfiguration.companionPlayback.needsInput)
    }

    @Test
    func interruptionPausesAndResumesOnlyWhenAllowedAndWanted() {
        var machine = AudioRecoveryMachine()
        #expect(machine.interruptionBegan() == .pauseEngine)
        #expect(machine.isInterrupted && machine.counters.interruptionCount == 1)
        #expect(machine.interruptionEnded(shouldResume: true, keepSessionAlive: true) == .resumeAfterInterruption)
        #expect(!machine.isInterrupted)
        machine.recordInterruptionResume(succeeded: true)
        _ = machine.interruptionBegan()
        #expect(machine.interruptionEnded(shouldResume: false, keepSessionAlive: true) == AudioRecoveryStep.none)
        _ = machine.interruptionBegan()
        #expect(machine.interruptionEnded(shouldResume: true, keepSessionAlive: false) == AudioRecoveryStep.none)
        machine.recordInterruptionResume(succeeded: false)
        #expect(machine.counters.interruptionCount == 3)
        #expect(machine.counters.interruptionResumeSuccessCount == 1)
        #expect(machine.counters.interruptionResumeFailureCount == 1)
    }

    @Test
    func routeChangesRebuildOnlyForDeviceChangesOutsideInterruptions() {
        let rebuilds: [AudioRouteChange] = [.newDeviceAvailable, .oldDeviceUnavailable, .override, .wakeFromSleep, .routeConfigurationChange]
        let ignored: [AudioRouteChange] = [.categoryChange, .noSuitableRouteForCategory, .unknown, .other(99)]
        var machine = AudioRecoveryMachine()
        for change in rebuilds {
            #expect(machine.routeChanged(change, keepSessionAlive: true) == .rebuildEngine(reason: "route_change_\(change.label)"))
            #expect(machine.routeChanged(change, keepSessionAlive: false) == AudioRecoveryStep.none)
        }
        for change in ignored {
            #expect(machine.routeChanged(change, keepSessionAlive: true) == AudioRecoveryStep.none)
        }
        _ = machine.interruptionBegan()
        #expect(machine.routeChanged(.newDeviceAvailable, keepSessionAlive: true) == AudioRecoveryStep.none)
        #expect(machine.counters.routeChangeCount == rebuilds.count * 2 + ignored.count + 1)
        #expect(AudioRouteChange.other(99).label == "other_99")
    }

    @Test
    func mediaServicesResetAlwaysTearsDown() {
        var machine = AudioRecoveryMachine()
        #expect(machine.mediaServicesReset(keepSessionAlive: true) == .resetEngine(rebuild: true))
        #expect(machine.mediaServicesReset(keepSessionAlive: false) == .resetEngine(rebuild: false))
        #expect(machine.counters.mediaResetCount == 2)
    }

    @Test
    func pcmDecodingIsLittleEndianAndIgnoresTrailingByte() {
        let samples = PCM16.floatSamples(fromLittleEndian: Data([0x00, 0x80, 0xFF, 0x7F, 0x00, 0x00, 0x01]))
        #expect(samples == [-1, Float(32_767) / 32_768, 0])
        #expect(PCM16.floatSamples(fromLittleEndian: Data([0x01])).isEmpty)
    }

    @Test
    func softChimeIsEnvelopedAndBounded() {
        let chime = PCM16.softChime(frequency: 660, durationSeconds: 0.14, amplitude: 0.06)
        #expect(chime.count == 3_360 * 2)
        let samples = PCM16.floatSamples(fromLittleEndian: chime)
        #expect(samples.first == 0)
        #expect(samples.allSatisfy { abs($0) <= 0.0601 })
        #expect(samples.contains { abs($0) > 0.05 })
        #expect(PCM16.softChime(durationSeconds: 0).count == 2)
    }

    @Test
    func captureChunkerEmitsFortyToSixtyMillisecondFrames() {
        var chunker = PCM16ChunkAccumulator()
        #expect(chunker.append(Data(count: 1_000)).isEmpty)
        #expect(chunker.pendingByteCount == 1_000)
        let chunks = chunker.append(Data(count: 1_000))
        #expect(chunks.map(\.count) == [2_000])
        #expect(chunker.pendingByteCount == 0)
        let large = chunker.append(Data(count: 7_000))
        #expect(large.map(\.count) == [2_880, 2_880])
        #expect(chunker.pendingByteCount == 1_240)
        chunker.reset()
        #expect(chunker.pendingByteCount == 0)
        var ordered = PCM16ChunkAccumulator()
        let bytes = Data((0..<5_760).map { UInt8($0 % 251) })
        #expect(ordered.append(bytes).reduce(Data(), +) == bytes)
    }

    @Test
    func nowPlayingCardPriorityAndRate() {
        let idle = NowPlayingContent.make(
            focusedSessionName: "", pendingDraft: nil, terminalOnlyHeadline: nil, isMicCapturing: false,
            isSpeaking: false, connectedSeconds: nil, soakElapsedSeconds: nil, soakStatusLabel: nil
        )
        #expect(idle == NowPlayingContent(title: "Workspace voice copilot", subtitle: "Disconnected", elapsedSeconds: 0, playbackRate: 0))
        let connected = NowPlayingContent.make(
            focusedSessionName: "Focus: alpha", pendingDraft: nil, terminalOnlyHeadline: "", isMicCapturing: true,
            isSpeaking: false, connectedSeconds: 65, soakElapsedSeconds: nil, soakStatusLabel: nil
        )
        #expect(connected == NowPlayingContent(title: "Focus: alpha", subtitle: "Listening · connected 01:05", elapsedSeconds: 65, playbackRate: 1))
        let terminal = NowPlayingContent.make(
            focusedSessionName: "Focus: alpha", pendingDraft: nil, terminalOnlyHeadline: "Push needs the terminal",
            isMicCapturing: false, isSpeaking: true, connectedSeconds: 3_600, soakElapsedSeconds: nil, soakStatusLabel: nil
        )
        #expect(terminal.title == "[Terminal only] Push needs the terminal")
        #expect(terminal.subtitle == "Speaking · connected 1:00:00")
        let soak = NowPlayingContent.make(
            focusedSessionName: "x", pendingDraft: nil, terminalOnlyHeadline: "y", isMicCapturing: false,
            isSpeaking: false, connectedSeconds: 10, soakElapsedSeconds: 42, soakStatusLabel: "42s / 60 min"
        )
        #expect(soak.title == "Soak test: 42s / 60 min" && soak.elapsedSeconds == 42 && soak.playbackRate == 1)
        #expect(soak.subtitle == "Standing by · connected 00:10")
    }

    @Test
    func remoteIntentsDescribeTheirAction() {
        #expect(RemoteCommandIntent.pause.logText.contains("never opens the mic"))
        #expect(RemoteCommandIntent.bargeIn.logText.contains("Next Track"))
    }

    @MainActor
    @Test
    func remoteControlMirrorsTheLastCard() {
        let remote = RemoteControlManager()
        let card = NowPlayingContent(title: "t", subtitle: "s", elapsedSeconds: 1, playbackRate: 0)
        remote.updateNowPlaying(card)
        #expect(remote.nowPlaying == card)
        remote.updateNowPlaying(nil)
        #expect(remote.nowPlaying == nil)
        #expect(!remote.isInstalled)
    }
}
