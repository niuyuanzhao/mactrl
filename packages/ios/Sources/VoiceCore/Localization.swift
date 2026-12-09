import Foundation

/// String catalog lookup for every user-visible text of the app.
///
/// Keys are the English format strings; `en.lproj` and `zh-Hans.lproj` in this module hold the
/// tables. The language follows the device unless the app's Info.plist sets `VoiceUILanguage`
/// (build setting `VOICE_UI_LANGUAGE`), which forces one table for every screen.
public enum VoiceL10n {
    /// Info.plist key that forces the UI language (for example `zh-Hans`).
    public static let languageInfoKey = "VoiceUILanguage"

    /// Languages with a table in this module.
    public static let supportedLanguages = ["en", "zh-Hans"]

    private static let configuredLanguage: String? = {
        let raw = (Bundle.main.object(forInfoDictionaryKey: languageInfoKey) as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return raw.isEmpty ? nil : raw
    }()

    /// Language whose table the app shows: the configured override, else the device's best match.
    public static var resolvedLanguage: String {
        configuredLanguage ?? Bundle.module.preferredLocalizations.first ?? "en"
    }

    /// Look up `key` in the configured (or device) language and format it with `arguments`.
    public static func string(_ key: String, _ arguments: CVarArg...) -> String {
        localized(key, language: configuredLanguage, arguments: arguments)
    }

    /// Look up `key` in an explicit language table (nil: device preference) and format it.
    public static func localized(_ key: String, language: String?, arguments: [CVarArg] = []) -> String {
        let format = table(for: language).localizedString(forKey: key, value: nil, table: nil)
        let resolved = format == key ? englishTable.localizedString(forKey: key, value: key, table: nil) : format
        if arguments.isEmpty { return resolved }
        return String(format: resolved, locale: Locale(identifier: language ?? "en"), arguments: arguments)
    }

    /// Return the raw table of a language as `[key: format]` (used by catalog tests).
    public static func entries(language: String) -> [String: String] {
        guard let url = Bundle.module.url(forResource: "Localizable", withExtension: "strings",
                                          subdirectory: nil, localization: language),
              let dictionary = NSDictionary(contentsOf: url) as? [String: String] else { return [:] }
        return dictionary
    }

    private static var englishTable: Bundle { lproj("en") ?? Bundle.module }

    private static func table(for language: String?) -> Bundle {
        guard let language else { return Bundle.module }
        return lproj(language) ?? englishTable
    }

    private static func lproj(_ language: String) -> Bundle? {
        guard let path = Bundle.module.path(forResource: language, ofType: "lproj") else { return nil }
        return Bundle(path: path)
    }
}
