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

Run the example with `/tmp/e2b-devstack-venv/bin/python`. The command writes one JSON line with the local adapter's `api_url` (including `/compat/e2b`), the local router's `router_url`, a public test `api_key` and a `template`. Pass both URLs so the SDK sends lifecycle requests to the adapter and envd requests to the local router. The router accepts HTTP/1.1 and h2c, like `service.ServeRouter`. The line also carries a local TLS front for the router: `router_tls_url` (HTTPS, ALPN `h2` and `http/1.1`, forwarding to the router over h2c), the PEM of its ephemeral test CA in `router_tls_ca`, and `router_tls_access_log`, a JSON-lines file recording the negotiated protocol, client connection, method, path and status of each request. The example disables connection and control-plane retries to make each attempt observable.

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

## Isolated real-envd SDK loop

`tests/real-envd/run.py` builds the development shim and a disposable Docker image with unmodified `e2b==2.62.1`. Dependency preparation uses the build network; execution uses `--network=none`, no mounts, no published ports, `Privileged=false`, and `no-new-privileges`. It needs Docker, Python 3 and Go 1.26.11 on the host. It does not start envd on the host.

Supply the Linux/amd64 envd built from the clean `e2b-dev/runtime` source commit `f32ee8a2a50052f32e3632ceb451111a98dd5104` (release `2026.30`, runtime version `0.8.0`, commit identifier `f32ee8a`). Both launcher and devstack require SHA-256 `2d4afdd91fee4fbb5c2de528e7d3488fd3ad33a89fc85f32feda98a06459c5a5`. This is a source-built development artifact, not the separately published envd 0.8.0 release binary. Build the pinned binary in a fresh checkout outside the OpenSandbox repository. The linker flags record the source commit and reproduce the digest checked by the launcher.

```bash
git clone --depth 1 --branch 2026.30 https://github.com/e2b-dev/runtime.git runtime-2026.30
(
  set -eu
  cd runtime-2026.30/packages/envd
  test "$(git rev-parse HEAD)" = f32ee8a2a50052f32e3632ceb451111a98dd5104
  GOTOOLCHAIN=go1.26.11 GOWORK=off CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
    go build -mod=readonly -trimpath -buildvcs=false \
      -ldflags '-X=main.commitSHA=f32ee8a -s -w -buildid=' -o ../../../envd.f32ee8a2 .
)
```

From the OpenSandbox component directory, pass the path to the resulting binary:

```bash
python3 tests/real-envd/run.py \
  --envd /absolute/path/to/envd.f32ee8a2 \
  --work-dir /absolute/path/to/disposable-build-directory \
  --transport h1
```

The launcher copies inputs into the build directory, records the inspected container identity and isolation settings, and removes the container and temporary image on success, failure or interruption. Build directories retain the fixture inputs. Capture the launcher output to keep the build and test logs. Build, SDK and Docker operations have timeouts. Only synthetic identities and data are used. The fixed SDK sends `api_url` to the adapter and `sandbox_url` to the router with both retry layers disabled. `--transport h1` (default) points `sandbox_url` at the plain router with `http_version="1.1"`. `--transport h2` points it at the TLS front with the SDK's default HTTP version and trusts the test CA through `SSL_CERT_FILE`; the SDK then negotiates HTTP/2 by ALPN for RPCs and uploads, while `files.read` stays on HTTP/1.1 because the SDK pins file downloads to it. `--transport direct` points `sandbox_url` at envd itself with `http_version="1.1"`, bypassing the router, as a baseline for envd's own behavior; it skips the checks that only concern the router (upstream connection release and route denial after kill).

The container runs envd with `-isnotfc -no-cgroups`. Upstream envd requires root to switch command credentials and manage file ownership. The container drops all capabilities, then adds only `SETUID`, `SETGID`, `DAC_OVERRIDE` and `CHOWN`; commands and files use the dedicated `user` account under `/home/user`. No privileged container or Docker socket is needed. The daemon's all-interface listener is checked against a Linux Docker container with only a loopback interface before execution. Do not use `devstack --real-envd` outside the launcher or weaken these isolation settings. Each daemon admits only one native allocation, including after deletion, and has a 180-second lifetime. The default devstack remains a fake backend.

The synthetic exercise checks create, stdout/stderr, zero and nonzero exit codes, the SDK’s command deadline exception, text and binary write/read, overwrite, missing files, the filesystem RPCs (`make_dir`, `list`, `exists`, `get_info`, `rename`, `remove`, including existing, file and missing paths), sync `watch_dir` events and stop, async `watch_dir` delivery of each event while the stream stays open, incremental command output, a disconnected command stream releasing its envd connection without stalling a sibling stream, a 64 MiB upload and download checked by SHA-256, kill, route denial after kill, a second allocation returning HTTP 409 with `lifecycle_conflict`, and, for `h2`, the negotiated protocol of every request with one HTTP/2 connection per SDK client. The SDK builds the async client from the created sandbox's fields because the fixture admits one allocation and the adapter does not support connect. The container lacks `CAP_KILL`, so envd cannot signal `user` processes and the check stops them with a `kill` command instead of `commands.kill`. Local execution passed on a Colima Linux/aarch64 VM, with an arm64 shim and Python image running the Linux/amd64 envd binary. This does not validate native amd64 hardware, KVM, Firecracker, Fast Sandbox, production native lifecycle behavior or the official release binary. After kill, this fixture currently returns router HTTP 503 to file requests; denial is observed, but the error mapping remains a separate production-shim review item. The fake native backend retains the terminated sandbox record. Container teardown terminates envd.

When the one-second command deadline elapsed, the SDK raised `TimeoutException`. In a separate run of this fixture, the five-second sleep process was still present two seconds after the exception. Callers cannot infer process-tree termination from the SDK exception.

### SDK filesystem contract fixtures

`tests/sdk_contract/` pins the wire exchange between the unmodified SDK and real envd for the filesystem methods (`make_dir`, `list`, `exists`, `get_info`, `rename`, `remove`, sync and async `watch_dir`). `filesystem_scenarios.py` defines the SDK calls. Each fixture under `fixtures/filesystem/` holds one scenario's SDK result and its ordered requests and envd responses: JSON bodies, multipart parts, Connect stream frames with the number of completed requests each frame followed, and whether the client cancelled the stream. Access tokens and sandbox IDs are replaced with fixed placeholders; `date` headers are dropped.

`test_filesystem.py` replays each fixture from a local stub, runs the same scenario and asserts that the SDK sends the recorded requests and returns the recorded result. It needs only Python, `pytest` and `e2b==2.62.1`; no envd, Docker or network:

```bash
python -m pytest tests/sdk_contract
```

To re-record the fixtures from real envd, run the launcher in capture mode. In the isolated container, `capture.py` sends the SDK's envd traffic through a recording proxy straight to envd, without the router, and the launcher copies the fixtures out:

```bash
python3 tests/real-envd/run.py \
  --envd /absolute/path/to/envd.f32ee8a2 \
  --work-dir /absolute/path/to/disposable-build-directory \
  --capture-fixtures tests/sdk_contract/fixtures/filesystem
```

The recording proxy drops `Accept-Encoding` toward envd so responses are recorded uncompressed. Re-recorded fixtures differ in file modification times and stream frame positions.

### Manual GitHub Actions run

The `E2B Shim Real envd (Manual)` workflow (`.github/workflows/e2b-shim-real-envd.yml`) runs the same launcher on a GitHub-hosted Ubuntu 24.04 x86-64 runner with Go 1.26.11. It fetches the fixed runtime source commit, builds with the flags above and verifies the fixed SHA-256 before the isolated SDK loop. It needs public dependency downloads and Docker, uses only synthetic data, and requires no deployment credentials or cluster. Dependency preparation has network access; the test container has none.

Once the workflow is registered on the repository's default branch, open **Actions → E2B Shim Real envd (Manual) → Run workflow** and select a branch containing this workflow file, the reviewed shim and the launcher. A feature-branch-only workflow may not appear in the Actions UI until registration; do not add automatic triggers to work around this. There are no inputs, scheduled runs, push triggers or pull-request triggers. Inspect the build and SDK steps and download `e2b-real-envd-evidence` for `build.log` and `sdk-loop.log` (retained for seven days, including available failure logs). A successful run validates this development fixture on Linux/amd64; it does not validate KVM, Firecracker, Fast Sandbox or a real native lifecycle backend.
