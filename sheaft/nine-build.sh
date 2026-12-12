#!/usr/bin/env bash
set -euo pipefail
bash sheaft/build.sh
mkdir upstream/cmd/sheaft-nine
cp sheaft/nine/main.go upstream/cmd/sheaft-nine/
cd upstream
go build -trimpath -o ../build/sheaft ./cmd/sheaft
go build -trimpath -tags sheaft -o ../build/sheaft-nine ./cmd/sheaft-nine
go version -m ../build/sheaft-nine > ../build/nine-build.txt
sha256sum ../build/sheaft ../build/sheaft-nine cmd/sheaft-nine/main.go >> ../build/SHA256SUMS
git diff --exit-code HEAD -- internal cmd
