//go:build clockdiagnostic

package flow

import (
	"encoding/json"
	"io"
	"os"
	"reflect"
	"testing"
)

type recordedRun struct {
	Block      int    `json:"block"`
	Label      string `json:"label"`
	Scale      int    `json:"scale"`
	Repetition int    `json:"repetition"`
	Config     struct {
		Config
		Connections int   `json:"connections_per_branch"`
		Wait        int64 `json:"queue_wait_us"`
	} `json:"config"`
	Result Result `json:"result"`
}

func TestArrivalClock(t *testing.T) {
	file, err := os.Open(os.Getenv("RECORDED_ROWS"))
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	decoder := json.NewDecoder(file)
	bySeed := make(map[uint64]recordedRun)
	var grouped []recordedRun
	for {
		var r recordedRun
		err := decoder.Decode(&r)
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		if r.Scale != 100 || r.Label != "synthetic" {
			continue
		}
		switch r.Config.Mode {
		case "des":
			p := LoadProfile{Connections: r.Config.Connections, QueueWait: r.Config.Wait}
			replayed, err := RunLoad(r.Config.Config, p)
			if err != nil || !reflect.DeepEqual(replayed, r.Result) {
				t.Fatalf("DES replay differs from archive for %d: %v", r.Config.Seed, err)
			}
			bySeed[r.Config.Seed] = r
		case "sheaft":
			grouped = append(grouped, r)
		}
	}
	if len(bySeed) != 3 || len(grouped) != 9 {
		t.Fatal("expected three replications and three grids per block")
	}
	output, err := os.Create(os.Getenv("DIAGNOSTIC_ROWS"))
	if err != nil {
		t.Fatal(err)
	}
	defer output.Close()
	encoder := json.NewEncoder(output)
	var trace []int64
	for _, g := range grouped {
		ref, ok := bySeed[g.Config.Seed]
		if !ok || ref.Repetition != g.Repetition || ref.Block != g.Block {
			t.Fatal("unpaired archive")
		}
		p := LoadProfile{Connections: ref.Config.Connections, QueueWait: ref.Config.Wait}
		original := ref.Config.Config
		c := g.Config.Config
		c.Mode, c.Delta, c.Bin = original.Mode, original.Delta, original.Bin
		if !reflect.DeepEqual(c, original) || p.Connections != g.Config.Connections || p.QueueWait != g.Config.Wait {
			t.Fatal("different physical parameters")
		}
		source := newSource(g.Config.Config)
		if cap(trace) == 0 {
			trace = make([]int64, 0, ref.Result.Injections)
		}
		trace = trace[:0]
		for batch, ok := source.next(); ok; batch, ok = source.next() {
			for i := 0; i < batch.count; i++ {
				trace = append(trace, batch.at)
			}
		}
		c.Arrival, c.Times, c.Phase = "trace", trace, nil
		shifted, err := RunLoad(c, p)
		if err != nil || shifted.Injections != ref.Result.Injections || shifted.Offered != ref.Result.Offered ||
			shifted.Offered != g.Result.Offered {
			t.Fatalf("arrival counts differ for seed %d: %v", c.Seed, err)
		}
		if err := encoder.Encode(map[string]any{
			"seed": c.Seed, "block": g.Block, "repetition": g.Repetition, "phase": source.phase,
			"step_us": g.Config.Delta, "des": ref.Result, "centered": shifted, "extension": g.Result,
		}); err != nil {
			t.Fatal(err)
		}
	}
}
