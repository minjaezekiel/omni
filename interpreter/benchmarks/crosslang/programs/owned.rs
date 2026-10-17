// What an idiomatic Rust programmer would write: owned values in a Vec,
// no reference counting at all. Omni has no equivalent — its classes are
// always reference types — so this has no .om counterpart.
struct Node { value: i64 }

fn main() {
    const SCALE: i64 = 500000;
    let mut nodes: Vec<Node> = Vec::new();
    let mut i: i64 = 0;
    while i < SCALE {
        nodes.push(Node { value: i });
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
