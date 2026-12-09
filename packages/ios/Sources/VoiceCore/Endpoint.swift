import Foundation

/// Normalizes a user-entered workspace address into the `/ws/voice` URL and its same-origin `Origin` header.
public enum VoiceEndpointURL {
    /// Placeholder shown in the address field and in error hints; never used as an address.
    public static let exampleBaseURL = "https://<host>:8850"

    public struct Resolved: Equatable, Sendable {
        public let webSocketURL: URL
        public let originHeader: String
    }

    /// Accept `https://host:port`, `http://host:port`, `wss://host:port/ws/voice` or bare `host:port`.
    /// The origin satisfies the server's Origin gate: same scheme family, host and non-default port.
    public static func resolve(from rawInput: String) -> Resolved? {
        let trimmed = rawInput.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let withScheme = trimmed.contains("://") ? trimmed : "https://\(trimmed)"
        guard var components = URLComponents(string: withScheme),
              let host = components.host, !host.isEmpty else {
            return nil
        }

        let webSocketScheme: String
        let originScheme: String
        switch (components.scheme ?? "https").lowercased() {
        case "ws", "http":
            webSocketScheme = "ws"
            originScheme = "http"
        case "wss", "https":
            webSocketScheme = "wss"
            originScheme = "https"
        default:
            return nil
        }

        components.scheme = webSocketScheme
        let path = components.path
        if path.isEmpty || path == "/" {
            components.path = "/ws/voice"
        } else if !path.hasSuffix("/ws/voice") {
            components.path = path.hasSuffix("/") ? "\(path)ws/voice" : "\(path)/ws/voice"
        }
        guard let webSocketURL = components.url else { return nil }

        // Foundation may already return an IPv6 literal in brackets.
        let formattedHost = host.contains(":") && !host.hasPrefix("[") ? "[\(host)]" : host
        let origin: String
        if let port = components.port {
            let isDefaultPort = (originScheme == "https" && port == 443) || (originScheme == "http" && port == 80)
            origin = isDefaultPort ? "\(originScheme)://\(formattedHost)" : "\(originScheme)://\(formattedHost):\(port)"
        } else {
            origin = "\(originScheme)://\(formattedHost)"
        }
        return Resolved(webSocketURL: webSocketURL, originHeader: origin)
    }
}
