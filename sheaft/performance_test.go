//go:build sheaft

package simulation

import (
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"github.com/MB3R-Lab/Sheaft/internal/flow"
	"github.com/MB3R-Lab/Sheaft/internal/model"
)

func TestPerformanceRepeated(t *testing.T) {
	a := []string{"in", "proxy", "app", "db"}
	b := []string{"in", "proxy2", "app2", "db"}
	if err := CheckRepeatedRoutes([][]string{a, b}); err != nil {
		t.Fatal(err)
	}
	for i := range b {
		bad := append([]string(nil), b...)
		if i == 0 || i == 3 {
			bad[i] = "different"
		} else {
			bad[i] = a[i]
		}
		if CheckRepeatedRoutes([][]string{a, bad}) == nil {
			t.Fatalf("accepted invalid routes: %v %v", a, bad)
		}
	}
}

func TestPerformanceGraph(t *testing.T) {
	path := os.Getenv("SHEAFT_LOAD_MODEL")
	c := flow.Config{Mode: "sheaft", Arrival: "regular", Rate: 27900, Duration: 2000000, Delta: 5000,
		Bin: 10000, Branches: 2, Slots: 100, DBSlots: 100, Limit: 102400, Deadline: 10000000, Seed: 123,
		App: flow.Law{Kind: "gamma", Mean: 5000, SD: 4000, Resolution: 100},
		DB:  flow.Law{Kind: "exp", Mean: 1000, Resolution: 100}}
	p, paths, err := NewLoadProfile(c, path, "haproxy:GET /", 3200, 5000000)
	if err != nil || len(paths) != 2 {
		t.Fatalf("Sheaft route resolution: %v, %v", paths, err)
	}
	graph, err := flow.RunLoad(c, p)
	if err != nil {
		t.Fatal(err)
	}
	c.Mode = "grouped"
	direct, err := flow.RunLoad(c, p)
	if err != nil || !reflect.DeepEqual(graph, direct) || graph.GroupedStarts == 0 || graph.GroupDraws == 0 {
		t.Fatalf("direct/grouped mismatch %v: %+v vs %+v", err, graph, direct)
	}
	t.Logf("routes: %v, grouped %d of %d service starts", paths, graph.GroupedStarts, graph.ServiceStarts)
	c.Mode = "sheaft_des"
	p, paths, err = NewLoadProfile(c, path, "haproxy:GET /", 3200, 5000000)
	if err != nil || len(paths) != 2 || len(p.AppBands)+len(p.DBBands) != 0 {
		t.Fatalf("individual graph profile: %v %+v", err, p)
	}
	individual, err := flow.RunLoad(c, p)
	if err != nil || individual.Injections != 55800 || individual.GroupedStarts != 0 {
		t.Fatalf("grouped arrivals or service in graph DES: %v %+v", err, individual)
	}
	c.Mode = "des"
	reference, err := flow.RunLoad(c, flow.LoadProfile{Connections: 3200, QueueWait: 5000000})
	if err != nil || !reflect.DeepEqual(individual, reference) {
		t.Fatalf("individual routing mismatch: %v", err)
	}
	c.Mode = "sheaft_des"
	p.Next[0] = -1
	if _, err := flow.RunLoad(c, p); err == nil {
		t.Fatal("graph DES ignored a missing synchronous DB transition")
	}
	mdl, err := model.LoadFromFile(path)
	if err != nil {
		t.Fatal(err)
	}
	mdl.Edges[0].Blocking = false
	modified := filepath.Join(t.TempDir(), "nonblocking.json")
	raw, err := json.Marshal(mdl)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(modified, raw, 0600); err != nil {
		t.Fatal(err)
	}
	for _, mode := range []string{"sheaft", "sheaft_des"} {
		c.Mode = mode
		if _, _, err := NewLoadProfile(c, modified, "haproxy:GET /", 3200, 5000000); err == nil {
			t.Fatal("a nonblocking route was silently treated as a second synchronous branch")
		}
	}
}

func TestPerformanceMoments(t *testing.T) {
	for _, law := range []flow.Law{
		{Kind: "gamma", Mean: 5000, SD: 4000, Resolution: 100},
		{Kind: "gamma", Mean: 28000, SD: 900, Resolution: 100},
		{Kind: "exp", Mean: 1000, Resolution: 100},
	} {
		for _, step := range []int64{1000, 5000, 10000} {
			tail, mean := 1.0, 0.0
			for _, b := range ServiceBands(law, step, 100) {
				mean += tail * b.Probability * float64(b.Duration)
				tail *= 1 - b.Probability
			}
			if tail != 0 || math.Abs(mean-law.Mean) > float64(law.Resolution)/2 {
				t.Fatalf("%+v at %d us: mean %g remaining mass %g", law, step, mean, tail)
			}
		}
	}
}
