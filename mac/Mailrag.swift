import AppKit
import Carbon.HIToolbox
import Security
import WebKit

private enum Login {
    static let item: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: "com.github.kendhia.mailrag", kSecAttrAccount as String: "server"]

    static func load() -> Server? {
        var raw: CFTypeRef?
        var query = item
        query[kSecReturnData as String] = true
        guard SecItemCopyMatching(query as CFDictionary, &raw) == errSecSuccess,
              let data = raw as? Data else { return nil }
        return try? JSONDecoder().decode(Server.self, from: data)
    }

    static func save(_ server: Server) -> Bool {
        guard let data = try? JSONEncoder().encode(server) else { return false }
        let values = [kSecValueData as String: data]
        let status = SecItemUpdate(item as CFDictionary, values as CFDictionary)
        if status != errSecItemNotFound { return status == errSecSuccess }
        return SecItemAdd(item.merging(values) { _, new in new } as CFDictionary, nil) == errSecSuccess
    }
}

@main @MainActor
final class Mailrag: NSObject, NSApplicationDelegate, WKNavigationDelegate, NSTextFieldDelegate {
    static func main() {
        let app = NSApplication.shared
        let delegate = Mailrag()
        app.delegate = delegate
        app.setActivationPolicy(.regular)
        withExtendedLifetime(delegate) { app.run() }
    }

    let window = NSWindow(contentRect: NSMakeRect(0, 0, 1120, 780),
        styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
    let panel = NSPanel(contentRect: NSMakeRect(0, 0, 680, 300), styleMask: [.titled, .closable],
                        backing: .buffered, defer: false)
    let field = NSTextField()
    let status = NSTextField(labelWithString: "")
    var buttons = [NSButton]()
    var hits = [Matches.Hit]()
    var task: Task<Void, Never>?
    var server: Server?
    var web: WKWebView?
    var hotKey: EventHotKeyRef?
    var pending: (query: String, key: String)?

    func applicationDidFinishLaunching(_ notification: Notification) {
        window.title = "Mailrag"
        window.isReleasedWhenClosed = false
        window.isRestorable = false
        panel.isRestorable = false
        window.center()
        let bar = NSMenu()
        let menu = NSMenu()
        bar.addItem(withTitle: "Mailrag", action: nil, keyEquivalent: "").submenu = menu
        menu.addItem(withTitle: "Quick Search", action: #selector(quick), keyEquivalent: "k").target = self
        menu.addItem(withTitle: "Home", action: #selector(home), keyEquivalent: "0").target = self
        menu.addItem(withTitle: "Back", action: #selector(back), keyEquivalent: "[").target = self
        menu.addItem(withTitle: "Server Settings…", action: #selector(settings), keyEquivalent: ",").target = self
        menu.addItem(withTitle: "Forget Server…", action: #selector(forget), keyEquivalent: "").target = self
        menu.addItem(withTitle: "Quit Mailrag", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let edit = NSMenu(title: "Edit")
        bar.addItem(withTitle: "Edit", action: nil, keyEquivalent: "").submenu = edit
        for (name, key) in [("Cut", "x"), ("Copy", "c"), ("Paste", "v"), ("Select All", "a")] {
            edit.addItem(withTitle: name, action: NSSelectorFromString(name == "Select All" ? "selectAll:" : name.lowercased() + ":"), keyEquivalent: key)
        }
        NSApp.mainMenu = bar
        panel.title = "Mailrag · Quick Search"
        panel.level = .floating
        panel.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        panel.isReleasedWhenClosed = false
        panel.hidesOnDeactivate = true
        field.frame = NSMakeRect(20, 242, 640, 38)
        field.font = .systemFont(ofSize: 22)
        field.placeholderString = "Search your mail…"
        field.delegate = self
        field.target = self
        field.action = #selector(submit)
        panel.contentView?.addSubview(field)
        status.frame = NSMakeRect(20, 212, 640, 22)
        panel.contentView?.addSubview(status)
        for n in 0..<5 {
            let button = NSButton(title: "", target: self, action: #selector(openHit(_:)))
            button.frame = NSMakeRect(16, 170 - CGFloat(n * 38), 648, 34)
            button.alignment = .left
            button.lineBreakMode = .byTruncatingTail
            button.tag = n
            button.keyEquivalent = String(n + 1)
            button.keyEquivalentModifierMask = .command
            panel.contentView?.addSubview(button)
            buttons.append(button)
        }
        var type = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        let handler = InstallEventHandler(GetApplicationEventTarget(), { _, _, _ in
            DispatchQueue.main.async { (NSApp.delegate as? Mailrag)?.quick() }
            return noErr
        }, 1, &type, nil, nil)
        if handler != noErr || RegisterEventHotKey(UInt32(kVK_Space), UInt32(controlKey | optionKey),
            EventHotKeyID(signature: 0x4D524147, id: 1), GetApplicationEventTarget(), 0, &hotKey) != noErr {
            alert("Control–Option–Space is unavailable. Use Command–K inside Mailrag.")
        }
        server = Login.load()
        NSApp.activate()
        if server?.origin == nil { settings() } else { connect() }
    }

    func alert(_ message: String) {
        let box = NSAlert()
        box.messageText = message
        box.runModal()
    }

    @objc func forget() {
        let dialog = NSAlert()
        dialog.messageText = "Remove this connection from Keychain?"
        dialog.informativeText = "Your archive stays on the server. Revoke the token separately under Integrations."
        dialog.addButton(withTitle: "Cancel")
        dialog.addButton(withTitle: "Forget and Quit")
        guard dialog.runModal() == .alertSecondButtonReturn else { return }
        let result = SecItemDelete(Login.item as CFDictionary)
        guard result == errSecSuccess || result == errSecItemNotFound else { alert("Could not remove connection."); return }
        NSApp.terminate(nil)
    }

    @objc func settings() {
        dismiss()
        let dialog = NSAlert()
        dialog.messageText = "Connect to your Mailrag server"
        dialog.informativeText = "Connect Tailscale first. Enter your trusted HTTPS address, web password and optional quick-search token. Saved in Keychain. Re-enter credentials to change servers."
        let host = NSTextField(string: server?.address ?? "")
        host.placeholderString = "https://your-host.your-tailnet.ts.net:8446"
        let password = NSSecureTextField()
        password.placeholderString = "Mailrag web password"
        let token = NSSecureTextField()
        token.placeholderString = "Optional tailnet token · mail:search + mail:metadata"
        let stack = NSStackView(views: [host, password, token])
        stack.orientation = .vertical
        stack.alignment = .width
        stack.frame = NSMakeRect(0, 0, 440, 100)
        dialog.accessoryView = stack
        dialog.addButton(withTitle: "Connect")
        dialog.addButton(withTitle: "Cancel")
        dialog.window.initialFirstResponder = host
        guard dialog.runModal() == .alertFirstButtonReturn else { return }
        let next = Server(address: host.stringValue, password: password.stringValue, token: token.stringValue)
        guard next.origin != nil else { alert("Check the Tailscale address, password and token format."); return }
        guard Login.save(next) else { alert("Unable to save credentials in Keychain."); return }
        server = next
        connect()
    }

    func connect() {
        web?.navigationDelegate = nil
        web?.stopLoading()
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        // Keep reader POSTs in this view instead of opening a new web process or sharing a URL.
        config.userContentController.addUserScript(WKUserScript(source: """
            document.addEventListener('submit', e => { e.target.target = '_self'; }, true);
            """, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        let view = WKWebView(frame: window.contentView!.bounds, configuration: config)
        view.navigationDelegate = self
        view.allowsBackForwardNavigationGestures = true
        web = view
        window.contentView = view
        home()
    }

    @objc func home() { show(nil) }
    @objc func back() { web?.goBack() }

    func show(_ action: (query: String, key: String)?) {
        guard let origin = server?.origin else { settings(); return }
        dismiss()
        pending = action
        window.makeKeyAndOrderFront(nil)
        web?.load(URLRequest(url: origin))
    }

    func applicationDidResignActive(_ notification: Notification) { dismiss() }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        if !window.isVisible { home() }
        return true
    }

    func webView(_ view: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        decisionHandler(server?.allows(action.request.url) == true && action.targetFrame?.isMainFrame == true ? .allow : .cancel)
    }

    func webView(_ view: WKWebView, didReceive challenge: URLAuthenticationChallenge,
                 completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        let space = challenge.protectionSpace
        if space.authenticationMethod == NSURLAuthenticationMethodServerTrust {
            completionHandler(.performDefaultHandling, nil)
        } else if let server, space.host == server.origin?.host, space.port == 8446,
                  space.protocol == "https", !space.isProxy(), space.realm == "Mailrag",
                  space.authenticationMethod == NSURLAuthenticationMethodHTTPBasic, challenge.previousFailureCount == 0 {
            completionHandler(.useCredential, URLCredential(user: "mailrag", password: server.password, persistence: .none))
        } else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            pending = nil
            alert("Sign-in failed. Check Server Settings (⌘,).")
        }
    }

    func webView(_ view: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        if (error as NSError).code == NSURLErrorCancelled { return }
        pending = nil
        alert("Cannot connect. Check Tailscale and Server Settings, then choose Home.")
    }

    func webView(_ view: WKWebView, didFinish navigation: WKNavigation!) {
        guard let action = pending, server?.allows(view.url) == true, view.url?.path == "/" else { return }
        pending = nil
        view.callAsyncJavaScript("""
            if (key) {
                const form = document.createElement('form');
                form.method = 'post'; form.action = '/read';
                const input = document.createElement('input');
                input.type = 'hidden'; input.name = 'key'; input.value = key;
                form.append(input); document.body.append(form); form.submit();
            } else {
                const form = document.getElementById('mail-search');
                form.elements.q.value = query; form.requestSubmit();
            }
            """, arguments: ["query": action.query, "key": action.key], in: nil, in: .defaultClient, completionHandler: nil)
    }

    func reset() {
        task?.cancel()
        hits = []
        buttons.forEach { $0.isHidden = true }
        status.stringValue = server?.token.isEmpty == false ? "Return to search · Esc to close" : "Return to open results in Mailrag · Esc to close"
    }

    func dismiss() {
        reset()
        field.stringValue = ""
        panel.orderOut(nil)
    }

    @objc func quick() {
        guard NSApp.modalWindow == nil else { return }
        guard server?.origin != nil else { settings(); return }
        if panel.isKeyWindow { dismiss(); return }
        reset()
        NSApp.activate()
        panel.center()
        panel.makeKeyAndOrderFront(nil)
        panel.makeFirstResponder(field)
        field.selectText(nil)
    }

    func controlTextDidChange(_ notification: Notification) { reset() }
    func control(_ control: NSControl, textView: NSTextView, doCommandBy command: Selector) -> Bool {
        if command == #selector(NSResponder.cancelOperation(_:)) { dismiss(); return true }
        return false
    }

    @objc func openHit(_ button: NSButton) {
        if hits.indices.contains(button.tag) { show(("", hits[button.tag].id)) }
    }

    @objc func submit() {
        let text = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let server, !text.isEmpty else { return }
        if server.token.isEmpty { show((text, "")); return }
        if let first = hits.first { show(("", first.id)); return }
        reset()
        status.stringValue = "Searching…"
        task = Task {
            do {
                let result = try await Search().run(server, text)
                guard !Task.isCancelled else { return }
                hits = result
                status.stringValue = hits.isEmpty ? "No email matches" : "Return opens the first match · Click or use ⌘1–5"
                for (button, hit) in zip(buttons, hits) {
                    button.title = "\(button.tag + 1)   \(hit.subject) — \(hit.sender)".components(separatedBy: .newlines).joined(separator: " ")
                    button.isHidden = false
                }
            } catch {
                if !Task.isCancelled { status.stringValue = "Search failed. Check Tailscale and token permissions, or retry later." }
            }
        }
    }
}
