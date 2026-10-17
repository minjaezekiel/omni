use std::rc::Rc;

struct Node {
    value: i64,
}

struct Pair {
    left: Rc<Node>,
    right: Rc<Node>,
}

fn make_node(v: i64) -> Rc<Node> {
    Rc::new(Node { value: v })
}

fn sum_pair(p: &Rc<Pair>) -> i64 {
    p.left.value + p.right.value
}

fn main() {
    let mut total: i64 = 0;
    const SCALE: i64 = 2000000;
    let mut i: i64 = 0;
    while i < SCALE {
        let a = make_node(i);
        let b = make_node(i + 1);
        let p = Rc::new(Pair { left: a, right: b });
        total += sum_pair(&p);
        i += 1;
    }
    println!("{}", total);
}
