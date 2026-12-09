import Foundation
#if canImport(Observation)
import Observation
#endif

/// Connection status shown in the header.
public enum VoiceConnectionState: Equatable, Sendable {
    case disconnected
    case connecting
    case connected
    case reconnecting(attempt: Int, nextDelaySeconds: TimeInterval)
    case failed(String)

    public var label: String {
        switch self {
        case .disconnected: return VoiceL10n.string("Connection|Disconnected")
        case .connecting: return VoiceL10n.string("Connecting...")
        case .connected: return VoiceL10n.string("Connected")
        case let .reconnecting(attempt, delay):
            return VoiceL10n.string("Reconnecting (attempt %lld, %llds)", Int64(attempt), Int64(delay.rounded()))
        case let .failed(message): return VoiceL10n.string("Connection error: %@", message)
        }
    }

    public var isConnected: Bool {
        if case .connected = self { return true }
        return false
    }

    /// True while a connection attempt or reconnect backoff is already in flight.
    public var isConnectingOrReconnecting: Bool {
        switch self {
        case .connecting, .reconnecting: return true
        case .disconnected, .connected, .failed: return false
        }
    }
}

public enum WebSocketFrame: Equatable, Sendable {
    case text(String)
    case binary(Data)
}

/// Lifecycle event of one WebSocket attempt.
public enum VoiceSocketEvent: Equatable, Sendable {
    case opened
    case frame(WebSocketFrame)
    /// Peer close with its close code; terminal.
    case closed(code: Int, reason: String?)
    /// Transport failure; terminal.
    case failed(String)
}

/// One WebSocket attempt. `events` must yield in wire order and finish after a terminal event;
/// `send` and `sendPing` must transmit in call order.
public protocol VoiceSocketTransport: AnyObject, Sendable {
    var events: AsyncStream<VoiceSocketEvent> { get }
    func send(_ frame: WebSocketFrame, completion: @escaping @Sendable ((any Error)?) -> Void)
    func sendPing(completion: @escaping @Sendable ((any Error)?) -> Void)
    func close(code: Int, reason: String)
}

/// `/ws/voice` client.
///
/// - The handshake carries the same-origin `Origin` header derived from the endpoint, a fixed
///   User-Agent and an optional Cookie header.
/// - On open it sends `hello{client,mode}`; the server pushes `state` on connect and after `hello`.
/// - Every 20 s it sends an application `ping` and a protocol-level WebSocket ping.
/// - Any failure reconnects with exponential backoff from 1 s to 15 s; close codes 4401
///   (unauthenticated) and 4403 (Origin rejected) stop reconnecting and surface a configuration hint.
@MainActor
@Observable
public final class VoiceWebSocketClient {
    public typealias TransportFactory = @MainActor (URLRequest) -> any VoiceSocketTransport

    public nonisolated static let clientName = "ios-voice-copilot"
    public nonisolated static let userAgent = "VoiceCopilot-iOS/1.0"
    public nonisolated static let pingInterval: Duration = .seconds(20)
    public nonisolated static let initialReconnectDelaySeconds: TimeInterval = 1
    public nonisolated static let maxReconnectDelaySeconds: TimeInterval = 15
    public nonisolated static let requestTimeoutSeconds: TimeInterval = 20
    public nonisolated static let normalClosure = 1000
    public nonisolated static let goingAway = 1001
    public nonisolated static let abnormalClosure = 1006

    public private(set) var connectionState: VoiceConnectionState = .disconnected
    public private(set) var connectedSince: Date?
    public private(set) var lastOriginHeader = ""
    public private(set) var sentAudioFramesCount = 0
    public private(set) var receivedAudioFramesCount = 0

    @ObservationIgnored public var onMessage: ((VoiceServerMessage) -> Void)?
    @ObservationIgnored public var onBinaryAudio: ((Data) -> Void)?
    @ObservationIgnored public var onConnected: (() -> Void)?
    @ObservationIgnored public var onDisconnected: ((String?) -> Void)?

    @ObservationIgnored private let makeTransport: TransportFactory
    @ObservationIgnored private let sleep: VoiceSleep
    @ObservationIgnored private let now: @MainActor () -> Date
    @ObservationIgnored private var transport: (any VoiceSocketTransport)?
    @ObservationIgnored private var eventTask: Task<Void, Never>?
    @ObservationIgnored private var pingTask: Task<Void, Never>?
    @ObservationIgnored private var reconnectTask: Task<Void, Never>?
    @ObservationIgnored private var endpoint: VoiceEndpointURL.Resolved?
    @ObservationIgnored private var cookieHeader: String?
    @ObservationIgnored private var currentMode: VoiceAudioMode = .handsFree
    @ObservationIgnored private var shouldStayConnected = false
    @ObservationIgnored private var reconnectAttempt = 0
    @ObservationIgnored private var connectionToken: UInt64 = 0

    /// Production client backed by `URLSessionWebSocketTask`.
    public convenience init() {
        self.init(makeTransport: { URLSessionVoiceSocket(request: $0) })
    }

    public init(
        makeTransport: @escaping TransportFactory,
        sleep: @escaping VoiceSleep = systemVoiceSleep,
        now: @escaping @MainActor () -> Date = { Date() }
    ) {
        self.makeTransport = makeTransport
        self.sleep = sleep
        self.now = now
    }

    /// Exponential reconnect delay for a 1-based attempt number.
    public nonisolated static func reconnectDelay(attempt: Int) -> TimeInterval {
        let exponent = Double(max(0, attempt - 1))
        return min(maxReconnectDelaySeconds, initialReconnectDelaySeconds * pow(2.0, exponent))
    }

    // MARK: - Lifecycle

    /// Connect to the configured base address and keep reconnecting until `disconnect()`.
    public func connect(rawBaseURL: String, mode: VoiceAudioMode, optionalCookie: String? = nil) {
        guard let resolved = VoiceEndpointURL.resolve(from: rawBaseURL) else {
            connectionState = .failed(VoiceL10n.string("Invalid address; enter something like %@", VoiceEndpointURL.exampleBaseURL))
            return
        }
        endpoint = resolved
        currentMode = mode
        let cookie = optionalCookie?.trimmingCharacters(in: .whitespacesAndNewlines)
        cookieHeader = (cookie?.isEmpty == false) ? cookie : nil
        shouldStayConnected = true
        reconnectAttempt = 0
        cancelReconnect()
        openSocket()
    }

    /// Close the socket and cancel any pending reconnect.
    public func disconnect() {
        shouldStayConnected = false
        reconnectAttempt = 0
        cancelReconnect()
        stopPing()
        closeTransport(code: Self.normalClosure, reason: "client_disconnect")
        connectionState = .disconnected
        connectedSince = nil
    }

    // MARK: - Uplink

    /// Send one JSON command on the current attempt; a failed send triggers the reconnect path.
    public func send(_ command: VoiceClientCommand) {
        switch command {
        case let .hello(_, mode), let .setMode(mode): currentMode = mode
        default: break
        }
        guard let text = command.encodedText() else { return }
        transmit(.text(text), failurePrefix: VoiceL10n.string("Command send failed"), onSuccess: nil)
    }

    /// Send one 24 kHz mono PCM16 binary frame.
    public func sendPCM16Audio(_ data: Data) {
        guard !data.isEmpty else { return }
        transmit(.binary(data), failurePrefix: VoiceL10n.string("Audio uplink failed")) { [weak self] in
            self?.sentAudioFramesCount += 1
        }
    }

    private func transmit(_ frame: WebSocketFrame, failurePrefix: String, onSuccess: (@MainActor () -> Void)?) {
        guard let transport else { return }
        let token = connectionToken
        transport.send(frame) { [weak self] error in
            let message = error?.localizedDescription
            Task { @MainActor [weak self] in
                guard let self else { return }
                if let message {
                    self.handleFailure(token: token, reason: "\(failurePrefix): \(message)")
                } else if token == self.connectionToken {
                    onSuccess?()
                }
            }
        }
    }

    // MARK: - Attempts

    private func openSocket() {
        guard let endpoint else { return }
        stopPing()
        closeTransport(code: Self.goingAway, reason: "reconnect")
        connectionToken &+= 1
        let token = connectionToken

        var request = URLRequest(url: endpoint.webSocketURL)
        request.timeoutInterval = Self.requestTimeoutSeconds
        request.setValue(endpoint.originHeader, forHTTPHeaderField: "Origin")
        request.setValue(Self.userAgent, forHTTPHeaderField: "User-Agent")
        if let cookieHeader {
            request.setValue(cookieHeader, forHTTPHeaderField: "Cookie")
        }
        let transport = makeTransport(request)
        self.transport = transport
        lastOriginHeader = endpoint.originHeader
        connectionState = .connecting
        eventTask = Task { [weak self] in
            for await event in transport.events {
                guard let self, self.connectionToken == token else { return }
                self.handle(event, token: token)
            }
        }
    }

    private func handle(_ event: VoiceSocketEvent, token: UInt64) {
        switch event {
        case .opened:
            reconnectAttempt = 0
            startPing(token: token)
            send(.hello(client: Self.clientName, mode: currentMode))
            connectedSince = now()
            connectionState = .connected
            onConnected?()
        case let .frame(.text(text)):
            onMessage?(parseVoiceServerMessage(raw: text))
        case let .frame(.binary(data)):
            receivedAudioFramesCount += 1
            onBinaryAudio?(data)
        case let .closed(code, reason):
            if code == 4401 || code == 4403 {
                shouldStayConnected = false
                stopPing()
                closeTransport(code: Self.normalClosure, reason: "auth_or_origin_denied")
                let hint = code == 4403
                    ? VoiceL10n.string("The server rejected the Origin (4403); check that the address and port match")
                    : VoiceL10n.string("The server rejected authentication (4401); check Tailscale Serve or the Cookie setting")
                connectedSince = nil
                connectionState = .failed(hint)
                onDisconnected?(hint)
                return
            }
            let reasonText: String
            if let reason, !reason.isEmpty {
                reasonText = reason
            } else {
                reasonText = "code=\(code)"
            }
            handleFailure(token: token, reason: VoiceL10n.string("Connection closed (%@)", reasonText))
        case let .failed(message):
            handleFailure(token: token, reason: message)
        }
    }

    private func handleFailure(token: UInt64, reason: String) {
        guard token == connectionToken, transport != nil else { return }
        stopPing()
        closeTransport(code: Self.abnormalClosure, reason: "error")
        connectedSince = nil
        onDisconnected?(reason)
        guard shouldStayConnected else {
            connectionState = .disconnected
            return
        }
        scheduleReconnect()
    }

    private func scheduleReconnect() {
        cancelReconnect()
        reconnectAttempt += 1
        let delay = Self.reconnectDelay(attempt: reconnectAttempt)
        connectionState = .reconnecting(attempt: reconnectAttempt, nextDelaySeconds: delay)
        let token = connectionToken
        reconnectTask = scheduleOnMainActor(every: .milliseconds(Int64(delay * 1000)), sleep: sleep) { [weak self] in
            guard let self, self.shouldStayConnected, self.connectionToken == token else { return false }
            self.reconnectTask = nil
            self.openSocket()
            return false
        }
    }

    private func startPing(token: UInt64) {
        stopPing()
        pingTask = scheduleOnMainActor(every: Self.pingInterval, sleep: sleep) { [weak self] in
            guard let self, self.connectionToken == token, let transport = self.transport else { return false }
            self.send(.ping)
            transport.sendPing { [weak self] error in
                guard let error else { return }
                let message = error.localizedDescription
                Task { @MainActor [weak self] in
                    self?.handleFailure(token: token, reason: VoiceL10n.string("Heartbeat failed: %@", message))
                }
            }
            return true
        }
    }

    private func stopPing() {
        pingTask?.cancel()
        pingTask = nil
    }

    private func cancelReconnect() {
        reconnectTask?.cancel()
        reconnectTask = nil
    }

    private func closeTransport(code: Int, reason: String) {
        eventTask?.cancel()
        eventTask = nil
        transport?.close(code: code, reason: reason)
        transport = nil
    }
}

/// `URLSessionWebSocketTask` transport with the session configuration the app has always used.
public final class URLSessionVoiceSocket: NSObject, VoiceSocketTransport, URLSessionWebSocketDelegate, @unchecked Sendable {
    public static let maximumMessageSize = 8 * 1024 * 1024

    public let events: AsyncStream<VoiceSocketEvent>
    // Delegate callbacks and completion handlers run on `delegateQueue`; `lock` guards `finished`.
    private let continuation: AsyncStream<VoiceSocketEvent>.Continuation
    private let delegateQueue: OperationQueue
    private let lock = NSLock()
    private var finished = false
    private var session: URLSession?
    private var task: URLSessionWebSocketTask?

    public init(request: URLRequest) {
        (events, continuation) = AsyncStream.makeStream(of: VoiceSocketEvent.self, bufferingPolicy: .unbounded)
        delegateQueue = OperationQueue()
        delegateQueue.maxConcurrentOperationCount = 1
        super.init()
        let configuration = URLSessionConfiguration.default
        configuration.waitsForConnectivity = true
        configuration.timeoutIntervalForRequest = 20
        configuration.timeoutIntervalForResource = 0
        // Avoid a stale connection pool across Wi-Fi and cellular handovers.
        configuration.allowsCellularAccess = true
        configuration.allowsExpensiveNetworkAccess = true
        configuration.allowsConstrainedNetworkAccess = true
        let session = URLSession(configuration: configuration, delegate: self, delegateQueue: delegateQueue)
        let task = session.webSocketTask(with: request)
        task.maximumMessageSize = Self.maximumMessageSize
        self.session = session
        self.task = task
        task.resume()
        receiveNext(task)
    }

    public func send(_ frame: WebSocketFrame, completion: @escaping @Sendable ((any Error)?) -> Void) {
        guard let task = currentTask() else { return }
        switch frame {
        case let .text(text): task.send(.string(text), completionHandler: completion)
        case let .binary(data): task.send(.data(data), completionHandler: completion)
        }
    }

    public func sendPing(completion: @escaping @Sendable ((any Error)?) -> Void) {
        currentTask()?.sendPing(pongReceiveHandler: completion)
    }

    public func close(code: Int, reason: String) {
        lock.lock()
        if !finished {
            finished = true
            continuation.finish()
        }
        let task = self.task
        let session = self.session
        self.task = nil
        self.session = nil
        lock.unlock()
        let closeCode = URLSessionWebSocketTask.CloseCode(rawValue: code) ?? .normalClosure
        task?.cancel(with: closeCode, reason: reason.data(using: .utf8))
        session?.invalidateAndCancel()
    }

    public func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) {
        yield(.opened)
    }

    public func urlSession(
        _ session: URLSession, webSocketTask: URLSessionWebSocketTask,
        didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?
    ) {
        terminate(.closed(code: closeCode.rawValue, reason: reason.flatMap { String(data: $0, encoding: .utf8) }))
    }

    public func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: (any Error)?) {
        guard let error else { return }
        terminate(.failed(error.localizedDescription))
    }

    private func receiveNext(_ task: URLSessionWebSocketTask) {
        task.receive { [weak self] result in
            guard let self else { return }
            switch result {
            case let .success(.string(text)):
                self.yield(.frame(.text(text)))
                self.receiveNext(task)
            case let .success(.data(data)):
                self.yield(.frame(.binary(data)))
                self.receiveNext(task)
            case .success:
                self.receiveNext(task)
            case let .failure(error):
                // A receive that fails after a peer close reports the close code, not a generic error.
                if task.closeCode != .invalid {
                    let reason = task.closeReason.flatMap { String(data: $0, encoding: .utf8) }
                    self.terminate(.closed(code: task.closeCode.rawValue, reason: reason))
                } else {
                    self.terminate(.failed(error.localizedDescription))
                }
            }
        }
    }

    private func currentTask() -> URLSessionWebSocketTask? {
        lock.lock()
        defer { lock.unlock() }
        return finished ? nil : task
    }

    private func yield(_ event: VoiceSocketEvent) {
        lock.lock()
        defer { lock.unlock() }
        if !finished { continuation.yield(event) }
    }

    private func terminate(_ event: VoiceSocketEvent) {
        lock.lock()
        guard !finished else {
            lock.unlock()
            return
        }
        continuation.yield(event)
        finished = true
        continuation.finish()
        let session = self.session
        self.session = nil
        self.task = nil
        lock.unlock()
        session?.invalidateAndCancel()
    }
}
