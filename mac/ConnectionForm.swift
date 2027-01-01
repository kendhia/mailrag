import AppKit

@MainActor
final class ConnectionForm {
    let dialog = NSAlert()
    let host = NSTextField()
    let password = NSSecureTextField()
    let token = NSSecureTextField()

    init(address: String) {
        dialog.messageText = "Connect to your Mailrag server"
        dialog.informativeText = "Connect Tailscale first. Only the first two fields are required. Credentials are saved in Keychain."
        host.stringValue = address
        host.placeholderString = "https://your-host.your-tailnet.ts.net:8446"
        password.placeholderString = "The password you use to open Mailrag in a browser"
        token.placeholderString = "Leave blank to open search results in the main window"

        // Empty secure fields have almost no intrinsic width. Size each row explicitly.
        let form = NSView(frame: NSMakeRect(0, 0, 460, 210))
        let rows: [(String, NSTextField)] = [
            ("Server address · Tailscale HTTPS URL", host),
            ("Mailrag web password · not your Gmail password", password),
            ("Quick search API token · optional", token),
        ]
        for (index, row) in rows.enumerated() {
            let (title, field) = row
            let y = CGFloat(150 - index * 70)
            let label = NSTextField(labelWithString: title)
            label.frame = NSMakeRect(0, y + 32, form.bounds.width, 20)
            field.frame = NSMakeRect(0, y, form.bounds.width, 26)
            field.cell?.usesSingleLineMode = true
            field.setAccessibilityLabel(title)
            form.addSubview(label)
            form.addSubview(field)
        }
        dialog.accessoryView = form
        dialog.addButton(withTitle: "Connect")
        dialog.addButton(withTitle: "Cancel")
        dialog.window.initialFirstResponder = host
    }
}
