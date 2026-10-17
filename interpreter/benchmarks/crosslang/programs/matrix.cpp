#include <cstdint>
#include <cstdio>
#include <vector>

static std::vector<std::vector<int64_t>> make_matrix(int64_t rows, int64_t cols, int64_t seed) {
    std::vector<std::vector<int64_t>> m;
    for (int64_t r = 0; r < rows; r++) {
        std::vector<int64_t> row;
        for (int64_t c = 0; c < cols; c++) {
            row.push_back((r * cols + c + seed) % 7);
        }
        m.push_back(row);
    }
    return m;
}

static int64_t multiply(const std::vector<std::vector<int64_t>>& x,
                        const std::vector<std::vector<int64_t>>& y) {
    size_t n = x.size();
    size_t inner = y.size();
    size_t cols = y[0].size();
    int64_t checksum = 0;
    for (size_t i = 0; i < n; i++) {
        for (size_t j = 0; j < cols; j++) {
            int64_t acc = 0;
            for (size_t k = 0; k < inner; k++) {
                acc += x[i][k] * y[k][j];
            }
            checksum += acc;
        }
    }
    return checksum;
}

int main() {
    auto a = make_matrix(60, 60, 1);
    auto b = make_matrix(60, 60, 2);
    const int64_t SCALE = 60;
    int64_t total = 0;
    for (int64_t round = 0; round < SCALE; round++) {
        total += multiply(a, b);
    }
    printf("%lld\n", (long long)total);
    return 0;
}
