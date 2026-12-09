import Foundation
import Testing
@testable import VoiceCore

@MainActor
@Suite(.timeLimit(.minutes(1)))
struct WebSocketClientTests {
    private func makeClient(_ log: TransportLog, _ sleeper: ManualSleeper) -> VoiceWebSocketClient {
        VoiceWebSocketClient(makeTransport: log.factory, sleep: sleeper.sleep, now: { Date(timeIntervalSince1970: 1_000) })
    }

    @Test
    func handshakeCarriesOriginUserAgentAndCookieThenSendsHello() async throws {
        let log = TransportLog()
        let client = makeClient(log, ManualSleeper())
        var connected = 0
        client.onConnected = { connected += 1 }
        client.connect(rawBaseURL: "host.example:8850", mode: .companion, optionalCookie: "  workspace_user=abc  ")

        let transport = try #require(log.last)
        #expect(transport.request.url?.absoluteString == "wss://host.example:8850/ws/voice")
        #expect(transport.request.value(forHTTPHeaderField: "Origin") == "https://host.example:8850")
        #expect(transport.request.value(forHTTPHeaderField: "User-Agent") == "VoiceCopilot-iOS/1.0")
        #expect(transport.request.value(forHTTPHeaderField: "Cookie") == "workspace_user=abc")
        #expect(transport.request.timeoutInterval == 20)
        #expect(client.connectionState == .connecting)
        #expect(client.lastOriginHeader == "https://host.example:8850")

        transport.emit(.opened)
        await waitUntil("connected") { client.connectionState == .connected }
        #expect(transport.sentCommands == [["type": "hello", "client": "ios-voice-copilot", "mode": "ptt"]])
        #expect(connected == 1)
        #expect(client.connectedSince == Date(timeIntervalSince1970: 1_000))
    }

    @Test
    func blankCookieIsOmittedAndInvalidAddressFailsWithoutSocket() {
        let log = TransportLog()
        let client = makeClient(log, ManualSleeper())
        client.connect(rawBaseURL: "ftp://host.example", mode: .handsFree)
        #expect(log.transports.isEmpty)
        #expect(client.connectionState == .failed("Invalid address; enter something like https://<host>:8850"))
        client.connect(rawBaseURL: "https://host.example:8850", mode: .handsFree, optionalCookie: "   ")
        #expect(log.last?.request.value(forHTTPHeaderField: "Cookie") == nil)
    }

    @Test
    func framesAreDecodedAndAudioIsCounted() async throws {
        let log = TransportLog()
        let client = makeClient(log, ManualSleeper())
        var messages: [VoiceServerMessage] = []
        var audio: [Data] = []
        client.onMessage = { messages.append($0) }
        client.onBinaryAudio = { audio.append($0) }
        client.connect(rawBaseURL: "https://host.example:8850", mode: .handsFree)
        let transport = try #require(log.last)
        transport.emit(.opened)
        transport.emit(.frame(.text(#"{"type":"clear_audio"}"#)))
        transport.emit(.frame(.binary(Data([1, 0, 2, 0]))))
        transport.emit(.frame(.text(#"{"type":"pong","ts":1}"#)))
        await waitUntil("frames") { messages.count == 2 && audio.count == 1 }
        #expect(messages == [.clearAudio, .pong])
        #expect(client.receivedAudioFramesCount == 1)

        client.sendPCM16Audio(Data([0, 1]))
        client.sendPCM16Audio(Data())
        await waitUntil("audio send counted") { client.sentAudioFramesCount == 1 }
        #expect(transport.sent.last == .binary(Data([0, 1])))
        #expect(transport.sent.count == 2)
    }

    @Test
    func failuresReconnectWithExponentialBackoff() async throws {
        let log = TransportLog()
        let sleeper = ManualSleeper()
        let client = makeClient(log, sleeper)
        var disconnects: [String?] = []
        client.onDisconnected = { disconnects.append($0) }
        client.connect(rawBaseURL: "https://host.example:8850", mode: .handsFree)

        let expectedDelays: [Double] = [1, 2, 4, 8, 15, 15]
        for (index, delay) in expectedDelays.enumerated() {
            let transport = try #require(log.last)
            transport.emit(.failed("network down"))
            await waitUntil("reconnecting \(index + 1)") {
                client.connectionState == .reconnecting(attempt: index + 1, nextDelaySeconds: delay)
            }
            #expect(transport.closed?.code == 1006)
            let duration = Duration.milliseconds(Int64(delay * 1000))
            await waitUntil("sleep \(delay)") { sleeper.pending.contains(duration) }
            sleeper.fire(duration)
            await waitUntil("attempt \(index + 2)") { log.transports.count == index + 2 }
        }
        #expect(disconnects.count == expectedDelays.count)
        #expect(disconnects.first == "network down")

        // A successful open resets the backoff.
        try #require(log.last).emit(.opened)
        await waitUntil("connected") { client.connectionState == .connected }
        try #require(log.last).emit(.closed(code: 1001, reason: nil))
        await waitUntil("reset backoff") { client.connectionState == .reconnecting(attempt: 1, nextDelaySeconds: 1) }
        #expect(disconnects.last == "Connection closed (code=1001)")
        #expect(VoiceWebSocketClient.reconnectDelay(attempt: 0) == 1)
        #expect(VoiceWebSocketClient.reconnectDelay(attempt: 30) == 15)
    }

    @Test(arguments: [4401, 4403])
    func authAndOriginRejectionStopReconnecting(code: Int) async throws {
        let log = TransportLog()
        let sleeper = ManualSleeper()
        let client = makeClient(log, sleeper)
        var disconnects: [String?] = []
        client.onDisconnected = { disconnects.append($0) }
        client.connect(rawBaseURL: "https://host.example:8850", mode: .handsFree)
        let transport = try #require(log.last)
        transport.emit(.opened)
        transport.emit(.closed(code: code, reason: "denied"))
        await waitUntil("failed") {
            if case .failed = client.connectionState { return true }
            return false
        }
        let hint = code == 4403 ? "Origin (4403)" : "authentication (4401)"
        guard case let .failed(message) = client.connectionState else { return }
        #expect(message.contains(hint))
        #expect(disconnects == [message])
        #expect(transport.closed?.code == 1000)
        await drainMainActor()
        #expect(log.transports.count == 1)
        #expect(!sleeper.pending.contains(.seconds(1)))
    }

    @Test
    func heartbeatSendsApplicationAndProtocolPings() async throws {
        let log = TransportLog()
        let sleeper = ManualSleeper()
        let client = makeClient(log, sleeper)
        client.connect(rawBaseURL: "https://host.example:8850", mode: .handsFree)
        let transport = try #require(log.last)
        transport.emit(.opened)
        await waitUntil("ping timer armed") { sleeper.pending.contains(.seconds(20)) }
        sleeper.fire(.seconds(20))
        await waitUntil("ping sent") { transport.pings == 1 }
        #expect(transport.sentTypes == ["hello", "ping"])
        await waitUntil("ping timer re-armed") { sleeper.pending.contains(.seconds(20)) }
        _ = client
    }

    @Test
    func disconnectCancelsReconnectAndIgnoresLateEvents() async throws {
        let log = TransportLog()
        let sleeper = ManualSleeper()
        let client = makeClient(log, sleeper)
        var messages = 0
        client.onMessage = { _ in messages += 1 }
        client.connect(rawBaseURL: "https://host.example:8850", mode: .handsFree)
        let first = try #require(log.last)
        first.emit(.failed("drop"))
        await waitUntil("backoff armed") { sleeper.pending.contains(.seconds(1)) }
        client.disconnect()
        #expect(client.connectionState == .disconnected)
        await waitUntil("backoff cancelled") { sleeper.pending.isEmpty }
        #expect(log.transports.count == 1)

        client.connect(rawBaseURL: "https://host.example:8850", mode: .handsFree)
        let second = try #require(log.last)
        client.disconnect()
        #expect(second.closed?.code == 1000 && second.closed?.reason == "client_disconnect")
        second.emit(.frame(.text(#"{"type":"pong"}"#)))
        await drainMainActor()
        #expect(messages == 0)
        client.send(.ping)
        #expect(second.sent.isEmpty)
    }

    @Test
    func failedSendTriggersReconnect() async throws {
        let log = TransportLog()
        let sleeper = ManualSleeper()
        let client = makeClient(log, sleeper)
        var reasons: [String?] = []
        client.onDisconnected = { reasons.append($0) }
        client.connect(rawBaseURL: "https://host.example:8850", mode: .handsFree)
        let transport = try #require(log.last)
        transport.emit(.opened)
        await waitUntil("connected") { client.connectionState == .connected }
        transport.failSends = true
        client.send(.micStart)
        await waitUntil("reconnecting") { client.connectionState == .reconnecting(attempt: 1, nextDelaySeconds: 1) }
        #expect(reasons == ["Command send failed: fake send failure"])
        #expect(client.connectedSince == nil)
    }

    @Test
    func setModeAndHelloUpdateTheModeSentOnReconnect() async throws {
        let log = TransportLog()
        let sleeper = ManualSleeper()
        let client = makeClient(log, sleeper)
        client.connect(rawBaseURL: "https://host.example:8850", mode: .handsFree)
        let first = try #require(log.last)
        first.emit(.opened)
        await waitUntil("connected") { client.connectionState == .connected }
        client.send(.setMode(.companion))
        first.emit(.failed("drop"))
        await waitUntil("backoff") { sleeper.pending.contains(.seconds(1)) }
        sleeper.fire(.seconds(1))
        await waitUntil("second attempt") { log.transports.count == 2 }
        let second = try #require(log.last)
        second.emit(.opened)
        await waitUntil("hello") { !second.sentCommands.isEmpty }
        #expect(second.sentCommands.first == ["type": "hello", "client": "ios-voice-copilot", "mode": "ptt"])
    }
}
