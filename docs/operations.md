# Operating Mailrag v0.1

Use commands from the checkout. Never point developer tests at the installed vault.

## Preflight

`./install.sh --check` prepares a disposable tree, runs offline inference, tests the native scan and verifies local authentication challenges. Add `--documents` to test the parser sandbox and OCR languages, or `--cpu` to skip Vulkan. This step does not provision OS packages, test real Gmail authorization, or start system services. If temporary storage is mounted `noexec`, choose a private executable directory with `TMPDIR`.

By default the script downloads the pinned files listed in `deploy/prepare.py` over HTTPS. For a restricted network, supply `--assets /path/to/directory` containing these exact files (flat, not nested):

- `llama-b13747-bin-ubuntu-vulkan-x64.tar.gz`
- `embeddinggemma-300M-F32.gguf`
- `tokenizer.json`
- With documents: `eng.traineddata`, `fra.traineddata`, `ara.traineddata`

Checksums apply to both modes and to locally produced Q8_0 weights. The installer runs quantization in a private network namespace. Python dependencies come from the lockfile and optional wheel hash list. To avoid registry requests too, populate uv's cache for your system Python in advance and set `UV_OFFLINE=1`. Do not substitute another GGUF or bypass checksum validation.

## Service checks

```sh
systemctl is-active mailrag-{embed,reader,sync,search}.service mailrag-search.socket
sudo bash deploy/check-q8.sh
```

All five units should be active. The second command runs isolated synthetic checks under both service identities. A CPU result is valid. On the local web interface check Dashboard for synchronization, coverage and the model label. An HTTP 401 without credentials establishes an authentication challenge, not successful indexing.

| Location | Contents |
|---|---|
| `/opt/mailrag` | Root-owned application, model, runtime and optional parsers |
| `/etc/mailrag` | Private web password and listener settings |
| `/var/lib/mailrag` | Live search index, OAuth state, checkpoints and private `.config/mailrag` |
| `/var/lib/mailrag/index.sqlite.archive` | Original messages and attachments |
| `/var/lib/mailrag/documents` | Derived document catalog and vectors |
| `/var/lib/mailrag/analytics` | Optional inventory |
| `/var/lib/mailrag-library` | Saved items and application grants |

Do not edit SQLite files or broaden service account permissions. A disconnected browser does not pause ingestion. To stop downloading mail use **Pause** in the web app. Sync retries transient errors and preserves checkpoints. If authorization expires, reconnect to the same account.

## Document jobs

Commands are listed in the [installation guide](../README.md#optional-search-inside-attachments). Run `sudo bash deploy/documents.sh check` to verify tools without an archive mount. Discovery checks up to 64 message keys per page. Extraction uses a disposable bubblewrap sandbox per file. No recursive archive extraction, remote retrieval, macro execution or password attempts. Limits include 20 MiB decoded input, 150 PDF pages, 12 megapixels per image, 2,000 Office ZIP entries and a 90-second sandbox timeout. A low-text PDF page may trigger OCR. Very small images may yield no text.

`ready` means searchable text exists. `empty` means no usable text was returned, not that the original is blank. `unsupported`, `oversize`, `failed` and `timeout` do not remove originals. `extract` processes pending records. Only after resolving a specific tool or environment failure, `sudo bash deploy/documents.sh retry` reattempts failed and timed-out files. Run `embed` to add vectors for new sections. No need to rebuild email embeddings.

## Update within v0.1

Check out a reviewed, compatible release in a clean directory. Finish manual jobs, keep all service units running, and run `./install.sh --update` with the same `--cpu` and `--documents` choices. Add `--documents` to enable tools later. The installer checks the new tree before requesting privilege, refuses an unknown installation, briefly stops services, replaces application files and units and rechecks readiness. It does not convert schemas, change the model profile, reset authorization or initiate attachment processing. On failure it attempts to restore the previous application and unit files, not rewind database writes. Do not use it across incompatible releases.

For a failed first installation, inspect which service accounts, unit files and directories were created. The installer intentionally refuses to overwrite them on retry. Resolve the original failure and review the removal procedure before another installation. Do not delete protected data to bypass a check.

## Disable or remove

Revoke integration tokens and disconnect Gmail first if retiring this installation. If configured, remove only the dedicated Serve route with `tailscale serve --https=8446 off`. Wait for any manual jobs, then stop automatic activation and disable the units:

```sh
sudo systemctl disable --now mailrag-search.socket mailrag-{search,sync,reader,embed}.service
```

To remove application files **only after verifying these paths belong to this installation**, run:

```sh
sudo rm -- /etc/systemd/system/mailrag-{search.socket,search.service,sync.service,reader.service,embed.service}
sudo systemctl daemon-reload
sudo rm -r -- /opt/mailrag
```

This retains the private archive, credentials, indexes, library and their owner accounts. It is not a reset or secure erase. Do not delete accounts while sensitive files still belong to their numeric IDs. Fresh installation deliberately refuses leftover state.
