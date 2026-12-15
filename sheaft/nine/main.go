//go:build sheaft

// Command sheaft-nine reproduces the load profile of the 2025 diploma.
package main

import (
	"bufio"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"github.com/MB3R-Lab/Sheaft/internal/simulation"
	"io"
	"os"
	"strconv"
	"time"
)

func read(name string) ([]int, error) {
	data, err := os.ReadFile(name)
	if err != nil {
		return nil, err
	}
	if len(data)%4 != 0 {
		return nil, io.ErrUnexpectedEOF
	}
	v := make([]int, len(data)/4)
	for i := range v {
		v[i] = int(binary.LittleEndian.Uint32(data[4*i:]))
	}
	return v, nil
}
func write(name string, arrivals []int, rows []simulation.NineOutcome) error {
	f, err := os.Create(name)
	if err != nil {
		return err
	}
	defer f.Close()
	w := bufio.NewWriterSize(f, 1<<16)
	if _, err = w.WriteString("RUN\tstand\tlinearrequestrategrowrun\t0\t\t3.1.2\n"); err != nil {
		return err
	}
	buf := make([]byte, 0, 128)
	user := func(id, start, end int, kind string) error {
		buf = append(buf[:0], "USER\tuser\t"...)
		buf = strconv.AppendInt(buf, int64(id), 10)
		buf = append(buf, kind...)
		buf = strconv.AppendInt(buf, int64(start), 10)
		buf = append(buf, '\t')
		buf = strconv.AppendInt(buf, int64(end), 10)
		buf = append(buf, '\n')
		_, err := w.Write(buf)
		return err
	}
	pos := 0
	for _, r := range rows {
		for pos < len(arrivals) && arrivals[pos] <= r.End {
			if err := user(pos+1, arrivals[pos], arrivals[pos], "\tSTART\t"); err != nil {
				return err
			}
			pos++
		}
		buf = append(buf[:0], "REQUEST\t"...)
		buf = strconv.AppendInt(buf, int64(r.ID), 10)
		buf = append(buf, "\t\trequest\t"...)
		buf = strconv.AppendInt(buf, int64(r.Start), 10)
		buf = append(buf, '\t')
		buf = strconv.AppendInt(buf, int64(r.End), 10)
		if r.OK {
			buf = append(buf, "\tOK\t  \n"...)
		} else {
			buf = append(buf, "\tKO\t  \n"...)
		}
		if _, err = w.Write(buf); err != nil {
			return err
		}
		if err := user(r.ID, r.Start, r.End, "\tEND\t"); err != nil {
			return err
		}
	}
	for ; pos < len(arrivals); pos++ {
		if err := user(pos+1, arrivals[pos], arrivals[pos], "\tSTART\t"); err != nil {
			return err
		}
	}
	return w.Flush()
}
func run() error {
	t0 := time.Now()
	var in struct {
		simulation.NineProfile
		Starts, Service, Log, Scoring string
	}
	d := json.NewDecoder(os.Stdin)
	d.DisallowUnknownFields()
	if err := d.Decode(&in); err != nil {
		return err
	}
	arrivals, err := read(in.Starts)
	if err != nil {
		return err
	}
	service, err := read(in.Service)
	if err != nil {
		return err
	}
	plan, err := simulation.CompileNine(in.NineProfile)
	if err != nil {
		return err
	}
	if os.Getenv("NINE_TRACE") == "1" {
		f, err := os.Create(in.Log + ".grants")
		if err != nil {
			return err
		}
		defer f.Close()
		w := bufio.NewWriter(f)
		defer w.Flush()
		plan.OnGrant = func(t, id int) { fmt.Fprintln(w, t, id) }
	}
	t1 := time.Now()
	rows, res, err := plan.Solve(arrivals, service)
	if err != nil {
		return err
	}
	t2 := time.Now()
	if in.Scoring != "summary" && in.Scoring != "clients" {
		if err := write(in.Log, arrivals[:res.Started], rows); err != nil {
			return err
		}
	}
	t3 := time.Now()
	detail := map[string]any{
		"counts": res, "paths": plan.Paths, "prepare": t1.Sub(t0).Seconds(), "kernel": t2.Sub(t1).Seconds(), "write": t3.Sub(t2).Seconds(),
	}
	if in.Scoring != "" {
		s := newSeconds()
		switch in.Scoring {
		case "once":
			if err := s.readLog(in.Log); err != nil {
				return err
			}
		case "memory", "summary", "clients":
			var successes [][2]int
			for _, r := range rows {
				s.add(r.Start, r.End, r.OK)
				if in.Scoring == "clients" && r.OK {
					successes = append(successes, [2]int{r.ID, r.End - r.Start})
				}
			}
			if in.Scoring == "clients" {
				detail["successes"] = successes
			}
		default:
			return fmt.Errorf("unknown scoring mode %q", in.Scoring)
		}
		detail["seconds"] = s
		detail["aggregate_s"] = time.Since(t3).Seconds()
	}
	return json.NewEncoder(os.Stdout).Encode(detail)
}
func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
