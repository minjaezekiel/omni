package main

import "fmt"

type Node struct {
	value int64
}

type Pair struct {
	left  *Node
	right *Node
}

func makeNode(v int64) *Node {
	return &Node{value: v}
}

func sumPair(p *Pair) int64 {
	return p.left.value + p.right.value
}

func main() {
	var total int64 = 0
	const SCALE int64 = 2000000
	for i := int64(0); i < SCALE; i++ {
		a := makeNode(i)
		b := makeNode(i + 1)
		p := &Pair{left: a, right: b}
		total += sumPair(p)
	}
	fmt.Println(total)
}
