#include <cstdint>
#include <cstdio>
#include <memory>
#include <vector>

struct Node {
    int64_t value;
};

static std::shared_ptr<Node> make_node(int64_t v) {
    return std::make_shared<Node>(Node{v});
}

int main() {
    const int64_t SCALE = 500000;
    std::vector<std::shared_ptr<Node>> nodes;
    for (int64_t i = 0; i < SCALE; i++) {
        nodes.push_back(make_node(i));
    }
    int64_t total = 0;
    for (size_t j = 0; j < nodes.size(); j++) {
        total += nodes[j]->value;
    }
    printf("%lld\n", (long long)total);
    return 0;
}
