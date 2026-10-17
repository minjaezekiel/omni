fn sieve(limit: i64) -> i64 {
    let mut is_composite: Vec<bool> = Vec::new();
    let mut i: i64 = 0;
    while i <= limit {
        is_composite.push(false);
        i += 1;
    }
    let mut count: i64 = 0;
    let mut n: i64 = 2;
    while n <= limit {
        if !is_composite[n as usize] {
            count += 1;
            let mut multiple = n * n;
            while multiple <= limit {
                is_composite[multiple as usize] = true;
                multiple += n;
            }
        }
        n += 1;
    }
    count
}

fn main() {
    const SCALE: i64 = 100;
    let mut total: i64 = 0;
    let mut round: i64 = 0;
    while round < SCALE {
        total += sieve(100000);
        round += 1;
    }
    println!("{}", total);
}
