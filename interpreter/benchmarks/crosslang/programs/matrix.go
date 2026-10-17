package main

import "fmt"

func makeMatrix(rows, cols, seed int64) [][]int64 {
	m := [][]int64{}
	for r := int64(0); r < rows; r++ {
		row := []int64{}
		for c := int64(0); c < cols; c++ {
			row = append(row, (r*cols+c+seed)%7)
		}
		m = append(m, row)
	}
	return m
}

func multiply(x, y [][]int64) int64 {
	n := len(x)
	inner := len(y)
	cols := len(y[0])
	var checksum int64 = 0
	for i := 0; i < n; i++ {
		for j := 0; j < cols; j++ {
			var acc int64 = 0
			for k := 0; k < inner; k++ {
				acc += x[i][k] * y[k][j]
			}
			checksum += acc
		}
	}
	return checksum
}

func main() {
	a := makeMatrix(60, 60, 1)
	b := makeMatrix(60, 60, 2)
	const SCALE int64 = 60
	var total int64 = 0
	for round := int64(0); round < SCALE; round++ {
		total += multiply(a, b)
	}
	fmt.Println(total)
}
