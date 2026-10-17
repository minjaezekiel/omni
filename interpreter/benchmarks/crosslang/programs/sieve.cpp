#include <cstdint>
#include <cstdio>
#include <vector>

// `std::vector<uint8_t>`, not `std::vector<bool>`: the latter is a
// bit-packed specialization, which is a different data structure from
// the one-byte-per-element array the other three use.
static int64_t sieve(int64_t limit) {
    std::vector<uint8_t> is_composite;
    int64_t i = 0;
    while (i <= limit) {
        is_composite.push_back(0);
        i += 1;
    }
    int64_t count = 0;
    int64_t n = 2;
    while (n <= limit) {
        if (!is_composite[(size_t)n]) {
            count += 1;
            int64_t multiple = n * n;
            while (multiple <= limit) {
                is_composite[(size_t)multiple] = 1;
                multiple += n;
            }
        }
        n += 1;
    }
    return count;
}

int main() {
    const int64_t SCALE = 100;
    int64_t total = 0;
    int64_t round = 0;
    while (round < SCALE) {
        total += sieve(100000);
        round += 1;
    }
    printf("%lld\n", (long long)total);
    return 0;
}
