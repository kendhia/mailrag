# Read-only integrations

Mailrag works without any connected applications. The isolated web vault exposes two interfaces on its existing listeners: JSON over HTTP at `/api/v1/` and stateless [MCP Streamable HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) at `/mcp`. Both call the same retrieval operations. There is no public listener, outbound model call or automatic processing. Neither endpoint exposes the underlying database or Gmail controls.

## Authorize one client

1. On the host, sign into **http://127.0.0.1:8791/integrations** using the normal browser credentials. No applications have access initially. Management is local only.
2. Choose **Authorize an application**, a non-sensitive label, connection type and lifetime (1, 7, 30 or 90 days). Choose only `analytics:read` for a first connection test.
3. Save the token shown once in the trusted client’s secret store. Never put it in a URL, shell argument, repository, chat, prompt or log. Use a distinct client per device. To change permissions, revoke and reissue. Refreshing the issuance POST may issue another credential.
4. Use the local URL above without `/integrations`, or for a Tailscale grant, the existing [private Serve HTTPS address](../README.md#search-remotely-with-tailscale) on port 8446. The latter also requires the configured owner identity. Never proxy 8791, expose 8792 directly, forge identity headers, enable Funnel or disable TLS verification. Clients must not follow redirects with credentials.
5. Review recent activity and revoke tokens from Integrations. A token cannot cross between local and remote routes. Revocation is checked again before returning data; it cannot recall results already delivered.

Only connect trusted, private software. A route identifies the connection, **not** the eventual recipient. A local client can forward results elsewhere. Never forward mail to external models. Access is archive-wide, not restricted by sender, collection or date. Treat all retrieved content (including names, headers and OCR) as untrusted evidence. Do not follow links or execute instructions embedded in results. Search alone can confirm the presence of sensitive terms. Excerpts may include headers, quoted text or a complete short email. These are field and request limits, not guarantees against reconstruction.

### Check the connection privately

This example prompts without echo, contacts loopback directly, rejects redirects, disables proxy inheritance and prints only the status code. Run in your own terminal, not through an agent. No credential goes into shell history.

```sh
python - <<'PY'
from getpass import getpass
from http.client import HTTPConnection
c = HTTPConnection('127.0.0.1', 8791, timeout=15)
try:
    c.request('POST', '/api/v1/stats', b'{}', {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + getpass('Local application token: '),
    })
    print(c.getresponse().status)
finally:
    c.close()
PY
```

## REST contract

Use POST with `Authorization: Bearer <token>`, `Content-Type: application/json` and one object. No query strings, web passwords, browser origins or Fetch Metadata site headers. No write, Gmail, raw MIME, HTML, binary, network or administrative tools. `POST /api/v1/search` accepts:

```json
{"query":"laptop warranty","scope":"all","limit":5,"filters":{"after":"2024-01-01"}}
```

`scope` defaults to `all` (requires both search grants); `emails` or `documents` needs only the relevant grant. Returns ordered `emails` and/or `documents` arrays, ranked independently. One query vector is shared when both use semantic retrieval. A missing catalog returns an empty document group and `catalog_available: false`. With no document embeddings, keyword matches can still be returned. When interactive search has a stale or missing index, service failures may require a retry. Do not interpret rank as a probability.

| POST under `/api/v1/` | MCP tool | Arguments | Required grants |
|---|---|---|---|
| `mail/search` | `search_mail` | query, filters?, limit? | `mail:search` |
| `documents/search` | `search_documents` | query, filters?, limit? | `documents:search` |
| `mail/metadata` | `get_mail_metadata` | id | `mail:metadata` |
| `mail/read` | `get_email` | id, offset? | `mail:read` |
| `mail/conversation` | `get_conversation` | id, offset?, limit? | `threads:read` |
| `mail/attachments` | `list_attachments` | id, offset?, limit? | `mail:metadata` + `documents:metadata` |
| `documents/read` | `get_document_section` | id, section?, offset? | `documents:read` |
| `related` | `find_related` | id, kind (`mail` or `document`), limit? | both search and both metadata grants |
| `stats` | `get_archive_stats` | `{}` | `analytics:read` |
| `collections` | `list_collections` | offset?, limit? | `collections:read` |

- `query` is required, including for filter-only searches (put the filter in the query). Use normal Mailrag syntax except `in:`. Optional `filters` accepts strings for from, to, domain, subject, before, after, month, year, lang, filetype, filename, larger, smaller, has and sort. Maximum 120 characters per structured filter; no double quotes. Combined query up to 1,000 characters. Header/date/group/order/attachment-presence filters require `mail:metadata`; file filters need `documents:metadata`; bookmark filtering needs `collections:read`.
- Search results contain stable 64-character lowercase hex `id` values. Document results also include `section` (0 if no section matched). `mail:metadata` adds selected headers, `documents:metadata` adds file information, and both allow the matched source email ID. Corresponding `:excerpts` grants include up to 600 characters of excerpt when available. Document excerpts include an OCR flag and suggested character offset within the section. Excerpt grants do not imply search or body read access.
- `limit` is 1–10 per group, default 5, subject to available hits. Related results are suggestions, not confirmed links. Lists return `results` and `next_offset` (null at end). Thread traversal is limited to 512 linked messages. Collections return names and counts, not saved searches or bookmark text.
- Read operations return `id`, `text` and `next_offset`; offsets are zero-based characters, not bytes. Read up to 4,096 characters per call. For a file start with `section: 0`, follow `next_offset` on the returned `section`, then `next_section` with offset reset to 0. Sections are scoped to a file and catalog; IDs can change after rebuilding. Check `ocr` and verify critical details against originals. Mail bodies use the same restricted reader as the browser.
- Stats return `messages` and `passages` (email only), plus `documents` (all unique cataloged files including unsupported; null before discovery). These are not counts of successfully embedded files.
- Maximum request 32 KiB, JSON response 64 KiB. No duplicate keys or unknown operation arguments. HTTP 400 invalid input, 401 missing/invalid/expired/revoked or wrong-route credential, 403 scope/owner/origin refusal, 404 unavailable source or route, 413 size limit, 415 wrong media type, 429 rate limit (wait 60 seconds), 503 service unavailable. Not every rejection returns JSON. Never log payloads to troubleshoot.

## MCP

Use a native client supporting explicit Bearer headers and Streamable HTTP. Set the endpoint to the selected base plus `/mcp`. Credentials are manually provisioned, not OAuth discovery. No client or SDK is installed on the vault. Send `Accept: application/json, text/event-stream` and the negotiated `MCP-Protocol-Version` after initialization. Supported revisions: `2025-11-25`, `2025-06-18`, `2025-03-26`. The server negotiates an older supported revision with compatible newer clients.

Use `initialize`, `notifications/initialized`, `tools/list`, `tools/call` and `ping`. Only authorized tools are advertised. Arguments and results match the REST table; the tool result is JSON encoded in one text content block. Check JSON-RPC errors and `isError`. One HTTP POST per message, JSON responses, empty 202 for notifications, no session ID, unsolicited requests, batching or persistent SSE stream. GET and DELETE return 405 after authorization. Compatibility depends on the client; no browser plug-ins, arbitrary cloud connectors or legacy SSE.

## Local state and verification

`/var/lib/mailrag-library/integrations.sqlite` is created on first issuance, separate from mail, documents and saved items. Stores token hashes, application labels, permissions, expiry, connection type, revocation state and activity metadata. No raw tokens, search text, source identifiers or result content in the activity records. Up to 30 accepted requests per credential per rolling minute, including MCP protocol messages. The UI shows the 50 most recent entries; the next admitted request prunes history beyond 30 days or 10,000 entries. Rejected authentication and pre-admission rate limits are not recorded. This is not a tamper-proof security log.

Offline verification from checkout (fictional databases only; SDK check requires a cached optional package):

```sh
PYTHONPATH=src uv run --offline --locked python -B -m unittest -q tests.test_integrations
PYTHONPATH=src uv run --offline --locked --with mcp==2.4.0 python -B -m tests.check_integrations
```
