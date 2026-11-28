// SPDX-License-Identifier: GPL-2.0-only
// Optional offline accelerator for shortened BCH + mandatory CRC candidate search.
// Build explicitly: c++ -std=c++17 -O3 -fPIC -shared tools/fast_chase.cpp -o /tmp/chase.so
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <numeric>

namespace {
int exps[1022], logs_[512];

void init() {
    // C++11 static initialization is thread safe; tables are read-only afterward.
    static const bool initialized = []() {
        int value = 1;
        for (int i = 0; i < 511; ++i) {
            exps[i] = value;
            logs_[value] = i;
            value <<= 1;
            if (value & 512) value ^= 0x211;
        }
        for (int i = 511; i < 1022; ++i) exps[i] = exps[i - 511];
        return true;
    }();
    (void)initialized;
}

int multiply(int a, int b) {
    return a && b ? exps[logs_[a] + logs_[b]] : 0;
}

bool check_polynomial(const uint8_t* bits, int length, uint64_t polynomial, int degree) {
    uint64_t remainder = 0;
    for (int i = 0; i < length; ++i) {
        remainder = (remainder << 1) | bits[i];
        if (remainder & (uint64_t(1) << degree)) remainder ^= polynomial;
    }
    return remainder == 0;
}

bool correct(const uint8_t* bits, const int* syndromes, uint8_t* output) {
    // Berlekamp-Massey, eight syndromes, correction radius four.
    int locator[9] = {1}, previous[9] = {1};
    int degree = 0, distance = 1, previous_delta = 1;
    for (int n = 0; n < 8; ++n) {
        int delta = syndromes[n];
        for (int i = 1; i <= degree; ++i)
            delta ^= multiply(locator[i], syndromes[n - i]);
        if (!delta) {
            ++distance;
            continue;
        }
        int saved[9];
        std::copy(locator, locator + 9, saved);
        int factor = exps[(logs_[delta] - logs_[previous_delta] + 511) % 511];
        for (int j = 0; j < 9 - distance; ++j)
            locator[j + distance] ^= multiply(factor, previous[j]);
        if (2 * degree <= n) {
            degree = n + 1 - degree;
            std::copy(saved, saved + 9, previous);
            previous_delta = delta;
            distance = 1;
        } else {
            ++distance;
        }
    }
    if (degree > 4) return false;
    // Chien search only the 456 transmitted positions, never shortened positions.
    int count = 0, errors[4], terms[5];
    for (int j = 0; j <= degree; ++j) terms[j] = locator[j];
    if (degree) {
        for (int bit = 0; bit < 456; ++bit) {
            int value = 0;
            for (int j = 0; j <= degree; ++j) value ^= terms[j];
            if (!value) {
                if (count >= 4) return false;
                errors[count++] = 455 - bit;
            }
            for (int j = 1; j <= degree; ++j)
                if (terms[j]) terms[j] = exps[logs_[terms[j]] + 511 - j];
        }
        if (count != degree) return false;
    }
    std::copy(bits, bits + 456, output);
    for (int i = 0; i < count; ++i) output[errors[i]] ^= 1;
    return check_polynomial(output, 456, 0x1cc2b989a1ULL, 36) &&
           check_polynomial(output, 420, 0x15d6dcb, 24);
}

struct Search {
    uint8_t original[456], bits[456], answer[456];
    int syndromes[8], least[24], expected_id, expected_scale;
    int trials = 0, limit = 0;
    bool found = false;

    bool attempt() {
        ++trials;
        if (!correct(bits, syndromes, answer)) return false;
        int id = 0, scale = 0;
        for (int i = 384; i < 392; ++i) id = (id << 1) | answer[i];
        for (int i = 392; i < 396; ++i) scale = (scale << 1) | answer[i];
        return (expected_id < 0 || id == expected_id) &&
               (expected_scale < 0 || scale == expected_scale);
    }

    void flip(int index) {
        bits[index] ^= 1;
        for (int j = 0; j < 8; ++j)
            syndromes[j] ^= exps[((455 - index) * (j + 1)) % 511];
    }

    void visit(int from, int remaining) {
        if (found) return;
        if (!remaining) {
            found = attempt();
            return;
        }
        for (int j = from; j <= limit - remaining && !found; ++j) {
            flip(least[j]);
            visit(j + 1, remaining - 1);
            flip(least[j]);
        }
    }
};
}  // namespace

// Hard decision fast path for live RX. Zero-pad shortened headers on the left
// and reject corrections outside the transmitted bits. Both polynomial checks
// are mandatory, including on clean words.
extern "C" int samsung_hard(uint8_t *packed, int bytes, bool repair) {
    if (bytes != 23 && bytes != 28 && bytes != 57) return -1;
    const int skip = 456 - bytes * 8;
    uint8_t bits[456] = {}, fixed[456];
    for (int i = skip; i < 456; ++i)
        bits[i] = (packed[(i-skip)/8] >> (7-i%8)) & 1;
    if (check_polynomial(bits+skip, 456-skip, 0x1cc2b989a1ULL, 36))
        return check_polynomial(bits+skip, 420-skip, 0x15d6dcb, 24) ? 0 : -1;
    if (!repair) return -1;
    init();
    int syn[8] = {};
    for (int i = skip; i < 456; ++i)
        if (bits[i])
            for (int j = 0; j < 8; ++j) syn[j] ^= exps[((455-i)*(j+1))%511];
    if (!correct(bits, syn, fixed) || std::any_of(fixed, fixed+skip, [](uint8_t b){ return b != 0; }))
        return -1;
    int changes = 0;
    std::memset(packed, 0, bytes);
    for (int i = skip; i < 456; ++i) {
        packed[(i-skip)/8] |= fixed[i] << (7-i%8);
        changes += fixed[i] != bits[i];
    }
    return changes;
}

// Caller supplies exactly 57 packed bytes, 456 confidence floats and 57 output
// bytes. Python validates shapes/contiguity before calling. Return -1/0/1 for
// invalid arguments/no checked candidate/checked candidate. No allocations or RF.
extern "C" int samsung_chase(const uint8_t* packed, const float* confidence,
                             int least_count, int max_flips,
                             int expected_id, int expected_scale,
                             uint8_t* result, int* trials, int* changes) {
    if (!packed || !confidence || !result || !trials || !changes ||
        least_count < 1 || least_count > 24 || max_flips < 0 || max_flips > 8 ||
        max_flips > least_count || expected_id < -1 || expected_id > 255 ||
        expected_scale < -1 || expected_scale > 15) return -1;
    init();
    Search search;
    search.limit = least_count;
    search.expected_id = expected_id;
    search.expected_scale = expected_scale;
    std::array<int, 456> order;
    std::iota(order.begin(), order.end(), 0);
    for (int i = 0; i < 456; ++i) {
        if (!std::isfinite(confidence[i]) || confidence[i] < 0) return -1;
        search.original[i] = search.bits[i] = (packed[i / 8] >> (7 - i % 8)) & 1;
    }
    std::stable_sort(order.begin(), order.end(), [&](int a, int b) {
        return confidence[a] < confidence[b];
    });
    std::copy(order.begin(), order.begin() + least_count, search.least);
    for (int j = 0; j < 8; ++j) {
        search.syndromes[j] = 0;
        for (int i = 0; i < 456; ++i)
            if (search.bits[i]) search.syndromes[j] ^= exps[((455 - i) * (j + 1)) % 511];
    }
    for (int weight = 0; weight <= max_flips && !search.found; ++weight)
        search.visit(0, weight);
    *trials = search.trials;
    if (!search.found) return 0;
    *changes = 0;
    std::memset(result, 0, 57);
    for (int i = 0; i < 456; ++i) {
        result[i / 8] |= search.answer[i] << (7 - i % 8);
        *changes += search.answer[i] != search.original[i];
    }
    return 1;
}
