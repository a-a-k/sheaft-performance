package flow

import (
	"fmt"
	"math"
	"math/rand/v2"
)

// Reduction records the offered utilizations before any clients leave the system.
// Only the predicted throughput is extrapolated. Raw client counts, event counts
// and statistical precision always refer to the actual simulated arrivals.
type Reduction struct {
	Rule    string  `json:"rule"`
	Path    string  `json:"path"`
	Factor  int     `json:"factor"`
	Index   int     `json:"index"`
	DBLoad  float64 `json:"db_load"`
	AppLoad float64 `json:"app_load"`
	c       Config
	p       LoadProfile
}

func PrepareReduction(c Config, p LoadProfile, rule string) (*Reduction, error) {
	if err := c.Validate(); err != nil {
		return nil, err
	}
	if (rule != "one" && rule != "guard") || (c.Mode != "des" && c.Mode != "sheaft_des") ||
		c.Arrival != "regular" || c.Branches < 2 || c.DBSlots < 1 {
		return nil, fmt.Errorf("expected regular arrivals, repeated branches, a shared DB and individual service")
	}
	if p.Connections < 1 || p.Connections > c.Limit || p.QueueWait < 1 || p.QueueWait >= c.Deadline {
		return nil, fmt.Errorf("invalid connection limits")
	}
	if c.Mode == "sheaft_des" {
		if len(p.Next) != c.Branches {
			return nil, fmt.Errorf("missing branch targets")
		}
		for _, next := range p.Next {
			if next != c.Branches {
				return nil, fmt.Errorf("branches must share a database")
			}
		}
	}
	b := float64(c.Branches)
	r := &Reduction{Rule: rule, Path: "full", Factor: 1, Index: -1, c: c, p: p,
		DBLoad:  c.Rate * c.DB.Mean / 1e6 / float64(c.DBSlots),
		AppLoad: c.Rate * (c.App.Mean + c.DB.Mean) / 1e6 / b / float64(c.Slots)}
	if rule == "guard" {
		if r.DBLoad >= .8 || r.AppLoad >= 1 {
			return r, nil
		}
		if c.Pacing != nil {
			for _, rate := range c.Pacing.Rates {
				if rate <= c.Rate {
					return r, nil
				}
			}
		}
	}

	// Preserve the phase of one round-robin subsequence. Contention for the
	// database and spill to other branches are intentionally absent here.
	r.Factor = c.Branches
	r.Index = rand.New(rand.NewPCG(c.Seed, 701)).IntN(c.Branches)
	phase := (float64(r.Index) + newSource(c).phase) / b
	r.c.Phase = &phase
	r.c.Rate /= b
	r.c.Branches = 1
	if c.Mode == "sheaft_des" {
		r.p.Next = []int{1}
	}
	if c.Pacing != nil {
		rates := make([]float64, len(c.Pacing.Rates))
		for i, v := range c.Pacing.Rates {
			rates[i] = v / b
		}
		r.c.Pacing = &StartLimit{WindowUS: c.Pacing.WindowUS, Rates: rates}
	}
	if err := r.c.Validate(); err != nil {
		return nil, err
	}
	r.Path = "representative"
	// Even an idle connection pool cannot overflow the ingress buffer in
	// this case: all arrivals within the wait interval fit simultaneously.
	required := math.Ceil(r.c.Rate*float64(p.QueueWait)/1e6) + 1
	if rule == "guard" && c.Slots == 1 && required <= float64(c.Limit-p.Connections) {
		r.Path = "fifo"
	}
	return r, nil
}

func (r *Reduction) Run() (Result, error) {
	var out Result
	var err error
	if r.Path == "fifo" {
		out, err = singleFIFO(r.c, r.p)
	} else {
		out, err = RunLoad(r.c, r.p)
	}
	if err == nil && out.Goodput != nil {
		*out.Goodput *= float64(r.Factor)
	}
	return out, err
}

// A lone PHP slot is held through the DB reply. Completions are ordered, so
// connection j becomes free at the completion of the j-th prior admitted job
// in the ring. An expired request consumes neither a connection nor a draw.
func singleFIFO(c Config, p LoadProfile) (Result, error) {
	c.Mode = "des"
	e := engine{c: c}
	e.res.ClientOutcomes = true
	src := newSource(c)
	app, db := newSampler(c.App, c.Seed, 10), newSampler(c.DB, c.Seed, 999)
	releases := make([]int64, p.Connections)
	var ready float64
	var finish int64
	head := 0
	for a, ok := src.next(); ok; a, ok = src.next() {
		e.res.Injections++
		if a.measured {
			e.res.Offered++
		}
		if releases[head]-a.at > p.QueueWait {
			if a.measured {
				e.res.Dropped++
				e.res.QueueExpired++
			}
			continue
		}
		start := max(finish, a.at)
		if c.Pacing != nil {
			start = c.Pacing.reserve(&ready, start, 1)
		}
		finish = start + app.draw() + db.draw()
		releases[head] = finish
		head = (head + 1) % p.Connections
		e.res.ServiceStarts += 2
		e.res.ServiceDraws += 2
		e.res.Events += 2 // logical service completions, no event calendar
		e.record(finish, cohort{0, 1, a.at, a.measured})
	}
	return e.finish()
}
