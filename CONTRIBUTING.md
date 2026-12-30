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

## Contribution licensing

Unless explicitly stated otherwise, contributions you intentionally submit for inclusion in Mailrag are licensed under the [Apache License, Version 2.0](LICENSE), as described in Section 5. Submit only material you have the right to contribute. Identify any third-party code and preserve its required notices. Do not submit model weights.

## Change guidelines

- Use focused Conventional Commits. Include tests and update user-facing documentation.
- Keep original MIME independent from derived data. Never silently change an embedding profile or write a different format into a live index.
- Share scope checks between REST and MCP. Project only approved fields. Keep failure diagnostics free of message and credential content.
- Preserve the authenticated benchmark reports and their limitations. Do not substitute real mailbox measurements.
- Use a disposable Linux VM for privileged install, update and removal tests. Verify local challenges, restricted file access, isolated sockets and disabled remote access before connecting any account.
