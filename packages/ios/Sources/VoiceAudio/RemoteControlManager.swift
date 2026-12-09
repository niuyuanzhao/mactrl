import Foundation
import VoiceCore
#if os(iOS)
import MediaPlayer
#endif

/// Hands-free intent produced by a headset, steering-wheel or lock-screen media key.
public enum RemoteCommandIntent: Equatable, Sendable {
    /// Play/Pause toggle: open or close the mic.
    case toggleMic
    /// Discrete Play: open the mic (no-op while already capturing).
    case startMic
    /// Discrete Pause: close the mic or stop the announcement; never opens the mic.
    case pause
    /// Next Track: barge in on the current announcement.
    case bargeIn

    public var logText: String {
        switch self {
        case .toggleMic: return VoiceL10n.string("Remote key: Play/Pause -> toggle mic")
        case .startMic: return VoiceL10n.string("Remote key: Play -> open mic")
        case .pause: return VoiceL10n.string("Remote key: Pause -> close mic / stop announcement (never opens the mic)")
        case .bargeIn: return VoiceL10n.string("Remote key: Next Track -> barge in")
        }
    }
}

/// Lock-screen and CarPlay Now Playing card content.
public struct NowPlayingContent: Equatable, Sendable {
    public static let albumTitle = "VoiceCopilot"

    public let title: String
    public let subtitle: String
    public let elapsedSeconds: Double
    /// 1 while capturing, speaking or soaking (the card shows pause, so the next key press is Pause);
    /// 0 when idle (the card shows play, so the next key press is Play and opens the mic).
    public let playbackRate: Double

    /// Build the card: soak progress first, then a pending draft, a terminal-only alert, the focused session.
    public static func make(
        focusedSessionName: String,
        pendingDraft: DraftCard?,
        terminalOnlyHeadline: String?,
        isMicCapturing: Bool,
        isSpeaking: Bool,
        connectedSeconds: TimeInterval?,
        soakElapsedSeconds: TimeInterval?,
        soakStatusLabel: String?
    ) -> NowPlayingContent {
        let title: String
        if let soakStatusLabel {
            title = VoiceL10n.string("Soak test: %@", soakStatusLabel)
        } else if let draft = pendingDraft {
            title = VoiceL10n.string("[Confirm] %@ · %@", draft.actionTitle, draft.sessionName)
        } else if let terminalOnlyHeadline, !terminalOnlyHeadline.isEmpty {
            title = VoiceL10n.string("[Terminal only] %@", terminalOnlyHeadline)
        } else {
            title = focusedSessionName.isEmpty ? VoiceL10n.string("Workspace voice copilot") : focusedSessionName
        }

        var subtitle: String
        if isSpeaking {
            subtitle = VoiceL10n.string("NowPlaying|Speaking")
        } else if isMicCapturing {
            subtitle = VoiceL10n.string("NowPlaying|Listening")
        } else if connectedSeconds != nil {
            subtitle = VoiceL10n.string("NowPlaying|Standing by")
        } else {
            subtitle = VoiceL10n.string("NowPlaying|Disconnected")
        }
        if let connectedSeconds {
            subtitle += VoiceL10n.string(" · connected %@", ElapsedTime.format(connectedSeconds, style: .clock))
        }
        let active = isMicCapturing || isSpeaking || soakElapsedSeconds != nil
        return NowPlayingContent(
            title: title,
            subtitle: subtitle,
            elapsedSeconds: soakElapsedSeconds ?? connectedSeconds ?? 0,
            playbackRate: active ? 1 : 0
        )
    }
}

/// `MPRemoteCommandCenter` and `MPNowPlayingInfoCenter` integration.
///
/// The latest card is mirrored in `nowPlaying` on every platform; only iOS writes system media state.
@MainActor
public final class RemoteControlManager {
    public private(set) var nowPlaying: NowPlayingContent?
    public private(set) var isInstalled = false

    #if os(iOS)
    private var targets: [(MPRemoteCommand, Any)] = []
    #endif

    public init() {}

    /// Publish the card to the lock screen and CarPlay.
    public func updateNowPlaying(_ content: NowPlayingContent) {
        nowPlaying = content
        #if os(iOS)
        MPNowPlayingInfoCenter.default().nowPlayingInfo = [
            MPMediaItemPropertyTitle: content.title,
            MPMediaItemPropertyArtist: content.subtitle,
            MPMediaItemPropertyAlbumTitle: NowPlayingContent.albumTitle,
            MPNowPlayingInfoPropertyIsLiveStream: true,
            MPNowPlayingInfoPropertyElapsedPlaybackTime: content.elapsedSeconds,
            MPNowPlayingInfoPropertyPlaybackRate: content.playbackRate,
        ]
        #endif
    }

    public func clearNowPlaying() {
        nowPlaying = nil
        #if os(iOS)
        MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
        #endif
    }

    #if os(iOS)
    /// Register toggle, play, pause and next-track handlers; seek, skip and previous-track stay disabled.
    public func install(onIntent: @escaping @MainActor (RemoteCommandIntent) -> Void) {
        guard !isInstalled else { return }
        isInstalled = true
        let center = MPRemoteCommandCenter.shared()
        let bindings: [(MPRemoteCommand, RemoteCommandIntent)] = [
            (center.togglePlayPauseCommand, .toggleMic),
            (center.playCommand, .startMic),
            (center.pauseCommand, .pause),
            (center.nextTrackCommand, .bargeIn),
        ]
        for (command, intent) in bindings {
            command.isEnabled = true
            let token = command.addTarget { _ in
                DispatchQueue.main.async {
                    MainActor.assumeIsolated { onIntent(intent) }
                }
                return .success
            }
            targets.append((command, token))
        }
        center.previousTrackCommand.isEnabled = false
        center.changePlaybackPositionCommand.isEnabled = false
        center.skipForwardCommand.isEnabled = false
        center.skipBackwardCommand.isEnabled = false
    }

    public func uninstall() {
        guard isInstalled else { return }
        isInstalled = false
        for (command, token) in targets {
            command.removeTarget(token)
        }
        targets.removeAll()
        clearNowPlaying()
    }
    #endif
}
