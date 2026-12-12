package flow

import (
	"fmt"
	"math"
	"sort"
)

// LoadProfile is shared by both routing paths and both service operators.
// Direct routing already knows the two-stage topology.
type LoadProfile struct {
	Connections int
	QueueWait   int64
	Next        []int
	AppBands    []Band
	DBBands     []Band
	useGraph    bool
}

// A band gives the conditional probability of finishing in this interval
// given survival to its start, and the representative total duration.
type Band struct {
	Probability float64
	Duration    int64
}

func RunLoad(c Config, profile LoadProfile) (Result, error) {
	profile.useGraph = c.Mode == "sheaft" || c.Mode == "sheaft_des"
	switch c.Mode {
	case "sheaft", "sheaft_des":
		if len(profile.Next) != c.Branches {
			return Result{}, fmt.Errorf("graph and branch counts differ")
		}
		for _, next := range profile.Next {
			if (c.DBSlots > 0 && next != c.Branches) || (c.DBSlots == 0 && next != -1) {
				return Result{}, fmt.Errorf("unexpected target for the shared DB profile")
			}
		}
		if c.Mode == "sheaft_des" {
			// Preserve individual arrivals, FIFO entries and service draws.
			c.Mode = "des"
		} else {
			c.Mode = "tsfg"
		}
	case "grouped":
		c.Mode = "direct"
	case "des":
	default:
		return Result{}, fmt.Errorf("unsupported load mode %q", c.Mode)
	}
	if profile.Connections < 1 || profile.Connections > c.Limit ||
		profile.QueueWait < 1 || profile.QueueWait >= c.Deadline {
		return Result{}, fmt.Errorf("invalid ingress limits")
	}
	if c.Mode != "des" {
		if !validBands(c.Slots, c.App, profile.AppBands) || !validBands(c.DBSlots, c.DB, profile.DBBands) {
			return Result{}, fmt.Errorf("invalid service distribution for grouped transfers")
		}
	}
	return run(c, &profile)
}

func validBands(slots int, law Law, bands []Band) bool {
	if slots < 2 || law.Kind == "constant" {
		return true
	}
	for _, b := range bands {
		if math.IsNaN(b.Probability) || b.Probability < 0 || b.Probability > 1 || b.Duration < 0 {
			return false
		}
	}
	return len(bands) > 0 && bands[len(bands)-1].Probability == 1
}

type serviceBand struct {
	duration int64
	cdf      [][]float64
}

// Pascal recurrence for cumulative binomial probabilities. Each group
// needs one uniform per visited band, irrespective of its population.
func makeBands(bands []Band, capacity int) []serviceBand {
	var table []serviceBand
	for _, band := range bands {
		row := serviceBand{duration: band.Duration}
		p := band.Probability
		if p < 1 {
			row.cdf = make([][]float64, capacity+1)
			row.cdf[0] = []float64{1}
			for n := 1; n <= capacity; n++ {
				previous := row.cdf[n-1]
				curr := make([]float64, n+1)
				curr[0] = (1 - p) * previous[0]
				for k := 1; k < n; k++ {
					curr[k] = (1-p)*previous[k] + p*previous[k-1]
				}
				curr[n] = 1
				row.cdf[n] = curr
			}
		}
		table = append(table, row)
	}
	return table
}

const maxTableSize = 128

func (e *engine) prepareBands() {
	app := makeBands(e.load.AppBands, min(e.c.Slots, maxTableSize))
	for b := 0; b < e.c.Branches; b++ {
		e.nodes[b].bands = app
	}
	if e.c.DBSlots > 0 {
		e.nodes[e.c.Branches].bands = makeBands(e.load.DBBands, min(e.c.DBSlots, maxTableSize))
	}
}

func (e *engine) transfer(node int, at int64, w cohort) {
	s := &e.nodes[node]
	// Independent chunks bound the size of the binomial tables at larger scales.
	for left := w.n; left > 0; {
		remaining := min(left, maxTableSize)
		left -= remaining
		for _, band := range s.bands {
			count := remaining
			if band.cdf != nil {
				e.res.GroupDraws++
				count = sort.SearchFloat64s(band.cdf[remaining], 1-s.law.rng.Float64())
			}
			if count > 0 {
				w.n = count
				e.calendar.add(at+band.duration, node, w)
				remaining -= count
			}
			if remaining == 0 {
				break
			}
		}
	}
}

// Ingress sends requests to the next branch with a free connection. Spill
// goes into one shared FIFO. Its chronological head doubles as the expiry list.
func (e *engine) admit(a injection) {
	e.res.Injections++
	if a.measured {
		e.res.Offered += int64(a.count)
	}
	if e.waitCount > 0 {
		e.expire(a.at)
	}
	if a.count == 1 && e.outstanding[e.cursor] < e.load.Connections {
		e.startBranch(e.cursor, a.at, cohort{e.cursor, 1, a.at, a.measured})
		e.cursor = (e.cursor + 1) % e.c.Branches
		return
	}
	remaining := a.count
	for remaining > 0 {
		first := e.cursor
		available, rounds := 0, remaining
		for _, occupied := range e.outstanding {
			if space := e.load.Connections - occupied; space > 0 {
				available++
				rounds = min(rounds, space)
			}
		}
		if available == 0 {
			break
		}
		total := min(remaining, available*rounds)
		extra := total % available
		for offset := 0; offset < e.c.Branches; offset++ {
			b := (first + offset) % e.c.Branches
			if e.outstanding[b] == e.load.Connections {
				continue
			}
			n := total / available
			if extra > 0 {
				n++
				extra--
				e.cursor = (b + 1) % e.c.Branches
			}
			if n == 0 {
				break
			}
			e.startBranch(b, a.at, cohort{b, n, a.at, a.measured})
			remaining -= n
		}
	}
	if remaining == 0 {
		return
	}
	room := (e.c.Limit-e.load.Connections)*e.c.Branches - e.waitCount
	queued := min(remaining, room)
	if queued > 0 {
		e.waiting.put(cohort{-1, queued, a.at, a.measured}, e.c.Mode != "des")
		e.waitCount += queued
	}
	if a.measured {
		e.res.Dropped += int64(remaining - queued)
	}
}

func (e *engine) startBranch(b int, at int64, w cohort) {
	w.branch = b
	e.outstanding[b] += w.n
	e.nodes[b].queue.put(w, e.c.Mode != "des")
	e.pump(b, at)
}

func (e *engine) expire(at int64) {
	for e.waitCount > 0 {
		head := e.waiting.items[e.waiting.head]
		if at-head.birth <= e.load.QueueWait {
			break // a connection released exactly at the deadline can be used
		}
		e.waiting.take(head.n)
		e.waitCount -= head.n
		if head.measured {
			e.res.Dropped += int64(head.n)
			e.res.QueueExpired += int64(head.n)
		}
	}
}

func (e *engine) refill(branch int, at int64) {
	e.expire(at)
	for e.waitCount > 0 && e.outstanding[branch] < e.load.Connections {
		w := e.waiting.take(e.load.Connections - e.outstanding[branch])
		e.waitCount -= w.n
		e.startBranch(branch, at, w)
		e.cursor = (branch + 1) % e.c.Branches
	}
}
