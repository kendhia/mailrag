// Shared scan kernel. Production uses the FP16 path; other widths are benchmark controls.
#include <cstdint>
#include <immintrin.h>

namespace {
constexpr int dims = 768;

inline __m256 load(const float *p) { return _mm256_loadu_ps(p); }
inline __m256 load(const uint16_t *p) {
    return _mm256_cvtph_ps(_mm_loadu_si128(reinterpret_cast<const __m128i *>(p)));
}
inline __m256 load(const int8_t *p) {
    const auto bytes = _mm_loadl_epi64(reinterpret_cast<const __m128i *>(p));
    return _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(bytes));
}

// Unpack directly into registers. Do not build an FP32 copy of the corpus per query.
template <class T>
void dot(const T *p, int n, const float *q, const float *scales, float *out) {
    for (int i = 0; i < n; ++i, p += dims) {
        auto a = _mm256_setzero_ps(), b = a, c = a, d = a;
        for (int j = 0; j < dims; j += 32) {
            a = _mm256_fmadd_ps(load(p+j), load(q+j), a);
            b = _mm256_fmadd_ps(load(p+j+8), load(q+j+8), b);
            c = _mm256_fmadd_ps(load(p+j+16), load(q+j+16), c);
            d = _mm256_fmadd_ps(load(p+j+24), load(q+j+24), d);
        }
        auto x = _mm256_add_ps(_mm256_add_ps(a,b), _mm256_add_ps(c,d));
        auto y = _mm_add_ps(_mm256_castps256_ps128(x), _mm256_extractf128_ps(x,1));
        y = _mm_hadd_ps(y,y);
        out[i] = _mm_cvtss_f32(_mm_hadd_ps(y,y)) * (scales ? scales[i] : 1.f);
    }
}
} // namespace

extern "C" void scan(const void *p, int n, int bits, const float *q, const float *scales, float *out) {
    if (bits == 32) dot(static_cast<const float *>(p), n, q, nullptr, out);
    if (bits == 16) dot(static_cast<const uint16_t *>(p), n, q, scales, out);
    if (bits == 8) dot(static_cast<const int8_t *>(p), n, q, scales, out);
}
