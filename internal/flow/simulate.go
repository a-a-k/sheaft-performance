package flow

import (
	"fmt"
	"math"
	"sort"
)

type Result struct {
	Offered            int64    `json:"offered"`
	OK                 int64    `json:"ok"`
	Dropped            int64    `json:"dropped"`
	TimedOut           int64    `json:"timed_out"`
	P95US              *int64   `json:"p95_us"`
	MeanUS             *float64 `json:"mean_us"`
	Goodput            *float64 `json:"goodput"`
	ServiceCompletions int64    `json:"window_completions"`
	ClientOutcomes     bool     `json:"client_outcomes"`
	Injections         int64    `json:"injection_updates"`
	Events             int64    `json:"service_events"`
	ServiceDraws       int64    `json:"service_draws"`
	PeakCalendar       int      `json:"peak_calendar"`
	QueueExpired       int64    `json:"queue_expired,omitempty"`
	ServiceStarts      int64    `json:"service_starts,omitempty"`
	GroupedStarts      int64    `json:"grouped_starts,omitempty"`
	GroupDraws         int64    `json:"binomial_draws,omitempty"`
}

type station struct {
	capacity, busy, next int
	queue                fifo
	law                  sampler
	bands                []serviceBand
	nextStart            float64
}
type engine struct {
	c           Config
	nodes       []station
	calendar    calendar
	outstanding []int
	cursor      int
	res         Result
	hist        []int64
	sum         float64
	windowOK    int64
	durations   map[int64]int
	keys        []int64
	load        *LoadProfile
	waiting     fifo
	waitCount   int
	useNext     bool
}

func Run(c Config) (Result, error) {
	if c.Pacing != nil {
		return Result{}, fmt.Errorf("a start limit requires RunLoad")
	}
	if c.Mode == "sheaft" || c.Mode == "sheaft_des" || c.Mode == "grouped" {
		return Result{}, fmt.Errorf("mode %s requires a load profile", c.Mode)
	}
	return run(c, nil)
}

func run(c Config, load *LoadProfile) (Result, error) {
	if err := c.Validate(); err != nil {
		return Result{}, err
	}
	e := engine{c: c, load: load, outstanding: make([]int, c.Branches), durations: make(map[int64]int)}
	e.useNext = c.Mode == "tsfg" || c.Mode == "m0" || (load != nil && load.useGraph)
	next := -1
	if c.DBSlots > 0 {
		next = c.Branches
	}
	for b := 0; b < c.Branches; b++ {
		if load != nil && load.useGraph {
			next = load.Next[b]
		}
		e.nodes = append(e.nodes, station{capacity: c.Slots, next: next, law: newSampler(c.App, c.Seed, uint64(10+b))})
	}
	if c.DBSlots > 0 {
		e.nodes = append(e.nodes, station{capacity: c.DBSlots, next: -1, law: newSampler(c.DB, c.Seed, 999)})
	}
	if load != nil && c.Mode != "des" {
		e.prepareBands()
	}
	e.res.ClientOutcomes = c.Mode != "m0"
	src := newSource(c)
	for a, ok := src.next(); ok; a, ok = src.next() {
		e.through(a.at)
		if load != nil {
			e.admit(a)
		} else {
			e.inject(a)
		}
	}
	for len(e.calendar.items) > 0 {
		e.complete(e.calendar.pop())
	}
	if e.waitCount != 0 {
		return e.res, fmt.Errorf("unfinished ingress queue")
	}
	for i := range e.nodes {
		if e.nodes[i].busy != 0 || len(e.nodes[i].queue.items) != 0 {
			return e.res, fmt.Errorf("unfinished work at node %d", i)
		}
	}
	return e.finish()
}

func (e *engine) finish() (Result, error) {
	c := e.c
	if e.res.ClientOutcomes {
		if e.res.Offered != e.res.OK+e.res.TimedOut+e.res.Dropped {
			return e.res, fmt.Errorf("client conservation failed")
		}
		x := float64(e.windowOK) * 1e6 / float64(c.Duration)
		e.res.Goodput = &x
		if e.res.OK > 0 {
			mean := e.sum / float64(e.res.OK)
			e.res.MeanUS = &mean
			var total int64
			for i, n := range e.hist {
				total += n
				if total >= (95*e.res.OK+99)/100 {
					p := int64(i) * 100
					e.res.P95US = &p
					break
				}
			}
		}
	}
	return e.res, nil
}
func (e *engine) through(t int64) {
	for len(e.calendar.items) > 0 && e.calendar.items[0].at <= t {
		e.complete(e.calendar.pop())
	}
}
func (e *engine) inject(a injection) {
	e.res.Injections++
	if a.measured {
		e.res.Offered += int64(a.count)
	}
	for offset := 0; offset < min(a.count, e.c.Branches); offset++ {
		b := (e.cursor + offset) % e.c.Branches
		n := 1 + (a.count-1-offset)/e.c.Branches
		admit := min(n, e.c.Limit-e.outstanding[b])
		if a.measured {
			e.res.Dropped += int64(n - admit)
		}
		if admit == 0 {
			continue
		}
		w := cohort{b, admit, a.birth, a.measured}
		if e.c.Mode == "m0" {
			w.birth = 0
		}
		e.outstanding[b] += admit
		e.nodes[b].queue.put(w, e.c.Mode != "des")
		e.pump(b, a.at)
	}
	e.cursor = (e.cursor + a.count) % e.c.Branches
}
func (e *engine) pump(node int, t int64) {
	s := &e.nodes[node]
	for s.busy < s.capacity && s.queue.head < len(s.queue.items) {
		w := s.queue.take(s.capacity - s.busy)
		s.busy += w.n
		if e.load != nil {
			e.res.ServiceStarts += int64(w.n)
			if w.n > 1 {
				e.res.GroupedStarts += int64(w.n)
			}
		}
		if w.n == 1 || s.law.law.Kind == "constant" {
			e.res.ServiceDraws++
			start := t
			if e.c.Pacing != nil && node < e.c.Branches {
				// FIFO and one slot let us reserve the next start now. The
				// previous DB reply has already released this branch.
				start = e.c.Pacing.reserve(&s.nextStart, t, e.c.Branches)
			}
			e.calendar.add(start+s.law.draw(), node, w)
		} else if e.load != nil {
			e.transfer(node, t, w)
		} else {
			// Equal completion times from a batch become one calendar entry.
			// Every draw uses the same service law as the per-request DES.
			for i := 0; i < w.n; i++ {
				d := s.law.draw()
				if e.durations[d] == 0 {
					e.keys = append(e.keys, d)
				}
				e.durations[d]++
			}
			e.res.ServiceDraws += int64(w.n)
			sort.Slice(e.keys, func(i, j int) bool { return e.keys[i] < e.keys[j] })
			for _, d := range e.keys {
				w.n = e.durations[d]
				e.calendar.add(t+d, node, w)
				delete(e.durations, d)
			}
			e.keys = e.keys[:0]
		}
		e.res.PeakCalendar = max(e.res.PeakCalendar, len(e.calendar.items))
	}
}
func (e *engine) complete(ev event) {
	e.res.Events++
	next := -1
	if e.useNext {
		next = e.nodes[ev.node].next
	} else if e.c.DBSlots > 0 && ev.node < e.c.Branches {
		next = e.c.Branches
	}
	if next >= 0 {
		e.nodes[next].queue.put(ev.work, e.c.Mode != "des")
		e.pump(next, ev.at)
		return // the application slot remains occupied during the DB visit
	}
	w := ev.work
	e.outstanding[w.branch] -= w.n
	e.nodes[w.branch].busy -= w.n
	if ev.node != w.branch {
		e.nodes[ev.node].busy -= w.n
		e.pump(ev.node, ev.at)
	}
	e.pump(w.branch, ev.at)
	if e.waitCount > 0 {
		e.refill(w.branch, ev.at)
	}
	e.record(ev.at, w)
}

func (e *engine) record(at int64, w cohort) {
	inWindow := at > e.c.Warm && at <= e.c.Warm+e.c.Duration
	if inWindow {
		e.res.ServiceCompletions += int64(w.n)
	}
	if !e.res.ClientOutcomes {
		return
	}
	latency := max(int64(0), at-w.birth)
	if latency > e.c.Deadline {
		if w.measured {
			e.res.TimedOut += int64(w.n)
		}
		return
	}
	if inWindow {
		e.windowOK += int64(w.n)
	}
	if !w.measured {
		return
	}
	e.res.OK += int64(w.n)
	e.sum += float64(latency) * float64(w.n)
	bin := (latency + 99) / 100
	if bin >= int64(len(e.hist)) {
		e.hist = append(e.hist, make([]int64, bin-int64(len(e.hist))+1)...)
	}
	e.hist[bin] += int64(w.n)
}

// MM1 gives the steady-state response law for one exponential FCFS server.
func MM1(rate, meanUS float64) (float64, float64) {
	mean := 1e6 / (1e6/meanUS - rate)
	return mean, math.Log(20) * mean
}
