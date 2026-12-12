//go:build sheaft

package simulation

import (
	"fmt"
	"slices"
	"sort"
	"strconv"
	"strings"
)

// NineProfile describes the one-core, open workload in exps/predict_ability.
// All times are integer milliseconds. Service draws are consumed in start order.
type NineProfile struct {
	Branches, Horizon, Gate, Connections, Timeout int
	Engine, Model                                 string
}

type NinePlan struct {
	NineProfile
	Paths  [][]string
	via    []int
	target []int
	// Optional diagnostic hook. Ordinary measurements leave it unset.
	OnGrant func(t, id int)
}

// Compile the route table from Sheaft's predicate-checked diagnostic paths.
// The direct controls are given the same topology in canonical numeric order.
func CompileNine(c NineProfile) (*NinePlan, error) {
	if c.Branches < 1 || c.Branches > 2 || c.Horizon <= 0 || c.Timeout != 10000 || c.Gate != 20 || c.Connections != 1024 {
		return nil, fmt.Errorf("unsupported Ninevskiy profile %+v", c)
	}
	p := &NinePlan{NineProfile: c, via: make([]int, c.Branches), target: make([]int, c.Branches)}
	switch c.Engine {
	case "sheaft":
		paths, err := loadSynchronousPaths(c.Model, "haproxy:GET /", 3)
		if err != nil {
			return nil, err
		}
		if len(paths) != c.Branches {
			return nil, fmt.Errorf("missing Sheaft path")
		}
		sort.Slice(paths, func(i, j int) bool { return paths[i][1] < paths[j][1] })
		for i, r := range paths {
			proxy, err1 := strconv.Atoi(strings.TrimPrefix(r[1], "nginx"))
			app, err2 := strconv.Atoi(strings.TrimPrefix(r[2], "wp"))
			if err1 != nil || err2 != nil || r[0] != "haproxy" || proxy != i+1 || app < 1 || app > c.Branches ||
				!strings.HasPrefix(r[1], "nginx") || !strings.HasPrefix(r[2], "wp") ||
				slices.Contains(p.target[:i], app-1) {
				return nil, fmt.Errorf("unmapped resource in %v", r)
			}
			p.via[i] = proxy - 1
			p.target[proxy-1] = app - 1
		}
		p.Paths = paths
	case "direct", "fifo":
		for i := range p.via {
			p.via[i], p.target[i] = i, i
		}
	default:
		return nil, fmt.Errorf("unknown solver %q", c.Engine)
	}
	return p, nil
}

type NineOutcome struct {
	ID, Start, End int
	OK             bool
	tie            int
}
type NineResult struct {
	Started, Answered, OK, Pending, Admitted, GateReject, AtLimit, Cancelled, Draws, Peak int
	Fast                                                                                  bool
}
type nineLane struct {
	wait                      []int
	head, active, free, order int
}

// The two proxy services each hold a gate for four milliseconds. Their
// release clocks can be checked directly in the ordered stream.
type nineGate struct {
	releases    [20]int
	head, count int
}

func (g *nineGate) take(t int) bool {
	for g.count > 0 && g.releases[g.head] <= t {
		g.head = (g.head + 1) % len(g.releases)
		g.count--
	}
	if g.count == len(g.releases) {
		return false
	}
	g.releases[(g.head+g.count)%len(g.releases)] = t + 4
	g.count++
	return true
}

func (p *NinePlan) Solve(arrivals, draws []int) ([]NineOutcome, NineResult, error) {
	var res NineResult
	fast := p.Engine == "fifo"
	for i, t := range arrivals {
		if t < 0 || (i > 0 && arrivals[i-1] > t) {
			return nil, res, fmt.Errorf("unordered start tape")
		}
		if i >= p.Gate && t-arrivals[i-p.Gate] < 4 {
			fast = false
		}
	}
	// A four-ms gate of 20 implies at most 40 active HAProxy forwarding
	// connections, below 1024. Nginx holds its connection until WP returns.
	res.Fast = fast
	n := sort.SearchInts(arrivals, p.Horizon)
	res.Started = n
	rows := make([]NineOutcome, n)
	for i, s := range arrivals[:n] {
		// The user sends after 2 ms. A timed-out response travels another 2.
		rows[i] = NineOutcome{i + 1, s, s + p.Timeout + 4, false, len(rows) + i}
	}
	var gates [3]nineGate
	var wp [2]nineLane
	for j := 0; j < p.Branches; j++ {
		wp[j].active = -1
	}
	pos, cursor := 0, 0
	for {
		t := p.Horizon
		if pos < n {
			t = min(t, arrivals[pos]+6)
		}
		for b := 0; b < p.Branches; b++ {
			q := &wp[b]
			if q.active >= 0 {
				t = min(t, q.free)
			}
			if q.head < len(q.wait) {
				s := arrivals[q.wait[q.head]]
				if q.active < 0 {
					t = min(t, max(q.free, s+10))
				}
				t = min(t, s+p.Timeout+6)
			}
		}
		if t >= p.Horizon {
			break
		}
		// At the same millisecond an idle server starts immediately. A busy
		// server releases its Resource before dispatching its queued work.
		// Tied releases preserve service-start order.
		var ready, priority, closing [2]int
		k := 0
		for b := 0; b < p.Branches; b++ {
			q := &wp[b]
			if q.active >= 0 && q.free == t {
				q.active = -1
			}
			for q.head < len(q.wait) {
				i := q.wait[q.head]
				cancel := arrivals[i] + p.Timeout + 6
				// When a release and cancellation tie, both were scheduled
				// two ms earlier. A draw starting during the last two ms
				// schedules its response after the pending client timeout.
				cancelFirst := cancel == t && q.free == t && draws[q.order] <= 2
				if q.active < 0 && arrivals[i]+10 <= t && !cancelFirst {
					ready[k] = b
					priority[k] = i
					if cancel == t {
						// The cancellation also wakes the outer AnyOf.
						priority[k] = i - n
					} else if q.free == t {
						priority[k] = n + q.order
					}
					k++
					break
				}
				if cancel > t {
					break
				}
				q.head++
				// The proxy's wait_for_results process observes a queued
				// cancellation after new admissions in this millisecond.
				closing[b]++
				res.Cancelled++
			}
		}
		if k == 2 && priority[1] < priority[0] {
			ready[0], ready[1] = ready[1], ready[0]
		}
		for _, b := range ready[:k] {
			q := &wp[b]
			i := q.wait[q.head]
			q.head++
			if res.Draws >= len(draws) || draws[res.Draws] < 0 {
				return nil, res, fmt.Errorf("bad service tape")
			}
			if p.OnGrant != nil {
				p.OnGrant(t, i+1)
			}
			// In the original System.process_ the single core stays occupied
			// while the successful response is traveling back to the client.
			q.active, q.free, q.order = i, t+draws[res.Draws]+2, res.Draws
			res.Draws++
			// A zero-time service starting at the client deadline is
			// dispatched after the timeout callback. Both responses arrive
			// at the same time, so the already scheduled KO wins that tie.
			if q.free < rows[i].End || (q.free == rows[i].End && draws[q.order] > 0) {
				rows[i].End, rows[i].OK, rows[i].tie = q.free, true, q.order
				// A zero-length draw schedules the service event at the
				// current tick, behind the already pending client timeout.
				// Both responses then travel for the same two milliseconds.
				if draws[q.order] == 0 {
					rows[i].tie += 2 * n
				}
			}
		}
		for pos < n && arrivals[pos]+6 == t {
			i := pos
			pos++
			if !fast && !gates[0].take(t-4) {
				rows[i].End = arrivals[i] + 4
				res.GateReject++
				continue
			}
			cursor = (cursor + 1) % p.Branches // the original strategy increments before use
			proxy, app := cursor, cursor
			if !fast {
				proxy = p.via[cursor]
				if !gates[1+proxy].take(t) {
					rows[i].End = t + 2
					res.GateReject++
					continue
				}
				app = p.target[proxy]
			}
			q := &wp[app]
			count := len(q.wait) - q.head + closing[app]
			if q.active >= 0 {
				count++
			}
			if count >= p.Connections {
				// No immediate KO: the original process returns silently.
				res.AtLimit++
				continue
			}
			q.wait = append(q.wait, i)
			res.Peak = max(res.Peak, count+1)
			res.Admitted++
		}
	}
	// SimPy stops before events exactly at the horizon. The log contains
	// completions only. Keep unanswered starts separately in the counters.
	answered := rows[:0]
	for _, r := range rows {
		if r.End >= p.Horizon {
			continue
		}
		answered = append(answered, r)
		if r.OK {
			res.OK++
		}
	}
	res.Answered = len(answered)
	res.Pending = n - len(answered)
	sort.Slice(answered, func(i, j int) bool {
		a, b := answered[i], answered[j]
		if a.End != b.End {
			return a.End < b.End
		}
		return a.tie < b.tie
	})
	return answered, res, nil
}
