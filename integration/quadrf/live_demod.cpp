// SPDX-License-Identifier: GPL-2.0-only
// CS8 receive DSP. Pulse coefficients, acquisition states and whitening come
// from the Python reference. All frames and rows pass the same BCH/CRC gates.
#include <algorithm>
#include <array>
#include <cmath>
#include <complex>
#include <cstdint>
#include <cstring>
#include <vector>
#ifdef __ARM_FEATURE_DOTPROD
#include <arm_neon.h>
#endif

extern "C" int samsung_hard(uint8_t *, int, bool);
using C = std::complex<float>;
constexpr double pi = 3.141592653589793, sps = 40. / 3.;
constexpr int taps = 201, half = 100, padded = 416;
struct Row {
    uint8_t branch, block, id, scale, corrected, data[48];
};
struct Frame {
    int sample;
    float match;
    uint8_t channel, master, blocks, kept;
    uint8_t info[21]; // Big-endian information, left aligned to the last nibble.
    Row rows[40];
};
extern "C" int swa_frame_size() { return sizeof(Frame); }
struct Filter {
    alignas(16) int8_t re[padded]{}, im[padded]{};
    C dot(const int8_t *src) const {
        int r = 0, i = 0;
#ifdef __ARM_FEATURE_DOTPROD
        int32x4_t a = vdupq_n_s32(0), b = vdupq_n_s32(0);
        for (int j = 0; j < padded; j += 16) {
            int8x16_t x = vld1q_s8(src + j);
            a = vdotq_s32(a, x, vld1q_s8(re + j));
            b = vdotq_s32(b, x, vld1q_s8(im + j));
        }
        r = vaddvq_s32(a);
        i = vaddvq_s32(b);
#else
        for (int j = 0; j < padded; ++j) {
            r += src[j] * re[j];
            i += src[j] * im[j];
        }
#endif
        return {float(r), float(i)};
    }
};
struct Band {
    double omega;
    Filter bank[6];
    void init(double frequency, const float *kernel) {
        omega = 2 * pi * frequency / 20.;
        const float gain = 120.f / *std::max_element(kernel, kernel + taps);
        for (int f = 0; f < 6; ++f)
            for (int j = 0; j < taps; ++j) {
                double h = kernel[j] + (f / 6.) * ((j ? kernel[j - 1] : 0) - kernel[j]);
                double phase = omega * (j - half), a = h * gain * std::cos(phase),
                       b = h * gain * std::sin(phase);
                auto &w = bank[f];
                w.re[2 * j] = std::lround(a);
                w.re[2 * j + 1] = std::lround(b);
                w.im[2 * j] = std::lround(-b);
                w.im[2 * j + 1] = std::lround(a);
            }
    }
};
struct Decoder {
    Band bands[2][2];
    C preamble[44];
    uint8_t whitening[4560];
    uint64_t cosets[2];
};
extern "C" void *swa_new(double offset, const float *kernel, const uint8_t *states, const uint8_t *mask,
                         uint64_t master, uint64_t reply) {
    auto *d = new Decoder;
    for (int ch = 0; ch < 2; ++ch)
        for (int b = 0; b < 2; ++b)
            d->bands[ch][b].init(offset + 4 * ch - 2 + 2 * b - 1, kernel);
    for (int j = 0; j < 44; ++j)
        d->preamble[j] = std::polar(1.f, float(3 * pi / 4 - states[j] * pi / 2));
    std::memcpy(d->whitening, mask, sizeof(d->whitening));
    d->cosets[0] = master;
    d->cosets[1] = reply;
    return d;
}
extern "C" void swa_free(Decoder *d) { delete d; }

// Coherent, phase-only combining. Separate pointers also support short reads
// from a larger Soapy buffer. The scale keeps four aligned unit gains in range.
extern "C" void swa_combine(const int8_t *a, const int8_t *b, const int8_t *c, const int8_t *d,
                            const int16_t *w, int n, int8_t *out) {
    for (int k = 0; k < 2 * n; k += 2) {
        int re = a[k] * w[0] - a[k + 1] * w[1] + b[k] * w[2] - b[k + 1] * w[3] + c[k] * w[4] -
                 c[k + 1] * w[5] + d[k] * w[6] - d[k + 1] * w[7];
        int im = a[k] * w[1] + a[k + 1] * w[0] + b[k] * w[3] + b[k + 1] * w[2] + c[k] * w[5] +
                 c[k + 1] * w[4] + d[k] * w[7] + d[k + 1] * w[6];
        out[k] = std::clamp((re + 128) >> 8, -128, 127);
        out[k + 1] = std::clamp((im + 128) >> 8, -128, 127);
    }
}

struct Timing {
    float match = 0, origin = 0;
    C correction{1, 0};
    uint8_t states[102]{};
};
constexpr int options = 3;
using Candidates = std::array<Timing, options>;
static int quadrant(C d) { return d.imag() < 0 ? (d.real() < 0 ? 0 : 1) : (d.real() < 0 ? 3 : 2); }
// Matched-filter the prefix on a 2-sample grid. Interpolating this short
// baseband grid avoids repeating the FIR for every trial symbol clock.
static Candidates acquire(const Decoder &d, const int8_t *raw, int rough, const Band &band, double cfo) {
    constexpr int lead = 260, ngrid = 1080;
    C z[ngrid];
    double omega = band.omega + cfo;
    int base = rough - lead;
    C rot{1, 0}, step = std::polar(1.f, float(-2 * omega));
    for (int k = 0; k < ngrid; ++k) {
        z[k] = band.bank[0].dot(raw + 2 * (base + 2 * k - half)) * rot;
        rot *= step;
    }
    auto sample = [&](float t) {
        float at = (t - base) * .5f;
        int i = int(at);
        return z[i] + (at - i) * (z[i + 1] - z[i]);
    };
    Candidates best{};
    // Differential symbols repeat the fractional timing grid every 3 symbols.
    C norm[3][550];
    for (int lane = 0; lane < 3; ++lane) {
        for (int i = 0; i < 550; ++i) {
            float t = base + 2 * i + (lane + 1) * sps;
            C v = sample(t + sps) * std::conj(sample(t));
            norm[lane][i] = v / std::max(std::abs(v), 1e-12f);
        }
    }
    for (int i = 0; i < lead; ++i) {
        C sum{};
        for (int j = 0; j < 44; ++j)
            sum += norm[j % 3][i + 20 * (j / 3)] * d.preamble[j];
        float score = std::abs(sum) / 44.f;
        if (score < .70f || score <= best.back().match)
            continue;
        Timing candidate;
        candidate.match = score;
        candidate.origin = base + 2 * i;
        candidate.correction = std::conj(sum) / (44.f * score);
        auto place = std::find_if(best.begin(), best.end(), [&](auto &x) { return x.match < score; });
        std::move_backward(place, best.end() - 1, best.end());
        *place = candidate;
    }
    for (auto &v : best) {
        if (!v.match)
            continue;
        C last = sample(v.origin);
        for (int k = 0; k < 102; ++k) {
            C y = sample(v.origin + (k + 1) * sps);
            v.states[k] = quadrant(y * std::conj(last) * v.correction);
            last = y;
        }
    }
    return best;
}
static int header(const Timing &lo, const Timing &hi, int bytes, uint64_t coset, bool repair, Frame &f) {
    constexpr uint8_t map[] = {0, 1, 3, 2};
    uint8_t word[28]{};
    for (int i = 0; i < bytes * 2; ++i)
        word[i / 2] |= ((map[hi.states[45 + i]] << 2) | map[lo.states[45 + i]]) << (i % 2 ? 0 : 4);
    for (int j = 0; j < 8; ++j)
        word[bytes - 1 - j] ^= uint8_t(coset >> (8 * j));
    if (samsung_hard(word, bytes, repair) < 0)
        return -1;
    // The affine coset occupies only the low 60 check bits.
    const int info_bytes = bytes - 7;
    std::memset(f.info, 0, sizeof(f.info));
    std::memcpy(f.info, word, info_bytes);
    f.info[info_bytes - 1] &= 0xf0;
    return bytes == 23 ? ((int(word[14]) << 8 | word[15]) >> 5) & 63 : 0;
}
static void body(const Decoder &d, const int8_t *raw, int n, const Band &band, double cfo,
                 const Timing &timing, int branch, Frame &frame) {
    constexpr int map[] = {3, 2, 0, 1};
    const double omega = band.omega + cfo;
    const C rot[2] = {std::polar(1.f, float(-13 * omega)) * timing.correction,
                      std::polar(1.f, float(-14 * omega)) * timing.correction};
    // One input sample is six ticks. Each symbol advances exactly 80 ticks.
    int tick = std::lround(timing.origin * 6) + 91 * 80, pos = tick / 6;
    C prev = band.bank[tick % 6].dot(raw + 2 * (pos - half));
    for (int b = 0; b < frame.blocks; ++b) {
        uint8_t word[57]{};
        for (int j = 0; j < 228; ++j) {
            tick += 80;
            int next = tick / 6;
            if (next + 108 >= n)
                return;
            C z = band.bank[tick % 6].dot(raw + 2 * (next - half));
            int sym = quadrant(z * std::conj(prev) * rot[next - pos - 13]);
            word[j / 4] |= (map[sym] ^ d.whitening[b * 228 + j]) << (6 - 2 * (j % 4));
            prev = z;
            pos = next;
        }
        int corrected = samsung_hard(word, 57, true);
        if (corrected < 0)
            continue;
        Row &r = frame.rows[frame.kept++];
        r.branch = branch;
        r.block = b;
        r.id = word[48];
        r.scale = word[49] >> 4;
        r.corrected = corrected;
        std::memcpy(r.data, word, 48);
    }
}
static bool candidate(const Decoder &d, const int8_t *raw, int n, int pt, int ch, Frame &f) {
    C cross{};
    for (int k = pt + 40; k < pt + 240; ++k) {
        C a(raw[2 * k], raw[2 * k + 1]), b(raw[2 * (k + 80)], raw[2 * (k + 80) + 1]);
        cross += b * std::conj(a);
    }
    double center = (d.bands[ch][0].omega + d.bands[ch][1].omega) * .5;
    double cfo = std::remainder(std::arg(cross) - 80 * center, 2 * pi) / 80.;
    auto lo = acquire(d, raw, pt, d.bands[ch][0], cfo);
    if (!lo[0].match)
        return false;
    auto hi = acquire(d, raw, pt, d.bands[ch][1], cfo);
    if (!hi[0].match)
        return false;
    for (bool repair : {false, true})
        for (auto &l : lo)
            for (auto &h : hi) {
                if (!l.match || !h.match)
                    continue;
                for (int kind = 0; kind < 2; ++kind) {
                    int count = header(l, h, kind ? 28 : 23, d.cosets[kind], repair, f);
                    if (count < 0)
                        continue;
                    f.sample = std::lround((l.origin + h.origin) * .5);
                    f.channel = ch;
                    f.master = !kind;
                    f.blocks = count;
                    f.kept = 0;
                    f.match = std::min(l.match, h.match);
                    if (!kind && count > 0 && count <= 20) {
                        body(d, raw, n, d.bands[ch][0], cfo, l, 0, f);
                        body(d, raw, n, d.bands[ch][1], cfo, h, 1, f);
                    }
                    return true;
                }
            }
    return false;
}
// Sliding 4-us repetition detector on decimated IQ. Closure across short
// gaps mirrors the Python candidate detector; CRC/BCH qualify every result.
extern "C" int swa_decode(const Decoder *d, const int8_t *raw, int n, Frame *out, int cap) {
    if (!d || !raw || !out || n < 3000 || cap < 1)
        return 0;
    std::vector<int> powers;
    for (int k = 0; k < n; k += 251)
        powers.push_back(raw[2 * k] * raw[2 * k] + raw[2 * k + 1] * raw[2 * k + 1]);
    size_t quant = powers.size() / 10;
    std::nth_element(powers.begin(), powers.begin() + quant, powers.end());
    double floor = std::max(1, powers[quant]) * 4. * 50.;
    struct Term {
        int r, i, a, b;
    };
    Term ring[50]{};
    int re = 0, im = 0, pa = 0, pb = 0, start = -1, last = -1, got = 0;
    for (int j = 0; 4 * j + 80 < n; ++j) {
        int k = 8 * j, a = raw[k], b = raw[k + 1], c = raw[k + 160], e = raw[k + 161];
        Term t{a * c + b * e, a * e - b * c, a * a + b * b, c * c + e * e};
        Term &old = ring[j % 50];
        re += t.r - old.r;
        im += t.i - old.i;
        pa += t.a - old.a;
        pb += t.b - old.b;
        old = t;
        if (j < 49)
            continue;
        int first = j - 49;
        if (pa > floor && double(re) * re + double(im) * im > .4356 * double(pa) * pb) {
            if (start < 0)
                start = first;
            last = first;
        } else if (start >= 0 && first - last >= 6) {
            int pt = 4 * (start + 25);
            if (last - start >= 7 && pt >= 700 && pt + 2650 < n) {
                if (candidate(*d, raw, n, pt, 0, out[got]) || candidate(*d, raw, n, pt, 1, out[got]))
                    if (++got == cap)
                        break;
            }
            start = -1;
        }
    }
    return got;
}
