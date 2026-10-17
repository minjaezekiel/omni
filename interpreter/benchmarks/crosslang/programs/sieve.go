package main

import "fmt"

func sieve(limit int64) int64 {
	isComposite := []bool{}
	var i int64 = 0
	for i <= limit {
		isComposite = append(isComposite, false)
		i++
	}
	var count int64 = 0
	var n int64 = 2
	for n <= limit {
		if !isComposite[n] {
			count++
			multiple := n * n
			for multiple <= limit {
				isComposite[multiple] = true
				multiple += n
			}
		}
		n++
	}
	return count
}

func main() {
	const SCALE int64 = 100
	var total int64 = 0
	var round int64 = 0
	for round < SCALE {
		total += sieve(100000)
		round++
	}
	fmt.Println(total)
}
