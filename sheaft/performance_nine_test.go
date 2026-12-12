//go:build sheaft

package simulation

import "testing"

func TestPerformanceNineTimeline(t *testing.T) {
	c := NineProfile{Branches: 1, Horizon: 30000, Timeout: 10000, Gate: 20, Connections: 1024, Engine: "direct"}
	plan, err := CompileNine(c)
	if err != nil {
		t.Fatal(err)
	}
	rows, r, err := plan.Solve([]int{0, 1, 2, 3, 29988, 30000}, []int{6, 0, 10030, 0, 0})
	if err != nil || r.Started != 5 || r.Pending != 1 || r.Cancelled != 1 || r.OK != 2 ||
		len(rows) != 4 || rows[0].End != 18 || rows[1].End != 20 || rows[2].End != 10006 || rows[3].End != 10007 {
		t.Fatalf("timeline %+v %+v %v", rows, r, err)
	}
	c.Branches = 2
	plan, err = CompileNine(c)
	if err != nil {
		t.Fatal(err)
	}
	rows, r, err = plan.Solve([]int{0, 0, 0, 0}, []int{2, 2, 1, 8})
	if err != nil || r.OK != 4 || rows[0].ID != 1 || rows[1].ID != 2 || rows[2].ID != 3 || rows[2].End != 17 || rows[3].End != 24 {
		t.Fatalf("ordered ties %+v %+v %v", rows, r, err)
	}
}
func TestPerformanceNineGates(t *testing.T) {
	plan, err := CompileNine(NineProfile{Branches: 1, Horizon: 30000, Timeout: 10000, Gate: 20, Connections: 1024, Engine: "fifo"})
	if err != nil {
		t.Fatal(err)
	}
	rows, r, err := plan.Solve(make([]int, 21), make([]int, 21))
	if err != nil || r.Fast || r.GateReject != 1 || rows[0].End != 4 || rows[0].ID != 21 || rows[0].OK {
		t.Fatalf("gate %+v %+v %v", rows, r, err)
	}
}
