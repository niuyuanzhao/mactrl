import Foundation
import Testing
@testable import VoiceCore

@Suite struct LocalizationTests {
    private static let specifier = try! NSRegularExpression(
        pattern: "%(?:\\d+\\$)?[-+ #0]*\\d*(?:\\.\\d+)?(?:ll|l|h)?[@dDuUxXoOfFeEgGcCsSpaA%]"
    )

    private static func specifiers(_ text: String) -> [String] {
        let range = NSRange(text.startIndex..., in: text)
        return specifier.matches(in: text, range: range).map { (text as NSString).substring(with: $0.range) }.sorted()
    }

    private func entries(language: String) throws -> [String: String] {
        let url = try #require(Bundle.module.url(forResource: "Localizable", withExtension: "strings",
                                                  subdirectory: nil, localization: language))
        let data = try Data(contentsOf: url)
        return try #require(PropertyListSerialization.propertyList(from: data, format: nil) as? [String: String])
    }

    @Test func everyKeyExistsInBothTablesWithMatchingFormatSpecifiers() throws {
        let english = try entries(language: "en")
        let chinese = try entries(language: "zh-Hans")
        #expect(english.count > 150)
        #expect(Set(english.keys) == Set(chinese.keys))
        for (key, value) in english {
            #expect(Self.specifiers(value) == Self.specifiers(chinese[key] ?? ""), "format mismatch for \(key)")
        }
    }

    @Test func forcedChineseShowsTheLegacyText() {
        #expect(VoiceL10n.localized("Connect", language: "zh-Hans") == "连接")
        #expect(VoiceL10n.localized("Standing by", language: "zh-Hans") == "待命")
        #expect(VoiceL10n.localized("Lock-screen soak test", language: "zh-Hans") == "M0-1 锁屏浸泡自检")
        #expect(VoiceL10n.localized("Server staged a draft: %@ (%@)", language: "zh-Hans", arguments: ["给会话发消息", "repo"])
                == "服务端生成草稿：给会话发消息（repo）")
        #expect(VoiceL10n.localized("NowPlaying|Listening", language: "zh-Hans") == "正在收音")
        #expect(VoiceL10n.localized("Listening", language: "zh-Hans") == "正在聆听")
        #expect(ElapsedTime.formatted(3_725, style: .units, language: "zh-Hans") == "1小时02分05秒")
        #expect(ElapsedTime.formatted(65, style: .units, language: "zh-Hans") == "01分05秒")
    }

    @Test func englishIsTheDefaultAndContextKeysResolveToPlainText() {
        #expect(VoiceL10n.localized("Connect", language: "en") == "Connect")
        #expect(VoiceL10n.localized("NowPlaying|Listening", language: "en") == "Listening")
        #expect(VoiceL10n.string("Connection|Disconnected") == "Disconnected")
        #expect(VoiceL10n.localized("%lld active sessions", language: "en", arguments: [Int64(3)]) == "3 active sessions")
        // An unknown language falls back to English rather than showing raw keys.
        #expect(VoiceL10n.localized("NowPlaying|Speaking", language: "fr") == "Speaking")
        #expect(ElapsedTime.formatted(65.4, style: .units, language: "en") == "1m 5s")
    }
}
