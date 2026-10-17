#include <cstdint>
#include <cstdio>
#include <memory>

struct Node {
    int64_t value;
};

struct Pair {
    std::shared_ptr<Node> left;
    std::shared_ptr<Node> right;
};

static std::shared_ptr<Node> make_node(int64_t v) {
    return std::make_shared<Node>(Node{v});
}

static int64_t sum_pair(const std::shared_ptr<Pair>& p) {
    return p->left->value + p->right->value;
}

int main() {
    int64_t total = 0;
    const int64_t SCALE = 2000000;
    for (int64_t i = 0; i < SCALE; i++) {
        auto a = make_node(i);
        auto b = make_node(i + 1);
        auto p = std::make_shared<Pair>(Pair{a, b});
        total += sum_pair(p);
    }
    printf("%lld\n", (long long)total);
    return 0;
}
