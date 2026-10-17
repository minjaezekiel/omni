use std::rc::Rc;

struct Node {
    value: i64,
}

fn make_node(v: i64) -> Rc<Node> {
    Rc::new(Node { value: v })
}

fn main() {
    const SCALE: i64 = 500000;
    let mut nodes: Vec<Rc<Node>> = Vec::new();
    let mut i: i64 = 0;
    while i < SCALE {
        nodes.push(make_node(i));
        i += 1;
    }
    let mut total: i64 = 0;
    let mut j = 0usize;
    while j < nodes.len() {
        total += nodes[j].value;
        j += 1;
    }
    println!("{}", total);
}
