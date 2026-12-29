# Architecture

Mailrag is a single-owner Linux service, not a hosted multi-tenant product. It serves HTML and read-only client APIs. It does not run an assistant or generate answers.

## Boundaries

| Process | Responsibilities | Access |
|---|---|---|
| `mailrag-sync` | OAuth, Gmail pacing, checkpoints, immutable originals, incremental ingestion | Google network access; dedicated sync account; private IPC |
| `mailrag-search` | Browser, metadata, vector scans, REST and MCP | systemd loopback listeners, read-only mail indexes, owner-only Library state and restricted Unix sockets |
| `mailrag-reader` | Selected message and attachment parsing | No network; read-only projection of archived originals, not Gmail credentials |
| `mailrag-embed` | Pinned llama.cpp process and bounded embedding requests | Dynamic user, no vault or network, optional single render node |
| Explicit import and document workers | Takeout ingestion, analytics inventory, file extraction and embedding | Short-lived systemd units with job-specific mounts and limits |

The sync and reader processes share a Unix identity but have different mount and network policies. Search cannot read original MIME directly; it can request selected content through IPC. Protect the entire host. The systemd boundary is defense in depth, not isolation from administrators.

## Storage and inference

`src/mailrag/mail` owns source handling. Original bytes, headers and normalized text live apart from the derived SQLite index. Ingestion deduplicates repeated downloads, retains original bytes and checkpoints in batches. Derived cleanup removes tracking parameters and verified repeated parent quotations, not the source. Unverified text and forwards remain. The Gmail history cursor is independent of embedding state.

`src/mailrag/inference` checks the tokenizer and Q8_0 file. A query uses a search prompt and at most 256 tokens. Documents have a different prompt, 192 tokens including that prompt, and 48-token overlap. A worker request is one query or up to two passages. If Vulkan fails the worker retries on CPU using the same model. No weights download at runtime.

`src/mailrag/search` stores normalized 768-dimensional FP16 passages (1,536 bytes each). The exact native scan accumulates in FP32 with norm correction. A bounded NumPy path provides a fallback. Timestamp, inode, passage count and profile govern cache reuse. Only the best passage per message is ranked. A single qualifying reference with one matching email can be promoted through FTS5. Boolean expressions and filters restrict the result set. Scores are not probabilities.

The profile includes the weight and tokenizer digests, preparation and chunking contract. Different model signatures must not share vectors. Untagged nonempty indexes are rejected. Future model changes require an independently built and validated index; v0.1 never automatically converts a vault.

`src/mailrag/documents` maps decoded file digests to all source parts. Per-file text and FTS commits do not depend on the optional, separately fingerprinted vector store. The embedding stage has no original archive mount. The web search shares query inference but ranks the two result groups independently.

## Why Flask and Waitress

The web layer renders Jinja templates and bounded JSON responses. Its expensive work is synchronous: SQLite snapshots, an exact vector scan and Unix-socket calls. Mail sync and document jobs already run outside request handlers. The shared email vector cache is deliberately serialized; a web worker process per request would duplicate it. Waitress supplies bounded threaded WSGI serving with inherited systemd sockets and private Unix sockets. The MCP endpoint replies with JSON, not a persistent event stream.

[Flask's async guidance](https://flask.palletsprojects.com/en/stable/async-await/) explains why async views do not increase WSGI worker capacity. [Starlette](https://www.starlette.io/threadpool/) runs synchronous handlers in an AnyIO thread pool. Switching frameworks alone would not remove the synchronous calls or cache lock. This is a design decision, not a measured framework speed comparison. Reconsider ASGI for many concurrent slow streams or an async end-to-end pipeline, and benchmark memory, throughput and tail latency with synthetic data first.

## Measurements

The authenticated `/benchmarks` and `/benchmarks/indexing` reports use fixed synthetic measurements in `src/mailrag/static`. These include comparison-only ONNX, OCR, reranking and alternative quantization experiments. They are not runtime dependencies or supported production profiles. `benchmarks/inbox.tsv` contains the fictional multilingual seed corpus. The historical reports retain methods, result counts and limitations; they are not a turnkey reproduction of every research environment. The installer exercises the actual Q8_0 production path on separate fictional inputs.
