//go:build sheaft

// Command sheaft-load is the research extension, built alongside cmd/sheaft.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"time"

	"github.com/MB3R-Lab/Sheaft/internal/flow"
	"github.com/MB3R-Lab/Sheaft/internal/simulation"
)

type request struct {
	flow.Config
	Model       string `json:"model"`
	Endpoint    string `json:"endpoint"`
	Connections int    `json:"connections_per_branch"`
	QueueWait   int64  `json:"queue_wait_us"`
	Compact     bool   `json:"compact_routes,omitempty"`
	Reduction   string `json:"reduction,omitempty"`
}

func run() error {
	var input request
	d := json.NewDecoder(os.Stdin)
	d.DisallowUnknownFields()
	if err := d.Decode(&input); err != nil {
		return err
	}
	c := input.Config
	if err := c.Validate(); err != nil {
		return err
	}
	start := time.Now()
	profile, routes, err := simulation.NewLoadProfile(c, input.Model, input.Endpoint, input.Connections, input.QueueWait)
	if err != nil {
		return err
	}
	var plan *flow.Reduction
	if input.Reduction != "" {
		if c.Mode == "sheaft_des" {
			if err := simulation.CheckRepeatedRoutes(routes); err != nil {
				return err
			}
		}
		plan, err = flow.PrepareReduction(c, profile, input.Reduction)
		if err != nil {
			return err
		}
	}
	prepared := time.Now()
	var result flow.Result
	if plan == nil {
		result, err = flow.RunLoad(c, profile)
	} else {
		result, err = plan.Run()
	}
	if err != nil {
		return err
	}
	kernel := time.Since(prepared).Seconds()
	// Keep benchmark output bounded regardless of the number of paths.
	count := 0
	if input.Compact {
		count = len(routes)
		routes = nil
	}
	return json.NewEncoder(os.Stdout).Encode(struct {
		flow.Result
		Mode     string          `json:"method"`
		Paths    [][]string      `json:"sheaft_paths,omitempty"`
		Resolved int             `json:"routes_resolved,omitempty"`
		Prepare  float64         `json:"prepare_seconds"`
		Kernel   float64         `json:"kernel_seconds"`
		Plan     *flow.Reduction `json:"reduction,omitempty"`
	}{result, c.Mode, routes, count, prepared.Sub(start).Seconds(), kernel, plan})
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
