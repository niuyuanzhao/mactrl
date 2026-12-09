import Foundation
import Testing
import VoiceAudio
import VoiceCore
@testable import VoiceDiagnostics

@MainActor
@Suite(.timeLimit(.minutes(1)))
struct SoakTests {
    private final class Clock {
        var uptime: TimeInterval = 100
        var wall = Date(timeIntervalSince1970: 1_800_000_000)

        func advance(_ seconds: TimeInterval) {
            uptime += seconds
            wall = wall.addingTimeInterval(seconds)
        }
    }

    private func makeSoak(
        audio: FakeAudio, store: InMemoryStore, clock: Clock, sleeper: ManualSleeper = ManualSleeper(),
        pasteboard: @escaping @MainActor (String) -> Bool = { _ in true }
    ) -> SoakTestController {
        SoakTestController(
            audio: audio, store: store, uptime: { clock.uptime }, now: { clock.wall },
            sleep: sleeper.sleep, copyToPasteboard: pasteboard
        )
    }

    @Test
    func heartbeatsPersistAndTrackGapsCountersAndTarget() async throws {
        let audio = FakeAudio()
        let store = InMemoryStore()
        let clock = Clock()
        let sleeper = ManualSleeper()
        let soak = makeSoak(audio: audio, store: store, clock: clock, sleeper: sleeper)
        soak.chimeIntervalSeconds = 10
        soak.startSoak(mode: .companion, targetSeconds: 20)

        #expect(audio.calls == ["start(companion,capture=false,keepAlive=true)"])
        #expect(soak.isRunning)
        var report = try #require(soak.activeReport)
        #expect(report.audioMode == "companion" && report.heartbeatCount == 1 && !report.finishedCleanly)
        #expect(report.lastHeartbeat?.note == "soak_started")
        #expect(store.data(forKey: VoicePreferenceKey.activeSoakReport) != nil)
        await waitUntil("heartbeat loop armed") { sleeper.pending.contains(.seconds(5)) }

        clock.advance(5)
        audio.counters.interruptionCount = 2
        audio.counters.routeChangeCount = 1
        sleeper.fire(.seconds(5))
        await waitUntil("second beat") { soak.activeReport?.heartbeatCount == 2 }
        report = try #require(soak.activeReport)
        #expect(report.maxGapSeconds == 5 && report.interruptionCount == 2 && report.routeChangeCount == 1)
        #expect(report.lastHeartbeat?.appState == "background" && report.lastHeartbeat?.elapsedSeconds == 5)
        #expect(audio.chimes.isEmpty)

        clock.advance(12)
        soak.heartbeatTick()
        #expect(audio.chimes == [660])
        #expect(soak.activeReport?.lastHeartbeat?.note == "periodic_chime")
        #expect(soak.activeReport?.maxGapSeconds == 12)

        clock.advance(4)
        soak.heartbeatTick()
        #expect(!soak.isRunning)
        let finished = try #require(soak.lastCompletedOrKilledReport)
        #expect(finished.finishedCleanly && finished.finishedAtISO != nil)
        #expect(finished.lastHeartbeat?.note == "target_duration_reached")
        #expect(finished.survivedSeconds == 21)
        #expect(audio.chimes == [660, 880])
        #expect(store.data(forKey: VoicePreferenceKey.activeSoakReport) == nil)
        #expect(store.data(forKey: VoicePreferenceKey.previousSoakReport) != nil)
        await waitUntil("heartbeat loop cancelled") { sleeper.pending.isEmpty }
    }

    @Test
    func killedRunIsReportedOnNextLaunch() throws {
        let audio = FakeAudio()
        let store = InMemoryStore()
        let clock = Clock()
        let first = makeSoak(audio: audio, store: store, clock: clock)
        first.startSoak(mode: .handsFree, targetSeconds: 3600)
        clock.advance(42)
        first.recordExternalNote("route changed")
        // The process dies here: nothing marks the report finished.

        let relaunched = makeSoak(audio: FakeAudio(), store: store, clock: clock)
        let killed = try #require(relaunched.lastCompletedOrKilledReport)
        #expect(!killed.finishedCleanly)
        #expect(killed.survivedSeconds == 42)
        #expect(killed.lastHeartbeat?.note == "route changed")
        #expect(relaunched.statusMessage == "The previous soak ended abnormally after 42 s (42s)")
        #expect(store.data(forKey: VoicePreferenceKey.activeSoakReport) == nil)
        #expect(store.data(forKey: VoicePreferenceKey.previousSoakReport) != nil)
        #expect(!relaunched.isRunning)

        let clean = makeSoak(audio: FakeAudio(), store: store, clock: clock)
        #expect(clean.statusMessage == "Soak test not started")
        #expect(clean.lastCompletedOrKilledReport?.runId == killed.runId)
    }

    @Test
    func reportExportsLegacyJSONKeys() throws {
        let audio = FakeAudio()
        let soak = makeSoak(audio: audio, store: InMemoryStore(), clock: Clock())
        #expect(soak.exportJSONReport() == "{\n  \"status\": \"no_soak_report_yet\"\n}")
        soak.startSoak(mode: .handsFree, targetSeconds: 60)
        soak.stopSoak(reason: "manual_stop")
        #expect(soak.statusMessage == "Soak stopped manually after 0s")
        let json = soak.exportJSONReport()
        let object = try #require(try JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any])
        let expectedKeys: Set<String> = [
            "runId", "startedAtISO", "startedAtEpoch", "startedMonotonicSeconds", "targetDurationSeconds", "audioMode",
            "periodicChimeEnabled", "finishedCleanly", "finishedAtISO", "lastHeartbeat", "heartbeatCount", "maxGapSeconds",
            "interruptionCount", "interruptionResumeSuccessCount", "interruptionResumeFailureCount", "routeChangeCount",
            "mediaResetCount", "categorySwitchRecords", "recentEvents",
        ]
        #expect(Set(object.keys) == expectedKeys)
        let heartbeat = try #require(object["lastHeartbeat"] as? [String: Any])
        #expect(Set(heartbeat.keys) == [
            "id", "seq", "wallClockISO", "epochSeconds", "monotonicSeconds", "elapsedSeconds", "engineRunning", "audioMode",
            "audioCategory", "routeSummary", "appState", "interruptionCount", "routeChangeCount", "mediaResetCount", "note",
        ])
        #expect(json.contains("\n  \"audioMode\" : \"hands_free\""))
    }

    @Test
    func probesAreRecordedAndCopyFailureIsReported() async {
        let audio = FakeAudio()
        let sleeper = ManualSleeper()
        let soak = makeSoak(audio: audio, store: InMemoryStore(), clock: Clock(), sleeper: sleeper, pasteboard: { _ in false })
        soak.startSoak(mode: .companion, targetSeconds: 600)
        audio.probeSucceeds = false
        soak.runCategorySwitchProbeNow()
        #expect(soak.statusMessage == "Mic-switch probe failed (appState=background): denied")
        #expect(soak.activeReport?.categorySwitchRecords.count == 1)
        #expect(soak.activeReport?.lastHeartbeat?.note == "probe_fail")

        soak.delayedProbeSeconds = 1
        soak.scheduleDelayedLockScreenProbe()
        #expect(soak.probeCountdownRemaining == 3)
        for remaining in [2, 1] {
            await waitUntil("countdown tick") { sleeper.pending.contains(.seconds(1)) }
            sleeper.fire(.seconds(1))
            await waitUntil("remaining \(remaining)") { soak.probeCountdownRemaining == remaining }
        }
        audio.probeSucceeds = true
        await waitUntil("last tick") { sleeper.pending.contains(.seconds(1)) }
        sleeper.fire(.seconds(1))
        await waitUntil("probe ran") { audio.calls.filter { $0.hasPrefix("probe") }.count == 2 }
        #expect(soak.probeCountdownRemaining == 0)
        #expect(soak.statusMessage.hasPrefix("Mic-switch probe succeeded (appState=background"))

        soak.copyJSONReportToPasteboard()
        #expect(soak.statusMessage == "No pasteboard is available on this platform; the report was not copied")
        soak.triggerSimulatedChimeNow()
        #expect(audio.chimes.last == 660)
        #expect(soak.activeReport?.lastHeartbeat?.note == "manual_chime")
    }

    @Test
    func recentEventsKeepNotesAndAreBounded() throws {
        let audio = FakeAudio()
        let clock = Clock()
        let soak = makeSoak(audio: audio, store: InMemoryStore(), clock: clock)
        soak.periodicChimeEnabled = false
        soak.startSoak(mode: .handsFree, targetSeconds: 100_000)
        for _ in 0..<200 {
            clock.advance(5)
            soak.heartbeatTick()
        }
        let report = try #require(soak.activeReport)
        #expect(report.heartbeatCount == 201)
        // The start note, the first 20 beats, then every 12th sequence number (24...192).
        #expect(report.recentEvents.count == 35)
        for index in 0..<100 { soak.recordExternalNote("note \(index)") }
        #expect(soak.activeReport?.recentEvents.count == SoakTestController.recentEventCapacity)
        #expect(soak.activeReport?.recentEvents.last?.note == "note 99")
        soak.stopSoak()
        soak.recordExternalNote("ignored")
        #expect(soak.lastCompletedOrKilledReport?.recentEvents.last?.note == "manual_stop")
    }
}
