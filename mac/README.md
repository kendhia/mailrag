# Mailrag for Mac · remote client prototype

This is an unverified macOS 14+ client, not a standalone indexer or a published release. It uses the existing Mailrag web interface in a nonpersistent WebKit view. Gmail, the index, model, reader and document processing stay on your Linux server. No mailbox import or model download is needed on the Mac. Mail content does reach the Mac when you view it. The Mac must be online and connected to Tailscale.

## Connecting

1. Configure private Tailscale Serve as described in the [installation guide](../README.md). Verify the trusted server address independently. Do not enable Funnel or expose the local administration listener.
2. Enter the address in the form `https://your-host.your-tailnet.ts.net:8446` and the Mailrag web password, **not your Gmail password**. The app stores the connection in Keychain. Use **Mailrag → Server Settings** to replace it or **Forget Server** to remove it.
3. Optionally, on the server's **local** Integrations page, create a separate expiring **tailnet** token with only `mail:search` and `mail:metadata`. Enter it in Server Settings for inline quick results. If your server does not yet have Integrations, leave it blank. A token cannot replace the web login. Revoke it on the server if the device is lost.
4. While Mailrag is running, press **Control–Option–Space** anywhere or **Command–K** inside Mailrag. Type a question and press Return. No query is sent for individual keystrokes.

Without a token, Return opens the normal search page with results. With a token, quick search displays up to five email matches. Click one, use Command–1 through Command–5, or press Return again for the first. Escape dismisses the panel. Command–0 returns home and Command–[ goes back. Use the main search for documents. A failed or expired token does not silently retry with the more powerful web login.

The app restricts navigation to the configured server. Use a browser for external links and downloads. Remote administration is still restricted by the server. This is not offline access.

## Build and validation

On a Mac with current Xcode tools, run `bash mac/build.sh` from the checkout. This runs synthetic Swift contract checks and builds a universal (Apple Silicon and Intel) ad-hoc signed `dist/Mailrag-test.dmg`. The manual **Mac client test image** workflow runs the same command with read-only repository access; its artifact is not a GitHub Release. Do not distribute the test image or disable Gatekeeper.

Before a public build, test on disposable Macs with a synthetic tailnet server. Verify the shortcut from another app, no-token search, selected results, keyboard navigation, cancellation, offline behavior, wrong credentials, revoked token, cross-host redirects, Keychain removal, reopen, and installation from a downloaded disk image. Check that no queries appear in URLs and that the Mailrag process exits on Quit. Server-side tests alone do not validate WebKit or Keychain.

For distribution, set `MAILRAG_SIGN_IDENTITY` to a Developer ID Application identity and `MAILRAG_NOTARY_PROFILE` to an existing Keychain notarytool profile on a trusted Mac. Run the same build command. This explicitly submits the signed image to Apple for notarization, staples the response and verifies `dist/Mailrag.dmg`. Check Gatekeeper on a clean Mac before uploading. The script never publishes to GitHub.

## Standalone mode is not included

Reuse the existing Python services, templates, REST contracts and index format rather than porting the search engine to Swift. Local operation still needs a per-user service lifecycle, private IPC, macOS-compatible model runtime and vector scan, protected OAuth storage and an isolated replacement for Linux document workers. Do not expose a loopback bypass or silently run document parsers without sandboxing. Keep model downloads and terms separate from the source-only client.
