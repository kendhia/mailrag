import Foundation

// Keep the API credential out of WebKit. Only a canonical Tailscale Serve origin is valid.
struct Server: Codable {
    let address: String
    let password: String
    let token: String

    var origin: URL? {
        guard address.wholeMatch(of: #/https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.ts\.net:8446/?/#) != nil,
              !password.isEmpty,
              token.isEmpty || token.wholeMatch(of: /mr1_[a-f0-9]{16}\.[A-Za-z0-9_-]{43}/) != nil
        else { return nil }
        return URL(string: address.hasSuffix("/") ? address : address + "/")
    }

    func allows(_ url: URL?) -> Bool {
        guard let origin, let url else { return false }
        return url.scheme == "https" && url.host == origin.host && url.port == 8446
            && url.user == nil && url.password == nil
    }

    func request(_ text: String) throws -> URLRequest {
        guard let origin, !token.isEmpty, (1...1000).contains(text.unicodeScalars.count)
        else { throw URLError(.badURL) }
        var request = URLRequest(url: origin.appendingPathComponent("api/v1/mail/search"))
        request.httpMethod = "POST"
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: ["query": text, "limit": 5])
        return request
    }
}

struct Matches: Decodable {
    struct Hit: Decodable { let id, subject, sender: String }
    let emails: [Hit]

    static func parse(_ data: Data) throws -> [Hit] {
        let hits = try JSONDecoder().decode(Self.self, from: data).emails
        guard hits.count <= 5, hits.allSatisfy({ $0.id.wholeMatch(of: /[a-f0-9]{64}/) != nil })
        else { throw URLError(.cannotParseResponse) }
        return hits
    }
}

final class Search: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }

    func run(_ server: Server, _ text: String) async throws -> [Matches.Hit] {
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.timeoutIntervalForResource = 90
        let session = URLSession(configuration: config, delegate: self, delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let (bytes, response) = try await session.bytes(for: server.request(text))
        guard let http = response as? HTTPURLResponse, http.statusCode == 200,
              http.mimeType == "application/json", server.allows(http.url)
        else { throw URLError(.badServerResponse) }
        var data = Data()
        for try await byte in bytes {
            guard data.count < 65536 else { throw URLError(.dataLengthExceedsMaximum) }
            data.append(byte)
        }
        return try Matches.parse(data)
    }
}
