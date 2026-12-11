// kernel-audit times the original flow.Run call after decoding each input.
// A stream of inputs uses one Go process with fresh model state on each call.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"time"

	"github.com/a-a-k/sheaft-performance/internal/flow"
)

func run() error {
	input := json.NewDecoder(os.Stdin)
	input.DisallowUnknownFields()
	output := json.NewEncoder(os.Stdout)
	for {
		var config flow.Config
		if err := input.Decode(&config); err != nil {
			if err == io.EOF {
				return nil
			}
			return err
		}
		start := time.Now()
		result, err := flow.Run(config)
		elapsed := time.Since(start)
		if err != nil {
			return err
		}
		if err := output.Encode(struct {
			Result   flow.Result `json:"result"`
			KernelNS int64       `json:"kernel_ns"`
		}{result, elapsed.Nanoseconds()}); err != nil {
			return err
		}
	}
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
