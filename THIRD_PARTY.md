# Third-party components

The repository contains application source, synthetic examples and measured reports. It does not bundle model weights, trained OCR data, compiled inference binaries or Python wheels. The installer downloads third-party components separately. Review their terms before downloading, using or redistributing them. This inventory is not legal advice or a grant of rights to Mailrag itself.

| Component | Source / terms | Use |
|---|---|---|
| EmbeddingGemma | [Model card](https://huggingface.co/google/embeddinggemma-300m), [Gemma terms](https://ai.google.dev/gemma/terms), [prohibited use policy](https://ai.google.dev/gemma/prohibited_use_policy) | Model and derived weights; do not assume permissive software license terms apply |
| GGUF conversion | [Community export at pinned revision](https://huggingface.co/cduk/embeddinggemma-300m-GGUF-with-dense-modules/tree/16eaef07700282e488368e27b992b8fe5a40c423) | Local Q8_0 quantization from the export containing the dense modules |
| Tokenizer | [Community export at pinned revision](https://huggingface.co/onnx-community/embeddinggemma-300m-ONNX/tree/5090578d9565bb06545b4552f76e6bc2c93e4a66) | Only `tokenizer.json`; no ONNX inference dependency |
| llama.cpp | [b13747 release](https://github.com/ggml-org/llama.cpp/releases/tag/b13747), [MIT license](https://github.com/ggml-org/llama.cpp/blob/master/LICENSE) | Local server, quantizer and release libraries; inspect included library notices separately |
| Tesseract and language data | [Tesseract](https://github.com/tesseract-ocr/tesseract), [tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast/tree/87416418657359cb625c412a48b6e1d6d41c29bd) | Optional English, French and Arabic OCR |
| File processing | [PDFium bindings](https://github.com/pypdfium2-team/pypdfium2), [Kreuzberg](https://github.com/kreuzberg-dev/kreuzberg), [Calamine](https://github.com/dimastbk/python-calamine), [OpenCV wheels](https://github.com/opencv/opencv-python) | Optional binary wheels may contain separately licensed native code; check wheel notices before redistribution |
| Gmail API | [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy), [Gmail scopes](https://developers.google.com/workspace/gmail/api/auth/scopes) | User-supplied OAuth client, restricted read-only scope. Hosting a public OAuth application is a separate review decision. |

`uv.lock` records Python dependency versions, artifact sources and digests. `deploy/documents-requirements.txt` covers optional wheels; `deploy/prepare.py` pins the runtime, source weights, tokenizer and language files. Models and extraction engines mentioned only in benchmark reports are not installed. Review exact versions, transitive dependencies, packaging and attribution requirements again before distributing a binary, image, release bundle or prebuilt model.
