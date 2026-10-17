package main

import "fmt"

func split(source, sep string) []string {
	parts := []string{}
	current := ""
	for i := 0; i < len(source); i++ {
		ch := source[i : i+1]
		if ch == sep {
			if len(current) > 0 {
				parts = append(parts, current)
				current = ""
			}
		} else {
			// A fresh allocation per character, as the Omni program does.
			current = current + ch
		}
	}
	if len(current) > 0 {
		parts = append(parts, current)
	}
	return parts
}

func main() {
	text := "the quick brown fox jumps over the lazy dog the fox runs again and again"
	const SCALE int64 = 4000
	var checksum int64 = 0
	for rounds := int64(0); rounds < SCALE; rounds++ {
		words := split(text, " ")
		counts := map[string]int64{}
		for _, w := range words {
			if _, ok := counts[w]; ok {
				counts[w] = counts[w] + 1
			} else {
				counts[w] = 1
			}
		}
		ordered := []string{}
		for k := range counts {
			ordered = append(ordered, k)
		}
		for a := 0; a < len(ordered); a++ {
			best := a
			for b := a + 1; b < len(ordered); b++ {
				if counts[ordered[b]] > counts[ordered[best]] {
					best = b
				}
			}
			ordered[a], ordered[best] = ordered[best], ordered[a]
		}
		checksum += counts[ordered[0]]
	}
	fmt.Println(checksum)
}
