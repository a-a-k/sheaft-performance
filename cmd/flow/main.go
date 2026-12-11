package main

import (
	"encoding/json"
	"fmt"
	"github.com/a-a-k/sheaft-performance/internal/flow"
	"os"
)

func run() error {
	var c flow.Config
	d := json.NewDecoder(os.Stdin)
	d.DisallowUnknownFields()
	if err := d.Decode(&c); err != nil {
		return err
	}
	r, err := flow.Run(c)
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(r)
}
func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
