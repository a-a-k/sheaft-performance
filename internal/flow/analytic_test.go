package flow

import (
	"math"
	"reflect"
	"testing"
)

func base() Config {
	return Config{Mode: "tsfg", Arrival: "trace", Duration: 6000000, Delta: 5000, Bin: 10000, Branches: 1, Slots: 1,
		Limit: 100000, Deadline: 100000000, App: Law{Kind: "constant", Mean: 6000, Resolution: 1}, Seed: 42}
}
func checked(t *testing.T, c Config) Result {
	t.Helper()
	r, err := Run(c)
	if err != nil {
		t.Fatal(err)
	}
	return r
}
func TestResidualWork(t *testing.T) {
	for _, m := range []string{"des", "direct", "tsfg", "m0"} {
		c := base()
		c.Mode = m
		c.Times = make([]int64, 1200)
		r := checked(t, c)
		t.Logf("%s D/D/1 6 ms, 5 ms tick, completions in (0,6s] = %d", m, r.ServiceCompletions)
		if r.ServiceCompletions != 1000 {
			t.Fatal(r)
		}
		c.App.Mean = 1000
		c.Duration = 5000
		c.Times = make([]int64, 8)
		if got := checked(t, c).ServiceCompletions; got != 5 {
			t.Fatalf("one tick: %d completions", got)
		}
		c.Duration = 10000000
		c.Times = []int64{0, 9000000}
		r = checked(t, c)
		if r.ClientOutcomes && *r.MeanUS != 1000 {
			t.Fatalf("idle credit: %+v", r)
		}
	}
}
func TestMM1(t *testing.T) {
	for _, mode := range []string{"des", "tsfg", "direct"} {
		c := base()
		c.Mode = mode
		c.Arrival = "poisson"
		c.Rate = 100
		c.App.Kind = "exp"
		c.Warm = 30000000
		c.Duration = 3000000000
		c.Delta = 50
		c.Bin = 50
		r := checked(t, c)
		mean, p95 := MM1(c.Rate, c.App.Mean)
		t.Logf("%s M/M/1 mean %.1f / %.1f us, p95 %d / %.1f us", mode, *r.MeanUS, mean, *r.P95US, p95)
		if math.Abs(*r.MeanUS/mean-1) > .05 || math.Abs(float64(*r.P95US)/p95-1) > .05 {
			t.Fatal("analytical tolerance exceeded")
		}
	}
}

// A periodic stream below capacity has exactly 6 ms response for every request.
// Each occupied step contains one arrival, whose start is known at every phase.
func TestPrimaryGridAgainstDeterministicLatency(t *testing.T) {
	for _, phase := range []float64{0, .25, .5, .75} {
		c := base()
		c.Arrival = "regular"
		c.Rate = 100
		c.Phase = &phase
		c.Warm = 100000
		c.Duration = 1000000
		c.Mode = "des"
		exact := checked(t, c)
		if *exact.P95US != 6000 || exact.Offered != 100 {
			t.Fatalf("periodic D/D/1 oracle failed at phase %.2f: %+v", phase, exact)
		}
		for _, mode := range []string{"tsfg", "direct"} {
			c.Mode = mode
			approx := checked(t, c)
			if approx.P95US == nil || *approx.P95US != 6000 || approx.MeanUS == nil || *approx.MeanUS != 6000 ||
				approx.Offered != exact.Offered || approx.OK != exact.OK || approx.ServiceCompletions != exact.ServiceCompletions {
				t.Fatalf("unexpected age or service error: %+v", approx)
			}
			t.Logf("%s phase=%.2f, step=5ms bin=10ms: p95=%d us, exact=6000", mode, phase, *approx.P95US)
			trace := c
			trace.Arrival, trace.Phase = "trace", nil
			for at := int64(phase * 10000); at < c.Warm+c.Duration; at += 10000 {
				trace.Times = append(trace.Times, at)
			}
			if got := checked(t, trace); !reflect.DeepEqual(got, approx) {
				t.Fatalf("the same periodic schedule gave different outputs as a trace: %+v vs %+v", got, approx)
			}
		}
	}
}

func TestDistinctStartsRemainGrouped(t *testing.T) {
	c := base()
	c.Times = []int64{100, 1900, 5100}
	src := newSource(c)
	group, ok := src.next()
	if !ok || group.count != 2 || group.birth != c.Bin/2 {
		t.Fatalf("unexpected cohort for distinct starts: %+v", group)
	}
	single, ok := src.next()
	if !ok || single.count != 1 || single.birth != 5100 {
		t.Fatalf("lost the known start of the next request: %+v", single)
	}
}
func TestCoarseClockAndDeadlines(t *testing.T) {
	c := base()
	c.Arrival = "regular"
	c.Rate = 279
	c.Branches = 2
	c.Slots = 2
	c.DBSlots = 1
	c.Limit = 8
	c.App = Law{"gamma", 5000, 4000, 100}
	c.DB = Law{"exp", 3000, 0, 100}
	c.Deadline = 8000
	graph := checked(t, c)
	c.Mode = "direct"
	direct := checked(t, c)
	if !reflect.DeepEqual(graph, direct) || graph.TimedOut == 0 {
		t.Fatalf("cohort equivalence or timeout coverage failed: %+v %+v", graph, direct)
	}
	c = base()
	c.DBSlots = 1
	c.DB = Law{"constant", 3000, 0, 1}
	c.Times = []int64{0, 0}
	r := checked(t, c)
	if *r.MeanUS != 13500 {
		t.Fatalf("WP lease released before DB reply: %f", *r.MeanUS)
	}
}
