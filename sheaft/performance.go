//go:build sheaft

// This file is compiled inside the pinned Sheaft internal/simulation package.
package simulation

import (
	"fmt"
	"math"
	"slices"

	"github.com/MB3R-Lab/Sheaft/internal/artifact"
	"github.com/MB3R-Lab/Sheaft/internal/flow"
	"github.com/MB3R-Lab/Sheaft/internal/model"
	"github.com/MB3R-Lab/Sheaft/internal/predicates"
	"gonum.org/v1/gonum/mathext"
)

// LoadRoutes resolves the same synchronous paths and success predicate as
// Sheaft's artifact analysis. Each supported path holds PHP until the DB reply.
func LoadRoutes(path, endpoint string) ([][]string, error) {
	return loadSynchronousPaths(path, endpoint, 4)
}

// In the diploma profile WordPress includes the database service time.
func loadSynchronousPaths(path, endpoint string, depth int) ([][]string, error) {
	loaded, err := artifact.Load(path)
	if err != nil {
		return nil, err
	}
	ctx, err := buildAdvancedContext(loaded, loaded.Predicates, nil)
	if err != nil {
		return nil, err
	}
	plan, ok := ctx.endpointByID[endpoint]
	if !ok || plan.Mode != endpointModePredicate || len(plan.DiagnosticPaths) == 0 {
		return nil, fmt.Errorf("load profile needs an endpoint with a predicate and synchronous paths")
	}
	var routes [][]string
	apps := make(map[string]bool)
	for _, route := range plan.DiagnosticPaths {
		nodes := route.Services
		if len(nodes) != depth || len(route.EdgeIDs) != depth-1 || apps[nodes[2]] {
			return nil, fmt.Errorf("invalid synchronous load route %v", nodes)
		}
		if depth == 4 && len(routes) > 0 && nodes[3] != routes[0][3] {
			return nil, fmt.Errorf("this profile requires a single shared database")
		}
		for _, id := range route.EdgeIDs {
			edge := ctx.edges[id]
			if !edge.Blocking || edge.Kind != model.EdgeKindSync {
				return nil, fmt.Errorf("unsupported nonblocking edge %s", id)
			}
		}
		if !predicates.Evaluate(plan.Predicate, func(id string) bool { return slices.Contains(nodes, id) }) {
			return nil, fmt.Errorf("route %s alone cannot satisfy the endpoint predicate", route.ID)
		}
		apps[nodes[2]] = true
		routes = append(routes, nodes)
	}
	return routes, nil
}

// CheckRepeatedRoutes rejects resources shared by branches other than the
// ingress and database. Per-branch parameters come from one common profile.
func CheckRepeatedRoutes(routes [][]string) error {
	if len(routes) < 2 || len(routes[0]) != 4 || routes[0][0] == routes[0][3] {
		return fmt.Errorf("expected multiple branches between ingress and database")
	}
	seen := map[string]bool{routes[0][0]: true, routes[0][3]: true}
	for _, r := range routes {
		if len(r) != 4 || r[0] != routes[0][0] || r[3] != routes[0][3] {
			return fmt.Errorf("branch endpoints differ")
		}
		for _, id := range r[1:3] {
			if seen[id] {
				return fmt.Errorf("cannot reduce shared resource %s", id)
			}
			seen[id] = true
		}
	}
	return nil
}

// ServiceBands integrates the survival law on a grid. The conditional first
// moment of Gamma(k,theta) above t is mean*Q(k+1,t/theta)/Q(k,t/theta).
// A completion at that offset can immediately free a slot within the step.
func ServiceBands(law flow.Law, delta int64, capacity int) []flow.Band {
	if capacity < 2 || law.Kind == "constant" {
		return nil
	}
	shape := 1.0
	if law.Kind == "gamma" {
		shape = math.Pow(law.Mean/law.SD, 2)
	}
	scale := law.Mean / shape
	var bands []flow.Band
	survival, moment := 1.0, law.Mean
	width := math.Min(float64(delta), law.Mean)
	for i := 1; ; i++ {
		x := float64(i) * width / scale
		next := mathext.GammaIncRegComp(shape, x)
		nextMoment := law.Mean * mathext.GammaIncRegComp(shape+1, x)
		// Collapse only the last numerical tail into one terminal band.
		if next < 1e-12 {
			next, nextMoment = 0, 0
		}
		mass := survival - next
		if mass > 0 {
			mean := (moment - nextMoment) / mass
			duration := int64(math.Round(mean/float64(law.Resolution))) * law.Resolution
			bands = append(bands, flow.Band{Probability: mass / survival, Duration: max(0, duration)})
		}
		if next == 0 {
			return bands
		}
		survival, moment = next, nextMoment
	}
}

// NewLoadProfile compiles the endpoint routes only for the graph method.
// The direct and DES controls already know the fixed topology.
func NewLoadProfile(c flow.Config, path, endpoint string, connections int, queueWait int64) (flow.LoadProfile, [][]string, error) {
	p := flow.LoadProfile{Connections: connections, QueueWait: queueWait}
	var routes [][]string
	if c.Mode == "sheaft" || c.Mode == "sheaft_des" {
		var err error
		routes, err = LoadRoutes(path, endpoint)
		if err != nil {
			return p, nil, err
		}
		if len(routes) != c.Branches || c.DBSlots < 1 {
			return p, nil, fmt.Errorf("resource configuration disagrees with the Sheaft service graph")
		}
		// Compile resource IDs in the order of the resolved paths. The ingress
		// and Nginx are connection gates. Only PHP and the DB consume service.
		index := make(map[string]int)
		for i, route := range routes {
			index[route[2]] = i
		}
		index[routes[0][3]] = len(routes)
		p.Next = make([]int, len(routes))
		for _, route := range routes {
			p.Next[index[route[2]]] = index[route[3]]
		}
	}
	if c.Mode != "des" && c.Mode != "sheaft_des" {
		p.AppBands = ServiceBands(c.App, c.Delta, c.Slots)
		p.DBBands = ServiceBands(c.DB, c.Delta, c.DBSlots)
	}
	return p, routes, nil
}
