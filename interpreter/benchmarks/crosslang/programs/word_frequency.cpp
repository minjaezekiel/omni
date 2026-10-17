#include <cstdint>
#include <cstdio>
#include <string>
#include <unordered_map>
#include <vector>

static std::vector<std::string> split(const std::string& source, const std::string& sep) {
    std::vector<std::string> parts;
    std::string current;
    for (size_t i = 0; i < source.size(); i++) {
        std::string ch = source.substr(i, 1);
        if (ch == sep) {
            if (!current.empty()) {
                parts.push_back(current);
                current = "";
            }
        } else {
            // A fresh allocation per character, as the Omni program does.
            current = current + ch;
        }
    }
    if (!current.empty()) {
        parts.push_back(current);
    }
    return parts;
}

int main() {
    std::string text = "the quick brown fox jumps over the lazy dog the fox runs again and again";
    const int64_t SCALE = 4000;
    int64_t checksum = 0;
    for (int64_t rounds = 0; rounds < SCALE; rounds++) {
        std::vector<std::string> words = split(text, " ");
        std::unordered_map<std::string, int64_t> counts;
        for (const auto& w : words) {
            if (counts.count(w)) {
                counts[w] = counts[w] + 1;
            } else {
                counts[w] = 1;
            }
        }
        std::vector<std::string> ordered;
        for (const auto& kv : counts) {
            ordered.push_back(kv.first);
        }
        for (size_t a = 0; a < ordered.size(); a++) {
            size_t best = a;
            for (size_t b = a + 1; b < ordered.size(); b++) {
                if (counts[ordered[b]] > counts[ordered[best]]) {
                    best = b;
                }
            }
            std::swap(ordered[a], ordered[best]);
        }
        checksum += counts[ordered[0]];
    }
    printf("%lld\n", (long long)checksum);
    return 0;
}
