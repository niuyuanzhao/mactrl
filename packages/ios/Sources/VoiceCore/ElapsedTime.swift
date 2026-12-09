import Foundation

public enum ElapsedTimeStyle: Sendable {
    case clock, units
}

public enum ElapsedTime {
    public static func format(_ seconds: Double, style: ElapsedTimeStyle) -> String {
        formatted(seconds, style: style, language: VoiceL10n.resolvedLanguage)
    }

    /// Format with an explicit UI language; non-English unit text comes from the string catalog.
    public static func formatted(_ seconds: Double, style: ElapsedTimeStyle, language: String) -> String {
        let elapsed = seconds.isFinite ? max(0, seconds).rounded(.towardZero) : 0
        let wholeSeconds = Int64(exactly: elapsed) ?? Int64.max
        if style == .units, language != "en" {
            let hours = wholeSeconds / 3600, minutes = (wholeSeconds % 3600) / 60, secs = wholeSeconds % 60
            return hours > 0
                ? VoiceL10n.localized("ElapsedTime|%lld:%02lld:%02lld", language: language, arguments: [hours, minutes, secs])
                : VoiceL10n.localized("ElapsedTime|%02lld:%02lld", language: language, arguments: [minutes, secs])
        }
        let duration = Duration.seconds(wholeSeconds)
        let locale = Locale(identifier: "en_US_POSIX")
        switch style {
        case .clock:
            let pattern: Duration.TimeFormatStyle.Pattern = wholeSeconds < 3600
                ? .minuteSecond(padMinuteToLength: 2) : .hourMinuteSecond
            return duration.formatted(.time(pattern: pattern).locale(locale))
        case .units:
            return duration.formatted(.units(allowed: [.hours, .minutes, .seconds], width: .narrow).locale(locale))
        }
    }
}
