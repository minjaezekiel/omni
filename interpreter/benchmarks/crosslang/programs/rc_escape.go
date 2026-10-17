package main

import "fmt"

type Node struct {
	value int64
}

func makeNode(v int64) *Node {
	return &Node{value: v}
}

func main() {
	const SCALE int64 = 500000
	nodes := []*Node{}
	for i := int64(0); i < SCALE; i++ {
		nodes = append(nodes, makeNode(i))
	}
	var total int64 = 0
	for j := 0; j < len(nodes); j++ {
		total += nodes[j].value
	}
	fmt.Println(total)
}
