import AppKit

@main
struct Tests {
    @MainActor static func main() throws {
        _ = NSApplication.shared
        let form = ConnectionForm(address: "")
        form.dialog.layout()
        form.dialog.window.contentView?.layoutSubtreeIfNeeded()
        let bounds = form.dialog.accessoryView!.bounds
        let fields: [NSTextField] = [form.host, form.password, form.token]
        for field in fields {
            precondition(field.frame.width >= 400 && field.frame.height >= 22)
            precondition(bounds.contains(field.frame))
        }
        precondition(!form.host.frame.intersects(form.password.frame))
        precondition(!form.password.frame.intersects(form.token.frame))
        print("Connection dialog layout checks passed.")
        let host = "your-host.your-tailnet.ts.net"
        let address = "https://\(host):8446"
        let token = "mr1_" + String(repeating: "0", count: 16) + "." + String(repeating: "a", count: 43)
        func login(_ url: String, _ key: String) -> Server { Server(address: url, password: UUID().uuidString, token: key) }
        let server = login(address, token)
        for invalid in ["http://\(host):8446", address + "@example.org", address + "/path",
                        address + "?x", address + "#x", "https://example.org:8446", "https://\(host)"] {
            precondition(login(invalid, token).origin == nil)
        }
        precondition(!server.allows(URL(string: "https://other-\(host):8446/read")))
        precondition(!server.allows(URL(string: "https://\(host):8447/read")))
        precondition(server.allows(URL(string: address + "/read")))
        precondition(login(address, token + "\r\n").origin == nil)
        precondition((try? login(address, "").request("demo")) == nil)
        let query = "Lisbon? & café / مرحبا"
        let request = try server.request(query)
        precondition(request.httpMethod == "POST" && request.url?.absoluteString == address + "/api/v1/mail/search")
        precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer " + token)
        let body = try JSONSerialization.jsonObject(with: request.httpBody!) as! [String: Any]
        precondition(body["query"] as? String == query && body["limit"] as? Int == 5 && body.count == 2)
        let id = String(repeating: "a", count: 64)
        func response(_ key: String) throws -> Data {
            try JSONSerialization.data(withJSONObject: ["emails": [["id": key, "subject": "Lisbon", "sender": "Demo"]]])
        }
        let hits = try Matches.parse(response(id))
        precondition(hits.first?.id == id)
        precondition((try? Matches.parse(response("not an id"))) == nil)
        print("Synthetic Mac endpoint and search contract checks passed.")
    }
}
