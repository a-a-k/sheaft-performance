package flow

import (
	"math"
	"reflect"
	"testing"
)

func checkLoad(t *testing.T, c Config, p LoadProfile) Result {
	t.Helper()
	result, err := RunLoad(c, p)
	if err != nil {
		t.Fatal(err)
	}
	return result
}

func TestLoadOracles(t *testing.T) {
	for _, mode := range []string{"sheaft", "grouped", "des", "sheaft_des"} {
		t.Run(mode, func(t *testing.T) {
			c := base()
			c.Mode = mode
			p := LoadProfile{Connections: 2000, QueueWait: 5000000, Next: []int{-1}}
			c.Times = make([]int64, 1200)
			if r := checkLoad(t, c, p); r.ServiceCompletions != 1000 {
				t.Fatalf("6 ms service on a 5 ms grid: %+v", r)
			}
			c.App.Mean = 1000
			c.Duration = 5000
			c.Times = make([]int64, 8)
			if r := checkLoad(t, c, p); r.ServiceCompletions != 5 {
				t.Fatalf("slot was not reused within a step: %+v", r)
			}
			c.DBSlots = 1
			c.DB = Law{"constant", 3000, 0, 1}
			p.Next[0] = 1
			c.Times = []int64{0, 0}
			if r := checkLoad(t, c, p); *r.MeanUS != 6000 || *r.P95US != 8000 || r.ServiceCompletions != 1 {
				t.Fatalf("PHP must stay held until DB completes at 4 and 8 ms: %+v", r)
			}
			c.DBSlots, p.Next[0], p.Connections = 0, -1, 32
			c.Slots, c.Deadline, c.App.Mean = 32, 10000000, 6000000
			c.Times = make([]int64, 33)
			if r := checkLoad(t, c, p); r.QueueExpired != 1 || r.OK != 32 || r.TimedOut != 0 || r.ServiceStarts != 32 {
				t.Fatalf("the 33rd request must expire before service: %+v", r)
			}
			c.App.Mean = 5000000
			if r := checkLoad(t, c, p); r.QueueExpired != 0 || r.OK != 33 {
				t.Fatalf("completion at the connection or client deadline must win: %+v", r)
			}
		})
	}
}

func TestLoadAnalyticLatency(t *testing.T) {
	p := LoadProfile{Connections: 10000, QueueWait: 5000000, Next: []int{-1}}
	for _, mode := range []string{"sheaft", "grouped", "des"} {
		c := base()
		c.Mode, c.Arrival, c.Rate = mode, "regular", 100
		for _, phase := range []float64{0, .25, .5, .75} {
			c.Phase = &phase
			r := checkLoad(t, c, p)
			if *r.MeanUS != 6000 || *r.P95US != 6000 {
				t.Fatalf("%s at phase %g: %+v", mode, phase, r)
			}
		}
		c.Phase, c.Arrival, c.App.Kind = nil, "poisson", "exp"
		c.Warm, c.Duration, c.Delta, c.Bin = 30000000, 3000000000, 50, 50
		r := checkLoad(t, c, p)
		mean, p95 := MM1(c.Rate, c.App.Mean)
		if math.Abs(*r.MeanUS/mean-1) > .05 || math.Abs(float64(*r.P95US)/p95-1) > .05 {
			t.Fatalf("M/M/1 %s: %+v", mode, r)
		}
		t.Logf("%s M/M/1 mean %.1f vs %.1f us, p95 %d vs %.1f us", mode, *r.MeanUS, mean, *r.P95US, p95)
	}
}

func TestLoadGroupedTransfer(t *testing.T) {
	c := base()
	c.Mode, c.Branches, c.Slots, c.DBSlots = "sheaft", 2, 100, 200
	c.App, c.DB = Law{"gamma", 5000, 4000, 100}, Law{"exp", 1000, 0, 100}
	c.Times = make([]int64, 200)
	p := LoadProfile{Next: []int{2, 2}, Connections: 100, QueueWait: 5000000,
		AppBands: []Band{{.5, 2000}, {1, 8000}}, DBBands: []Band{{.75, 500}, {1, 2500}}}
	graph := checkLoad(t, c, p)
	c.Mode = "grouped"
	direct := checkLoad(t, c, p)
	if !reflect.DeepEqual(graph, direct) || graph.OK != 200 || graph.GroupedStarts != 400 ||
		graph.ServiceDraws != 0 || graph.GroupDraws == 0 || graph.GroupDraws > 6 || graph.Events > 12 {
		t.Fatalf("batch did not propagate as counts: %+v / %+v", graph, direct)
	}
	t.Logf("200 requests, %d service starts, %d binomial draws, %d calendar events", graph.ServiceStarts, graph.GroupDraws, graph.Events)
}
