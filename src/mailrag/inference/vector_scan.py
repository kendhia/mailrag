"""Single-pass Q8 profile search: normalized FP16 rows, bounded FP32 fallback."""

import ctypes
from functools import lru_cache
from pathlib import Path

import numpy as np

from mailrag.search.index_profile import Q8


@lru_cache(maxsize=1)
def native():
    try:
        fn = ctypes.CDLL(str(Path(__file__).with_name("mailrag_scan_kernel.so"))).scan
    except (OSError, AttributeError):
        return None
    ptr = ctypes.c_void_p
    fn.argtypes = [ptr, ctypes.c_int, ctypes.c_int, ptr, ptr, ptr]
    fn.restype = None
    return fn


def scales(rows):
    result = np.empty(len(rows), dtype=np.float32)
    for start in range(0, len(rows), 4096):
        part = slice(start, start + 4096)
        norms = np.linalg.norm(rows[part].astype(np.float32), axis=1)
        if not np.allclose(norms, 1, atol=0.002):
            raise ValueError("Invalid stored embedding")
        result[part] = 1 / norms
    return result


def search(rows, scale, query):
    n = len(rows)
    if n > 2**31 - 1 or any(
        a.shape != shape or a.dtype != dtype or not a.flags.c_contiguous
        for a, shape, dtype in (
            (rows, (n, Q8.dimensions), "<f2"),
            (scale, (n,), np.float32),
            (query, (Q8.dimensions,), np.float32),
        )
    ):
        raise ValueError("Unexpected vector buffer")
    out = np.empty(n, np.float32)
    kernel = native()
    if kernel is not None:
        kernel(
            rows.ctypes.data,
            n,
            16,
            query.ctypes.data,
            scale.ctypes.data,
            out.ctypes.data,
        )
    else:
        for start in range(0, n, 4096):
            part = slice(start, start + 4096)
            out[part] = (rows[part].astype(np.float32) @ query) * scale[part]
    return out
