#include <cstdint>
#include <cstdio>
#include <vector>
struct Node { int64_t value; };
int main() {
    const int64_t SCALE = 500000;
    std::vector<Node> nodes;
    for (int64_t i = 0; i < SCALE; i++) nodes.push_back(Node{i});
    int64_t total = 0;
    for (size_t j = 0; j < nodes.size(); j++) total += nodes[j].value;
    printf("%lld\n", (long long)total);
    return 0;
}
