package flow

import (
	"math"
	"math/rand/v2"
)

type injection struct {
	at, birth int64
	count     int
	measured  bool
}
type source struct {
	c      Config
	index  int64
	phase  float64
	nextUS float64
	rng    *rand.Rand
}

func newSource(c Config) *source {
	r := rand.New(rand.NewPCG(c.Seed, 1))
	s := &source{c: c, rng: r, phase: r.Float64()}
	if c.Phase != nil {
		s.phase = *c.Phase
	}
	if c.Arrival == "poisson" {
		s.nextUS = r.ExpFloat64() * 1e6 / c.Rate
	}
	return s
}
func (s *source) peek() int64 {
	switch s.c.Arrival {
	case "trace":
		if s.index >= int64(len(s.c.Times)) {
			return math.MaxInt64
		}
		return s.c.Times[s.index]
	case "poisson":
		return int64(s.nextUS)
	default:
		return int64((float64(s.index) + s.phase) * 1e6 / s.c.Rate)
	}
}
func (s *source) advance() {
	s.index++
	if s.c.Arrival == "poisson" {
		s.nextUS += s.rng.ExpFloat64() * 1e6 / s.c.Rate
	}
}
func (s *source) next() (injection, bool) {
	first := s.peek()
	stop := s.c.Warm + s.c.Duration
	if first >= stop {
		return injection{}, false
	}
	if s.c.Mode == "des" {
		s.advance()
		return injection{first, first, 1, first >= s.c.Warm}, true
	}
	end := min((first/s.c.Delta+1)*s.c.Delta, (first/s.c.Bin+1)*s.c.Bin, stop)
	if first < s.c.Warm {
		end = min(end, s.c.Warm)
	}
	i := s.index
	last := first
	if s.c.Arrival == "regular" {
		// Count periodic arrivals in [first,end) without expanding the trace.
		s.index = max(i+1, int64(math.Ceil(float64(end)*s.c.Rate/1e6-s.phase)))
		for s.index > i+1 && int64((float64(s.index-1)+s.phase)*1e6/s.c.Rate) >= end {
			s.index--
		}
		for s.peek() < end {
			s.index++
		}
		last = int64((float64(s.index-1) + s.phase) * 1e6 / s.c.Rate)
	} else {
		for s.peek() < end {
			last = s.peek()
			s.advance()
		}
	}
	at := first + (last-first)/2
	birth := first/s.c.Bin*s.c.Bin + s.c.Bin/2
	// A known common start needs no age approximation, for any input format.
	if first == last {
		birth = first
	}
	return injection{at, birth, int(s.index - i), first >= s.c.Warm}, true
}
