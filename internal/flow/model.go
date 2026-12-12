// Package flow implements the research profile in integer microseconds.
package flow

import (
	"fmt"
	"math"
	"math/rand/v2"
)

type Law struct {
	Kind       string  `json:"kind"`
	Mean       float64 `json:"mean_us"`
	SD         float64 `json:"sd_us"`
	Resolution int64   `json:"resolution_us"`
}

type Config struct {
	Mode     string      `json:"mode"`
	Arrival  string      `json:"arrival"`
	Rate     float64     `json:"rate"`
	Phase    *float64    `json:"phase,omitempty"`
	Duration int64       `json:"duration_us"`
	Warm     int64       `json:"warm_us"`
	Delta    int64       `json:"delta_us"`
	Bin      int64       `json:"bin_us"`
	Branches int         `json:"branches"`
	Slots    int         `json:"slots_per_branch"`
	DBSlots  int         `json:"db_slots"`
	Limit    int         `json:"outstanding_limit_per_branch"`
	Deadline int64       `json:"deadline_us"`
	App      Law         `json:"app"`
	DB       Law         `json:"db"`
	Seed     uint64      `json:"seed"`
	Pacing   *StartLimit `json:"start_limit,omitempty"`
	// Used by deterministic conformance cases. Time zero is the start of warmup.
	Times []int64 `json:"times_us,omitempty"`
}

func (c Config) Validate() error {
	if c.Mode != "des" && c.Mode != "direct" && c.Mode != "tsfg" && c.Mode != "m0" && c.Mode != "sheaft" && c.Mode != "grouped" && c.Mode != "sheaft_des" {
		return fmt.Errorf("unknown mode %q", c.Mode)
	}
	if c.Arrival != "regular" && c.Arrival != "poisson" && c.Arrival != "trace" {
		return fmt.Errorf("unknown arrival %q", c.Arrival)
	}
	if c.Branches < 1 || c.Slots < 1 || c.DBSlots < 0 || c.Limit < 1 || c.Duration <= 0 || c.Warm < 0 || c.Deadline <= 0 || c.Delta < 1 || c.Bin < 1 {
		return fmt.Errorf("invalid capacities or durations")
	}
	if c.Arrival != "trace" && (c.Rate <= 0 || c.Rate > 1e6) {
		return fmt.Errorf("rate outside (0, 1e6]")
	}
	if c.Phase != nil && (*c.Phase < 0 || *c.Phase >= 1 || c.Arrival != "regular") {
		return fmt.Errorf("phase must be in [0,1) for periodic arrivals")
	}
	if c.Pacing != nil {
		if c.Slots != 1 {
			return fmt.Errorf("start limit requires one app slot per branch")
		}
		if err := c.Pacing.validate(); err != nil {
			return err
		}
	}
	for i, t := range c.Times {
		if t < 0 || (i > 0 && t < c.Times[i-1]) {
			return fmt.Errorf("trace must be ordered")
		}
	}
	laws := []Law{c.App}
	if c.DBSlots > 0 {
		laws = append(laws, c.DB)
	}
	for _, l := range laws {
		if l.Mean <= 0 || l.Resolution < 1 {
			return fmt.Errorf("invalid service law")
		}
		if l.Kind != "constant" && l.Kind != "exp" && l.Kind != "gamma" {
			return fmt.Errorf("unknown law %s", l.Kind)
		}
		if l.Kind == "gamma" && l.SD <= 0 {
			return fmt.Errorf("gamma needs positive sd")
		}
	}
	return nil
}

type sampler struct {
	law          Law
	rng          *rand.Rand
	shape, scale float64
}

func newSampler(l Law, seed, stream uint64) sampler {
	s := sampler{law: l, rng: rand.New(rand.NewPCG(seed, stream))}
	if l.Kind == "gamma" {
		s.shape = l.Mean * l.Mean / (l.SD * l.SD)
		s.scale = l.Mean / s.shape
	}
	return s
}
func gamma(r *rand.Rand, a float64) float64 {
	if a < 1 {
		return gamma(r, a+1) * math.Pow(1-r.Float64(), 1/a)
	}
	d := a - 1.0/3
	c := 1 / math.Sqrt(9*d)
	for {
		x := r.NormFloat64()
		v := 1 + c*x
		if v <= 0 {
			continue
		}
		v = v * v * v
		u := r.Float64()
		if u < 1-0.0331*x*x*x*x || math.Log(u) < 0.5*x*x+d*(1-v+math.Log(v)) {
			return d * v
		}
	}
}
func (s *sampler) draw() int64 {
	x := s.law.Mean
	switch s.law.Kind {
	case "exp":
		x *= s.rng.ExpFloat64()
	case "gamma":
		x = s.scale * gamma(s.rng, s.shape)
	}
	// The service law, including its rounding, is identical in every solver.
	return int64(math.Round(x/float64(s.law.Resolution))) * s.law.Resolution
}
