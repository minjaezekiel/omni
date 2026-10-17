use std::collections::HashMap;

fn split(source: &str, sep: &str) -> Vec<String> {
    let bytes = source.as_bytes();
    let mut parts: Vec<String> = Vec::new();
    let mut current = String::new();
    let mut i = 0usize;
    while i < bytes.len() {
        let ch = &source[i..i + 1];
        if ch == sep {
            if !current.is_empty() {
                parts.push(current);
                current = String::new();
            }
        } else {
            // A fresh allocation per character, as the Omni program does.
            current = current + ch;
        }
        i += 1;
    }
    if !current.is_empty() {
        parts.push(current);
    }
    parts
}

fn main() {
    let text = "the quick brown fox jumps over the lazy dog the fox runs again and again";
    const SCALE: i64 = 4000;
    let mut checksum: i64 = 0;
    let mut rounds: i64 = 0;
    while rounds < SCALE {
        let words = split(text, " ");
        let mut counts: HashMap<String, i64> = HashMap::new();
        for w in &words {
            if counts.contains_key(w) {
                let v = counts[w];
                counts.insert(w.clone(), v + 1);
            } else {
                counts.insert(w.clone(), 1);
            }
        }
        let mut ordered: Vec<String> = counts.keys().cloned().collect();
        let mut a = 0usize;
        while a < ordered.len() {
            let mut best = a;
            let mut b = a + 1;
            while b < ordered.len() {
                if counts[&ordered[b]] > counts[&ordered[best]] {
                    best = b;
                }
                b += 1;
            }
            ordered.swap(a, best);
            a += 1;
        }
        checksum += counts[&ordered[0]];
        rounds += 1;
    }
    println!("{}", checksum);
}
