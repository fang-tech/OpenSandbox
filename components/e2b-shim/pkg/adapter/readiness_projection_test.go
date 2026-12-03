// Copyright 2026 The OpenSandbox Authors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package adapter_test

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/alibaba/opensandbox/e2b-shim/internal/fakenative"
	"github.com/alibaba/opensandbox/e2b-shim/pkg/adapter"
	"github.com/alibaba/opensandbox/e2b-shim/pkg/native"
	"github.com/alibaba/opensandbox/e2b-shim/pkg/router"
	"github.com/alibaba/opensandbox/e2b-shim/pkg/service"
)

// Native Fast Sandbox POST observes FastPath; GET observes the CR projection.
// Change only the persisted fixture state after capturing the POST response so
// the real native HTTP client sees the two independent observations.
func projectedHarness(t *testing.T, post, get native.State, steps []fakenative.TransitionStep, ho harnessOpts) *harness {
	t.Helper()
	ho.nativeHandler = func(fn *fakenative.Server) http.Handler {
		fn.SetTemplate(fakenative.TemplateSpec{ID: "native-tpl-base", Ready: true, InitialState: post})
		next := fn.Handler()
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodPost || r.URL.Path != "/v1/sandboxes" {
				next.ServeHTTP(w, r)
				return
			}
			recorded := httptest.NewRecorder()
			next.ServeHTTP(recorded, r)
			if recorded.Code != http.StatusAccepted {
				t.Errorf("fixture native create status = %d", recorded.Code)
			}
			if err := fn.SetState("sbx-1", get, "projection", ""); err != nil {
				t.Error(err)
			}
			if err := fn.ScheduleTransitions("sbx-1", steps); err != nil {
				t.Error(err)
			}
			for key, values := range recorded.Header() {
				w.Header()[key] = values
			}
			w.WriteHeader(recorded.Code)
			_, _ = io.Copy(w, recorded.Body)
		})
	}
	return newHarness(t, ho)
}

func TestCreateRequiresRunningReadProjection(t *testing.T) {
	for _, post := range []native.State{native.StateRunning, native.StatePending} {
		for _, converging := range []bool{false, true} {
			name := string(post) + "/immediate"
			get, wantReads := native.StateRunning, 1
			var steps []fakenative.TransitionStep
			// An already Running read must not wait for the poll interval.
			ho := harnessOpts{readinessTimeout: 80 * time.Millisecond, readinessPollInterval: time.Second}
			if converging {
				name = string(post) + "/converging"
				get, wantReads = native.StatePending, 2
				steps = []fakenative.TransitionStep{{State: native.StatePending}, {State: native.StateRunning}}
				ho.readinessPollInterval = 5 * time.Millisecond
			}
			t.Run(name, func(t *testing.T) {
				h := projectedHarness(t, post, get, steps, ho)
				h.init.fn = func(_ context.Context, req adapter.EnvdInitRequest) (*adapter.EnvdInitResult, error) {
					sbx, ok := h.fakeNative.GetSandboxSnapshot(req.SandboxID)
					if !ok || req.SandboxID != "sbx-1" || sbx.Status.State != native.StateRunning || h.fakeNative.Stats().Get != wantReads {
						t.Error("envd initialization started before same-ID GET reported Running")
					}
					return &adapter.EnvdInitResult{EnvdVersion: req.ExpectedEnvdVersion}, nil
				}
				resp, raw := h.do(t, http.MethodPost, "/compat/e2b/v2/sandboxes", testAdapterAPIKey, `{"templateID":"tpl-base"}`)
				if resp.StatusCode != http.StatusCreated {
					t.Fatalf("create status = %d, body=%s", resp.StatusCode, raw)
				}
				st := h.fakeNative.Stats()
				if st.Create != 1 || st.Get != wantReads || st.Endpoint != 1 || st.Delete != 0 || len(h.init.Calls()) != 1 {
					t.Fatalf("unexpected lifecycle calls: %+v, init=%d", st, len(h.init.Calls()))
				}
				if events := strings.Join(h.admission.Events(), ","); events != "open:sbx-1" {
					t.Fatalf("admission events = %q", events)
				}
			})
		}
	}
}

func TestCreateReadProjectionFailureCleansUpWithoutReplay(t *testing.T) {
	for _, tc := range []struct {
		name  string
		state native.State
		fault *fakenative.FaultRule
	}{
		{name: "pending_budget", state: native.StatePending},
		{name: "failed", state: native.StateFailed},
		{name: "terminated", state: native.StateTerminated},
		{name: "stopping", state: native.StateStopping},
		{name: "paused", state: native.StatePaused},
		{name: "pausing", state: native.StatePausing},
		{name: "resuming", state: native.StateResuming},
		{name: "unknown", state: native.State("FutureNativeState")},
		{name: "not_found", state: native.StateRunning, fault: &fakenative.FaultRule{Operation: "get", StatusCode: http.StatusNotFound}},
		{name: "forbidden", state: native.StateRunning, fault: &fakenative.FaultRule{Operation: "get", StatusCode: http.StatusForbidden}},
		{name: "malformed", state: native.StateRunning, fault: &fakenative.FaultRule{Operation: "get", MalformedBody: true}},
		{name: "blocked_read_budget", state: native.StateRunning, fault: &fakenative.FaultRule{Operation: "get", DelayMs: 500}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := projectedHarness(t, native.StateRunning, tc.state, nil, harnessOpts{
				readinessTimeout: 60 * time.Millisecond, readinessPollInterval: 5 * time.Millisecond,
			})
			if tc.fault != nil {
				h.fakeNative.AddFault(*tc.fault)
			}
			started := time.Now()
			resp, raw := h.do(t, http.MethodPost, "/compat/e2b/v2/sandboxes", testAdapterAPIKey, `{"templateID":"tpl-base","timeout":300}`)
			assertAPIError(t, resp, raw, http.StatusServiceUnavailable, "sandbox_readiness_failed", true)
			if elapsed := time.Since(started); elapsed > 400*time.Millisecond {
				t.Fatalf("readiness failed to respect its own budget: %s", elapsed)
			}
			st := h.fakeNative.Stats()
			if st.Create != 1 || st.Delete != 1 || st.ActiveSandboxes != 0 || st.Endpoint != 0 || len(h.init.Calls()) != 0 {
				t.Fatalf("unexpected cleanup or replay: %+v, init=%d", st, len(h.init.Calls()))
			}
			if tc.fault == nil && st.Get == 0 {
				t.Fatal("POST Running bypassed the GET readiness check")
			}
			if events := strings.Join(h.admission.Events(), ","); events != "close:sbx-1" {
				t.Fatalf("admission must stay closed: events=%q", events)
			}
		})
	}
}

func TestCreateReadProjectionCancellationStillCleansUp(t *testing.T) {
	h := projectedHarness(t, native.StateRunning, native.StatePending, nil, harnessOpts{
		readinessTimeout: time.Second, readinessPollInterval: time.Hour,
	})
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Millisecond)
	defer cancel()
	req := httptest.NewRequest(http.MethodPost, "/compat/e2b/v2/sandboxes", strings.NewReader(`{"templateID":"tpl-base"}`)).WithContext(ctx)
	req.Header.Set("X-API-KEY", testAdapterAPIKey)
	w := httptest.NewRecorder()
	started := time.Now()
	service.NewHandlerWithExtra(h.handler.Mount).ServeHTTP(w, req)
	assertAPIError(t, w.Result(), w.Body.Bytes(), http.StatusServiceUnavailable, "sandbox_readiness_failed", true)
	st := h.fakeNative.Stats()
	if time.Since(started) > 400*time.Millisecond || st.Get != 1 || st.Create != 1 || st.Delete != 1 || st.ActiveSandboxes != 0 || len(h.init.Calls()) != 0 {
		t.Fatalf("canceled request must stop waiting and clean up independently: %+v", st)
	}
	if events := strings.Join(h.admission.Events(), ","); events != "close:sbx-1" {
		t.Fatalf("canceled create admission events = %q", events)
	}
}

func TestCreateReadProjectionThenRouterAdmission(t *testing.T) {
	h := projectedHarness(t, native.StateRunning, native.StatePending,
		[]fakenative.TransitionStep{{State: native.StatePending}, {State: native.StateRunning}}, harnessOpts{})
	data := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))
	t.Cleanup(data.Close)
	h.fakeNative.SetEndpoint("*", adapter.EnvdPort, native.Endpoint{URL: data.URL})
	resp, raw := h.do(t, http.MethodPost, "/compat/e2b/v2/sandboxes", testAdapterAPIKey, `{"templateID":"tpl-base"}`)
	if resp.StatusCode != http.StatusCreated {
		t.Fatalf("create status = %d, body=%s", resp.StatusCode, raw)
	}
	var created struct{ SandboxID, EnvdAccessToken string }
	if err := json.Unmarshal(raw, &created); err != nil {
		t.Fatal(err)
	}
	nc, err := native.NewClient(native.ClientConfig{BaseURL: h.cfg.NativeAPIURL, APIKey: h.cfg.NativeAPIKey, ReadMaxAttempts: 1})
	if err != nil {
		t.Fatal(err)
	}
	routes, err := router.New(router.Options{Config: h.cfg, Native: nc})
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodGet, "/files", nil)
	req.Header.Set("E2b-Sandbox-Id", created.SandboxID)
	req.Header.Set("E2b-Sandbox-Port", "49983")
	req.Header.Set("X-Access-Token", created.EnvdAccessToken)
	w := httptest.NewRecorder()
	routes.ServeHTTP(w, req)
	if w.Code != http.StatusNoContent || h.fakeNative.Stats().Get != 3 {
		t.Fatalf("first router request must admit the converged same-ID projection: status=%d, stats=%+v", w.Code, h.fakeNative.Stats())
	}
}
