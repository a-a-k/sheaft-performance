//go:build sheaft

package main

import (
	"bufio"
	"bytes"
	"fmt"
	"os"
	"strconv"
)

// Bin fields: answered, successful, total latency of successes in milliseconds.
type secondBin [3]int64

func (b *secondBin) add(start, end int, ok bool) {
	b[0]++
	if ok {
		b[1]++
		b[2] += int64(end - start)
	}
}

// Legacy advances the second only forward in completion order. ByStart
// places a late response back into its actual start second.
type seconds struct {
	Legacy, ByStart []secondBin
	Late            int
}

func newSeconds() *seconds {
	return &seconds{Legacy: make([]secondBin, 1), ByStart: make([]secondBin, 1)}
}

func (s *seconds) add(start, end int, ok bool) {
	index := start / 1000
	if index < len(s.Legacy)-1 {
		s.Late++
	}
	for len(s.Legacy) <= index {
		s.Legacy = append(s.Legacy, secondBin{})
		s.ByStart = append(s.ByStart, secondBin{})
	}
	s.Legacy[len(s.Legacy)-1].add(start, end, ok)
	s.ByStart[index].add(start, end, ok)
}

// The one-read control consumes the same file the two Python parsers read.
func (s *seconds) readLog(path string) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := sc.Bytes()
		if !bytes.HasPrefix(line, []byte("REQUEST\t")) {
			continue
		}
		for field := 0; field < 4; field++ {
			_, line, _ = bytes.Cut(line, []byte{'\t'})
		}
		a, line, _ := bytes.Cut(line, []byte{'\t'})
		b, line, _ := bytes.Cut(line, []byte{'\t'})
		code, _, _ := bytes.Cut(line, []byte{'\t'})
		start, e1 := strconv.Atoi(string(a))
		end, e2 := strconv.Atoi(string(b))
		if e1 != nil || e2 != nil || start < 0 || end < start || (string(code) != "OK" && string(code) != "KO") {
			return fmt.Errorf("invalid REQUEST in %s", path)
		}
		s.add(start, end, string(code) == "OK")
	}
	return sc.Err()
}
