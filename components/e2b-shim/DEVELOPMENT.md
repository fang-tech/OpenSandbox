# Development Guide (Quick)

## Prerequisites

- Go 1.26+

## Build & Run

```bash
make build          # binary at bin/e2b-shim with ldflags version info
./bin/e2b-shim --help
./bin/e2b-shim adapter --config ./e2b-shim.json
./build.sh          # same local build without make
```

## Tests & Lint

```bash
make test           # go vet && go test ./...
make race           # go test -race ./...
go vet ./...
make golint         # golangci-lint (install-golint target included)
```

## Dependencies

The component currently uses only the standard library. The router uses `httputil.ReverseProxy` and Go `http.Protocols` for HTTP/1.1 and h2c. For future work, prefer maintained community packages over hand-rolled equivalents, and justify each new dependency in its PR:

- Routing: `net/http.ServeMux` while it is enough; otherwise a maintained router such as `chi`, or `gin`, which `execd` already uses.
- Request validation for the pinned SDK models: `go-playground/validator` or an equivalent, not hand-written field checks.
- envd passthrough in `router`: `httputil.ReverseProxy`, as in `ingress`, so streaming responses and WebSocket upgrades keep working.
- Error envelopes and middleware: existing packages where they fit, with tests against the error shapes of the pinned SDK.

## Local SDK lifecycle devstack

The devstack starts the adapter, router and fake native backend on loopback ports. Each sandbox gets its own fakeenvd authentication state. The fixture supports local SDK create and delete calls. It reads its configuration from in-memory test data and discards the data on exit. Command execution and file operations require real envd.

From this component directory, build a separate development binary and create an isolated Python environment:

```bash
GOTOOLCHAIN=go1.26.11 go build -o /tmp/e2b-devstack ./cmd/devstack
uv venv /tmp/e2b-devstack-venv
uv pip install --python /tmp/e2b-devstack-venv/bin/python 'e2b==2.62.1'
```

Run the example with `/tmp/e2b-devstack-venv/bin/python`. The command writes one JSON line with the local adapter's `api_url` (including `/compat/e2b`), the local router's `router_url`, a public test `api_key` and a `template`. Pass both URLs so the SDK sends lifecycle requests to the adapter and envd requests to the local router. The example disables connection and control-plane retries to make each attempt observable.

```python
import json
import os
import signal
import subprocess

os.environ["E2B_CONNECTION_RETRIES"] = "0"
from e2b import Sandbox

process = subprocess.Popen(["/tmp/e2b-devstack"], stdout=subprocess.PIPE, text=True)
try:
    fixture = json.loads(process.stdout.readline())
    sandbox = Sandbox.create(
        template=fixture["template"],
        api_url=fixture["api_url"],
        sandbox_url=fixture["router_url"],
        api_key=fixture["api_key"],
        retries=0,
        timeout=60,
    )
    print("Created", sandbox.sandbox_id)
    print("Deleted", sandbox.kill())
finally:
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=15)
```

Any process on the same machine can reach these test listeners. Use only synthetic credentials and data. SIGINT or SIGTERM stops the stack.
