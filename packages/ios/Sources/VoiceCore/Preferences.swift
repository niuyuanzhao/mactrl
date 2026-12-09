import Foundation

/// Key-value persistence used for settings and soak reports; `UserDefaults` is the production store.
public protocol VoiceKeyValueStore: AnyObject {
    func string(forKey key: String) -> String?
    func data(forKey key: String) -> Data?
    func set(_ value: Any?, forKey key: String)
    func removeObject(forKey key: String)
}

extension UserDefaults: VoiceKeyValueStore {}

/// Persistent keys; unchanged from earlier builds so an in-place reinstall keeps settings and reports.
public enum VoicePreferenceKey {
    public static let endpointURL = "voicecopilot.pref.endpoint_url"
    public static let audioMode = "voicecopilot.pref.audio_mode"
    public static let optionalCookie = "voicecopilot.pref.optional_cookie"
    public static let activeSoakReport = "voicecopilot.soak.active_report.v1"
    public static let previousSoakReport = "voicecopilot.soak.previous_report.v1"
}
