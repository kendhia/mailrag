# Contributing

Use an isolated checkout. Never inspect a real mailbox, authorization state, private database, application log or authenticated browser session. Reproduce problems with fictional messages and simulated Gmail responses. Never commit local configuration, credentials, benchmark caches or model weights.

## Development checks

Use Python 3.12–3.14 and uv. No real account, embedding server, GPU, sudo or running vault is needed for the unit suite. Run from the repository root:

```sh
uv sync --locked
PYTHONPATH=src HF_HUB_OFFLINE=1 OPENBLAS_NUM_THREADS=1 uv run --offline --locked python -B -W error::ResourceWarning -m unittest discover -s tests -t .
uvx ruff check .
uvx ruff format --check .
for script in install.sh deploy/*.sh; do bash -n "$script" || exit 1; done
```

On Linux with bubblewrap, `bash tests/check_services.sh` starts synthetic sync, reader and search processes with isolated loopback, a temporary vault, mock identity headers and inherited listening sockets. It does not touch the host services or replace a real systemd installation test.

Tests use temporary databases and deterministic vectors. They validate plumbing, not semantic quality. `./install.sh --check --cpu` exercises the real native model and scan kernel on synthetic mail. Repeat with `--documents` for the extraction sandbox and without `--cpu` for Vulkan where available. No external model is contacted for inference. To verify the MCP contract with the optional Python SDK and a mock transport, run:

```sh
PYTHONPATH=src uv run --locked --with mcp==2.4.0 python -B -m tests.check_integrations
```

`uv audit --locked` checks public package coordinates against a vulnerability database and requires network access. It does not cover binary model artifacts, system tools or the separately pinned parser wheels. Check those independently.

## Maintainer publication checks

A local commit is not approval to publish. Use the public source checkout only. Review all outgoing changes, especially authentication, storage, model compatibility, dependencies and licenses, and inspect every image for private data. Do not push automatically or bypass the hooks. These checks run code from the checkout and outgoing snapshot: review it first and never use this workflow for untrusted branches.

The hooks are opt-in per clone. To prepare the offline tools, run:

```sh
uvx ruff==0.17.8 --version
uvx --from shellcheck-py==0.12.0.1 shellcheck --version
uvx detect-secrets==1.5.0 --version
uvx bandit==1.9.3 --version
```

In the checkout's Git directory (`git rev-parse --absolute-git-dir`), create two owner-only files, never in the source tree:

- `mailrag-patterns`: one literal per line for private hostnames, paths, account identifiers or other sensitive strings. Matching is case-insensitive. Do not put credentials here.
- `mailrag-reviewed`: one `path fingerprint` per reviewed exception. Use the `hashed_secret` from `uvx --offline detect-secrets==1.5.0 scan --no-verify` only for individually verified public hashes and synthetic fixtures. For a reviewed screenshot in `docs/`, use its SHA-256. Never automatically accept a scan as a baseline.

```sh
git config --local core.hooksPath .githooks
.githooks/pre-commit
# After committing locally, check pending commits without publishing:
python3 -IB scripts/publication.py review
```

The fast hook exports the staged tree, not unstaged edits. The release check scans each outgoing commit and the complete proposed tree, then runs lint, high-severity Bandit, core and optional dependency audits, native compilation, unit and isolated service tests, MCP interoperability, unit-file validation and an installer refusal test. Package resolution and public vulnerability audits require network access. Real model, GPU, OCR and privileged installation checks remain separate; perform them when relevant. No scanner proves the absence of private information.

Review uses the local `origin/main` tracking ref. The push hook repeats checks against the actual advertised remote tip and asks for `PUBLISH` plus the proposed commit prefix on a terminal. Divergent history also requires a separate `REWRITE` confirmation. Only a single existing `main` update to the public HTTPS origin is supported; tags, new branches, rollbacks, merges and histories outside the published baseline are rejected. Hooks are local safeguards, not server-side enforcement.

## Contribution licensing

Unless explicitly stated otherwise, contributions you intentionally submit for inclusion in Mailrag are licensed under the [Apache License, Version 2.0](LICENSE), as described in Section 5. Submit only material you have the right to contribute. Identify any third-party code and preserve its required notices. Do not submit model weights.

## Change guidelines

- Use focused Conventional Commits. Include tests and update user-facing documentation.
- Keep original MIME independent from derived data. Never silently change an embedding profile or write a different format into a live index.
- Share scope checks between REST and MCP. Project only approved fields. Keep failure diagnostics free of message and credential content.
- Preserve the authenticated benchmark reports and their limitations. Do not substitute real mailbox measurements.
- Use a disposable Linux VM for privileged install, update and removal tests. Verify local challenges, restricted file access, isolated sockets and disabled remote access before connecting any account.
