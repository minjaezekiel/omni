fn make_matrix(rows: i64, cols: i64, seed: i64) -> Vec<Vec<i64>> {
    let mut m: Vec<Vec<i64>> = Vec::new();
    for r in 0..rows {
        let mut row: Vec<i64> = Vec::new();
        for c in 0..cols {
            row.push((r * cols + c + seed) % 7);
        }
        m.push(row);
    }
    m
}

fn multiply(x: &Vec<Vec<i64>>, y: &Vec<Vec<i64>>) -> i64 {
    let n = x.len();
    let inner = y.len();
    let cols = y[0].len();
    let mut checksum: i64 = 0;
    for i in 0..n {
        for j in 0..cols {
            let mut acc: i64 = 0;
            for k in 0..inner {
                acc += x[i][k] * y[k][j];
            }
            checksum += acc;
        }
    }
    checksum
}

fn main() {
    let a = make_matrix(60, 60, 1);
    let b = make_matrix(60, 60, 2);
    const SCALE: i64 = 60;
    let mut total: i64 = 0;
    let mut round: i64 = 0;
    while round < SCALE {
        total += multiply(&a, &b);
        round += 1;
    }
    println!("{}", total);
}
