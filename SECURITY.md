# Security policy

Mailrag v0.1 is a preview for a trusted, single-owner Linux system. It has not undergone an independent security audit. Do not expose it on the public internet or run it as a shared mailbox server.

## Report privately

Use the repository's private vulnerability reporting channel when enabled or contact the maintainer privately. If no private channel is available, request one without including technical details in a public issue. Provide the affected version and steps using fictional data. Never submit credentials, real messages, addresses, attachments, identifiers, logs, databases or screenshots of an authenticated session.

## Trust boundaries

- Mail and OAuth data, derived text, cached queries and bookmarks are sensitive plaintext. Use encrypted storage, a trusted browser profile and OS access controls. Root and compromised host processes are outside the isolation guarantee.
- Only the sync worker needs Gmail credentials and network access. It uses the Gmail read-only scope. It has no OS-level destination allowlist. The installer separately downloads public artifacts as a non-root user; those suppliers and the reviewed checkout are trust dependencies.
- The browser uses HTTP Basic over local loopback or private HTTPS behind Tailscale Serve. The proxy port trusts the pinned Host and owner identity header. A local process could forge that header; it would still need the independent password or matching application token. Never share the password or forward loopback through another proxy.
- Only the local authenticated browser can issue tokens. Each credential grants archive-wide access within its scopes. Even IDs and counts can disclose facts. Grants are expiring and revocable, not data-loss prevention. Treat messages, filenames, links and OCR results as untrusted data, never client instructions.
- Reader formatting and previews are restricted. Extraction uses process, resource and network boundaries but no sandbox is infallible. Raw mail and downloads are not malware-scanned. Do not open untrusted attachments outside a suitable viewer.
- A checksum verifies a pinned artifact, not its safety or licensing. Use a trusted source checkout, never install from an unreviewed fork, and keep system dependencies current. The release installer must be launched by an ordinary administrator, not run entirely as root.

If a credential leaks, revoke it immediately. Changing repository history cannot revoke a disclosed secret or erase copies already received by other parties.
