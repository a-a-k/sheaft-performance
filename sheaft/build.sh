#!/usr/bin/env bash
set -euo pipefail
test "$(git -C upstream rev-parse HEAD)" = "$SHEAFT_REVISION"
mkdir -p build upstream/cmd/sheaft-load
mkdir upstream/internal/flow
cp internal/flow/*.go upstream/internal/flow/
cp sheaft/performance*.go upstream/internal/simulation/
cp sheaft/cmd/main.go upstream/cmd/sheaft-load/
export SHEAFT_LOAD_MODEL="$PWD/stand/sheaft/model.json"
cd upstream
go mod edit -require=gonum.org/v1/gonum@v0.16.0
go mod download gonum.org/v1/gonum
cp LICENSE ../build/LICENSE-Sheaft
for module in gonum.org/v1/gonum gopkg.in/yaml.v3; do
  directory=$(go mod download -json "$module" | jq -er '.Dir')
  cp "$directory/LICENSE" "../build/LICENSE-${module##*/}"
done
go test -tags sheaft -count=1 -v ./internal/flow | tee ../build/queues.txt
go test -tags sheaft -count=1 -v -run '^TestPerformance' ./internal/simulation | tee ../build/graph.txt
go build -tags sheaft -trimpath -o ../build/sheaft-load ./cmd/sheaft-load
git diff --exit-code HEAD -- internal cmd
git rev-parse HEAD > ../build/upstream-commit.txt
go version -m ../build/sheaft-load > ../build/build.txt
sha256sum ../build/sheaft-load internal/flow/*.go internal/simulation/performance*.go cmd/sheaft-load/main.go > ../build/SHA256SUMS
