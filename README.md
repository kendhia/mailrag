# Mailrag · v0.1

[![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

Mailrag indexes your Gmail on your own computer so you can **search by meaning** even when you don’t remember the exact words. A compatible Linux mini PC is enough. No GPU or cloud AI account required.

> “How do I get into the apartment in Lisbon?”

That search can find a booking email that says *“Your stay in Lisbon · Keypad PIN: 4821”* even if it never mentions an apartment. You can read the original email and its attachments locally without changing anything in Gmail.

![Mailrag search results for the Lisbon question, showing the keypad PIN in a fictional booking email.](docs/mailrag-search.png)

**Preview release.** Designed for one trusted owner and one Gmail account per installation. This is not a multi-user web service. Keep it off the public internet.

## What runs where

```mermaid
flowchart LR
  Gmail[Gmail read-only API] --> Sync[Sync worker]
  Takeout[Optional MBOX import] --> Archive[(Original MIME)]
  Sync --> Archive
  Sync --> Index[(Search index)]
  Takeout --> Index
  Archive --> Reader[Offline reader]
  Archive --> Docs[Optional isolated extraction]
  Docs --> Catalog[(Document catalog)]
  Index --> Search[Offline search service]
  Catalog --> Search
  Reader --> Search
  Sync <--> Embed[Local EmbeddingGemma]
  Search <--> Embed
  Search <--> Browser[Authenticated browser]
  Search <--> Clients[Optional REST or MCP clients]
```

Mailrag starts directly with **EmbeddingGemma 300M Q8_0** and llama.cpp. It uses Vulkan when available and falls back to the same weights on CPU. Email and document indexes are independent. SQLite FTS5 supports keyword retrieval; a native exact scan compares 768-dimensional vectors. No generative model is involved. See [architecture and framework choices](docs/architecture.md).

## Install

Use a trusted checkout on a dedicated or trusted host. Run commands from the repository root unless noted. Review [security boundaries](SECURITY.md) and [model and dependency terms](THIRD_PARTY.md) first.

### Requirements

- Linux x86-64, glibc, merged `/usr`, systemd **257 or newer**, unprivileged user namespaces and CPU flags AVX2, F16C and FMA. Other platforms are untested. The installer does not change kernel security settings.
- System `/usr/bin/python3` **3.12–3.14** with SQLite FTS5, [uv](https://docs.astral.sh/uv/getting-started/installation/), Bash, sudo, a C++17 compiler, rsync, OpenSSL, `ss`, util-linux, standard account-management tools and CA certificates. The pinned native binaries must run on your host; preflight checks this.
- An ordinary administrator account, a temporary directory that permits execution, internet access for installation and Gmail, and free loopback ports `8791` and `8792`. Reserve several GiB for staging and additional space for originals, extracted text and indexes. Each million passages requires about 1.43 GiB for vectors alone. Protect storage with disk encryption.
- Optional: a Vulkan driver and a `render`-group DRM render node. For document processing, install bubblewrap with `--disable-userns`, Tesseract 5 and fontconfig. The installer fetches English, French and Arabic OCR data. Use a compatible system rather than weakening sandboxing if these are unavailable.

### Run the installer

```sh
./install.sh
```

Run it **without sudo**. The installer asks you to review and accept the [Gemma Terms of Use](https://gemma.ai/resources/terms/) and [Prohibited Use Policy](https://gemma.ai/resources/prohibited-use/) before preparing EmbeddingGemma, including for `--check`. For unattended setup, pass `--accept-gemma-terms` only after reviewing and agreeing to those terms. It builds an isolated environment, verifies pinned public artifacts, quantizes the model locally and tests retrieval on fictional messages before requesting administrator access. It refuses existing installations. No mail is imported during setup.

| Option | Use |
|---|---|
| `--check` | Prepare and exercise a disposable release without sudo or changing services. Does not validate systemd itself. |
| `--cpu` | Do not use a GPU. |
| `--documents` | Include isolated attachment parsers and OCR. No automatic jobs. |
| `--assets DIR` | Use previously downloaded model/runtime/OCR inputs; Python wheels are separate. See [operations](docs/operations.md). |

For example, `./install.sh --documents` installs with document support. The installer does not install OS packages. It creates system accounts, `/opt/mailrag`, `/etc/mailrag` and protected state under `/var/lib`. Use [operations](docs/operations.md) for health checks, updates and safe removal.

### First sign-in

Open **[http://127.0.0.1:8791/](http://127.0.0.1:8791/)** on the host. The username is `mailrag`. View the generated password privately and store it in a password manager:

```sh
sudo head -n 1 /etc/mailrag/password
```

Never paste credentials, authenticated URLs or private logs into support requests.

## Connect Gmail

1. Create a project in [Google Cloud Console](https://console.cloud.google.com/). Enable **Gmail API**. Configure the OAuth consent screen, add your account as a test user if needed, and request only `https://www.googleapis.com/auth/gmail.readonly`.
2. Create an OAuth client of type **Web application**. Register `http://127.0.0.1:8791/gmail/callback` exactly. Local authorization is sufficient even if you later search remotely.
3. Download the client JSON outside the checkout. Substitute its actual path:

   ```sh
   sudo install -o mailrag-sync -g mailrag -m 600 /path/to/client.json /var/lib/mailrag/.config/mailrag/google-client.json
   ```

4. Open [Connect Gmail](http://127.0.0.1:8791/gmail), approve read-only access and check the Dashboard. An external OAuth application in testing may require reauthorization after seven days.

The initial import includes Spam and Trash. Leave the services running; the browser can close. Saved checkpoints allow progress to resume. Subsequent sync checks for new deliveries about every ten minutes. **Local copies remain when messages are deleted in Gmail.** Pause preserves credentials and progress. Disconnect removes the local token, not the archive.

### Optional: import history from Google Takeout

Skip this if you want the Gmail API to crawl the full mailbox. To use an export instead, wait until at least one message is indexed, then, **before requesting a new export**, run:

```sh
sudo bash deploy/enable-takeout.sh
```

This switches future API scans to recent deliveries, starting one hour before activation. It does not fill gaps in an incomplete export. For an **existing** export, use `--since YYYY-MM-DD` with a UTC date before the export instead. This mode persists; a later call can widen coverage.

Select Mail and the intended labels at [Google Takeout](https://takeout.google.com/). Extract MBOX files privately, outside the checkout. Run as your ordinary user:

```sh
bash deploy/import-takeout.sh --reconcile "/path/to/mail.mbox"
```

Keep the terminal open. Repeat for each file or rerun an interrupted import. Reconciliation skips known messages, adds missing messages and refreshes recovered content. Review aggregate counts in the Dashboard. Complete original coverage of indexed messages does not establish that every Gmail message was exported.

## Find and read mail

Try `When does my flight leave?`, `from:example.org after:2025-01-01 "refund"`, `(invoice OR receipt) AND paid` or `has:attachment group:thread`. Search across languages, including English, French and Arabic. Open an email to follow its conversation or inspect an attachment. Bookmark useful messages, passages, searches and document sections in **Library**.

The authenticated **How it works** page explains the full query syntax. **Architecture** describes access boundaries. **Benchmarks** preserves synthetic measurements, limitations and references; they do not predict performance on your mailbox. **Roadmap** tracks preview priorities.

### Optional: search inside attachments

With `--documents` installed, run the stages separately. They are incremental and not scheduled:

```sh
sudo bash deploy/documents.sh scan
sudo bash deploy/documents.sh extract
sudo bash deploy/documents.sh embed
```

Scan deduplicates decoded bytes while preserving every source link. Extraction enables keyword search. Embedding adds semantic retrieval without rebuilding email vectors. Repeat for new deliveries. Supported inputs include PDF, DOCX, XLSX, PPTX, UTF-8 text and selected images. OCR is selective and fallible. Unsupported and oversize files stay in the original messages. See [limits and recovery](docs/operations.md#document-jobs).

For more detailed **Analytics** inventory, separately run `sudo bash deploy/analytics.sh`. It does not perform OCR or create embeddings.

## Search remotely with Tailscale

Optional. Keep local-only defaults unless you need remote access. On the host, configure Tailscale HTTPS and restrictive tailnet access rules. Set these entries using `sudoedit /etc/mailrag/web.env`, substituting the host's full DNS name and your Tailscale login:

```ini
MAILRAG_HOST=your-host.your-tailnet.ts.net
MAILRAG_OWNER=you@example.com
```

After checking port 8446 is unused:

```sh
sudo systemctl restart mailrag-sync.service mailrag-search.service
tailscale serve --bg --https=8446 http://127.0.0.1:8792
```

Use the private HTTPS URL printed by Serve. The browser requires both the configured owner identity and the Mailrag password. Trust all local processes able to reach the proxy listener: its identity headers are meaningful only behind Serve. **Never proxy port 8791, publish either listener, or use Funnel.**

## Connect trusted software

The [REST API and MCP server](docs/integrations.md) grant no access by default. Authorize each client from the local **Integrations** page. Use short-lived, narrowly scoped tokens. There is no direct database access, mail sending, deletion or raw file download through these tools. The client can still forward what it reads. Do not send private content to a hosted model.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for offline tests and [SECURITY.md](SECURITY.md) for reporting guidance.

## License

Copyright 2026 Dhia Kennouche. Mailrag's original source code and documentation are licensed under the [Apache License, Version 2.0](LICENSE). Commercial use and proprietary modifications are permitted subject to the license conditions.

This license does not cover third-party software, model weights or your email. EmbeddingGemma is subject to separate Google terms. See [third-party licenses and notices](THIRD_PARTY.md).
