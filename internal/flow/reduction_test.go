package flow

import (
	"reflect"
	"testing"
)

func reductionCase() (Config, LoadProfile) {
	c := base()
	c.Mode, c.Arrival, c.Rate, c.Branches, c.DBSlots = "sheaft_des", "regular", 240, 2, 1
	c.Warm = 150000
	c.App = Law{Kind: "gamma", Mean: 5000, SD: 4000, Resolution: 100}
	c.DB = Law{Kind: "exp", Mean: 1000, Resolution: 100}
	c.Pacing = &StartLimit{WindowUS: 1000000, Rates: []float64{250, 350}}
	c.Deadline = 14500
	return c, LoadProfile{Connections: 2, QueueWait: 1500, Next: []int{2, 2}}
}

func TestReductionPhaseAndPacing(t *testing.T) {
	c, p := reductionCase()
	phase := .25
	c.Phase = &phase
	r, err := PrepareReduction(c, p, "one")
	if err != nil {
		t.Fatal(err)
	}
	if r.c.Rate != 120 || r.Factor != 2 || r.c.Branches != 1 || *r.c.Phase != (float64(r.Index)+phase)/2 ||
		r.c.Pacing.Rates[0] != 125 || c.Pacing.Rates[0] != 250 || p.Next[0] != 2 || r.p.Next[0] != 1 {
		t.Fatalf("invalid reduced configuration %+v", r)
	}
	raw, err := RunLoad(r.c, r.p)
	if err != nil {
		t.Fatal(err)
	}
	got, err := r.Run()
	if err != nil {
		t.Fatal(err)
	}
	*raw.Goodput *= 2
	if !reflect.DeepEqual(raw, got) || got.Offered != 720 {
		t.Fatalf("invalid expansion: %+v vs %+v", raw, got)
	}
}

func TestReductionFIFO(t *testing.T) {
	var expired, timed int64
	for i := 0; i < 18; i++ {
		c, p := reductionCase()
		c.Seed += uint64(i)
		if i%2 == 0 {
			c.Pacing = nil
		}
		p.Connections = 1 + i%4
		one, err := PrepareReduction(c, p, "one")
		if err != nil {
			t.Fatal(err)
		}
		guard, err := PrepareReduction(c, p, "guard")
		if err != nil || guard.Path != "fifo" {
			t.Fatalf("%+v %v", guard, err)
		}
		want, err := one.Run()
		if err != nil {
			t.Fatal(err)
		}
		got, err := guard.Run()
		if err != nil {
			t.Fatal(err)
		}
		want.PeakCalendar = 0
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("seed %d: FIFO %+v vs DES %+v", c.Seed, got, want)
		}
		expired += got.QueueExpired
		timed += got.TimedOut
	}
	if expired == 0 || timed == 0 {
		t.Fatal("both client failure modes must be exercised")
	}
}

func TestReductionFallback(t *testing.T) {
	for _, cause := range []string{"db", "pacing", "app"} {
		c, p := reductionCase()
		switch cause {
		case "db":
			c.DB.Mean = 3400
		case "pacing":
			c.Pacing.Rates[0] = c.Rate
		case "app":
			c.App.Mean = 8000
		}
		r, err := PrepareReduction(c, p, "guard")
		if err != nil || r.Path != "full" || r.Factor != 1 {
			t.Fatalf("missing fallback %s %v", cause, err)
		}
		expected, err := RunLoad(c, p)
		if err != nil {
			t.Fatal(err)
		}
		got, err := r.Run()
		if err != nil || !reflect.DeepEqual(got, expected) {
			t.Fatalf("full fallback changed %s: %v", cause, err)
		}
	}
	c, p := reductionCase()
	c.Limit = p.Connections
	r, err := PrepareReduction(c, p, "guard")
	if err != nil || r.Path != "representative" {
		t.Fatal("unsafe FIFO selection")
	}
	p.Next[1] = 0
	if _, err := PrepareReduction(c, p, "one"); err == nil {
		t.Fatal("accepted wrong graph")
	}
	c, p = reductionCase()
	c.Arrival = "poisson"
	if _, err := PrepareReduction(c, p, "guard"); err == nil {
		t.Fatal("accepted nonperiodic input")
	}
}
