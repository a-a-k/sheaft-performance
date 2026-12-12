package flow

import (
	"math"
	"testing"
)

func TestCapacityIntegral(t *testing.T) {
	p := StartLimit{WindowUS: 10000, Rates: []float64{100, 200}}
	var ready float64
	// At 5 ms there are 0.5 units left before the rate doubles. The
	// remaining 0.5 units then take 2.5 ms. No boundary resets the work.
	if p.reserve(&ready, 5000, 1) != 5000 || ready != 12500 {
		t.Fatal(ready)
	}
	if p.reserve(&ready, 6000, 1) != 12500 || ready != 17500 {
		t.Fatal(ready)
	}
	if p.reserve(&ready, 80000, 2) != 80000 || ready != 95000 {
		t.Fatal("no credit may accumulate during idle time", ready)
	}
	p.Rates = []float64{0, 200}
	ready = 0
	if p.reserve(&ready, 0, 1) != 0 || ready != 15000 {
		t.Fatal("zero-rate window", ready)
	}
	p.Rates, ready = []float64{300}, 0
	for i := 0; i < 300; i++ {
		p.reserve(&ready, 0, 1)
	}
	if math.Abs(ready-1e6) > .001 {
		t.Fatal("clock drift", ready)
	}
}

func TestPacedQueue(t *testing.T) {
	for _, mode := range []string{"sheaft", "grouped", "des", "sheaft_des"} {
		c := base()
		c.Mode, c.Delta, c.Bin = mode, 1, 1
		c.App.Mean = 2000
		c.Pacing = &StartLimit{WindowUS: 5000000, Rates: []float64{100}}
		c.Times = []int64{0, 1000, 30000}
		p := LoadProfile{Connections: 32, QueueWait: 5000000, Next: []int{-1}}
		r := checkLoad(t, c, p)
		// Responses at 2, 12 and 32 ms. Neither idle request pays 10 ms.
		if r.OK != 3 || *r.P95US != 11000 || *r.MeanUS != 5000 {
			t.Fatal(mode, r)
		}
		c.DBSlots, c.DB = 1, Law{"constant", 11000, 0, 1}
		p.Next[0] = 1
		r = checkLoad(t, c, p)
		if *r.P95US != 25000 || *r.MeanUS != 17000 {
			t.Fatal("start limiter released occupied PHP slot", mode, r)
		}
		c.Slots = 2
		if _, err := RunLoad(c, p); err == nil {
			t.Fatal("a branch with more than one slot must be rejected")
		}
	}
	for _, lim := range []StartLimit{{0, []float64{2}}, {1, nil}, {1000, []float64{0}}, {1000, []float64{-1}}} {
		if lim.validate() == nil {
			t.Fatal("invalid capacity limit", lim)
		}
	}
}
