package flow

import (
	"fmt"
	"math"
)

// StartLimit separates an idle server's latency from sustained throughput.
// The periodic capacities apply to all branches together, in requests/s.
type StartLimit struct {
	WindowUS int64     `json:"window_us"`
	Rates    []float64 `json:"rates"`
}

func (p *StartLimit) validate() error {
	if p.WindowUS <= 0 || len(p.Rates) == 0 {
		return fmt.Errorf("missing capacity windows")
	}
	var work float64
	for _, r := range p.Rates {
		if math.IsNaN(r) || r < 0 || r > 1e6 {
			return fmt.Errorf("invalid capacity %v", r)
		}
		work += r * float64(p.WindowUS)
	}
	if work < 1e6 {
		return fmt.Errorf("capacity period must serve at least one request")
	}
	return nil
}

// An idle branch can start immediately. Each start spends one unit of
// future capacity, integrated across any changes in the common rate.
// Keep the fractional clock between starts to avoid cumulative rounding.
func (p *StartLimit) reserve(ready *float64, at int64, branches int) int64 {
	start := math.Max(float64(at), *ready)
	pos := start
	left := float64(branches) * 1e6
	width := float64(p.WindowUS)
	for {
		i := int64(math.Floor(pos / width))
		rate := p.Rates[i%int64(len(p.Rates))]
		end := float64(i+1) * width
		available := (end - pos) * rate
		if rate > 0 && available >= left {
			*ready = pos + left/rate
			return int64(math.Ceil(start))
		}
		left -= available
		pos = end
	}
}
