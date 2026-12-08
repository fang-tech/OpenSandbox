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

// Command devstack starts a local lifecycle fixture for the pinned E2B SDK.
package main

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"os/signal"
	"sync"
	"syscall"

	"github.com/alibaba/opensandbox/e2b-shim/internal/fakeenvd"
	"github.com/alibaba/opensandbox/e2b-shim/internal/fakenative"
	"github.com/alibaba/opensandbox/e2b-shim/pkg/adapter"
	"github.com/alibaba/opensandbox/e2b-shim/pkg/config"
	"github.com/alibaba/opensandbox/e2b-shim/pkg/envdinit"
	"github.com/alibaba/opensandbox/e2b-shim/pkg/native"
	"github.com/alibaba/opensandbox/e2b-shim/pkg/router"
	"github.com/alibaba/opensandbox/e2b-shim/pkg/service"
)

// start uses only exclusive loopback listeners; no control API is mounted.
func start(out io.Writer) (func(), error) { return startWithEndpoint(out, "") }

func startWithEndpoint(out io.Writer, endpoint string) (closeStack func(), err error) {
	var servers []*httptest.Server
	var accessFile *os.File
	closeStack = func() {
		for i := len(servers) - 1; i >= 0; i-- {
			servers[i].CloseClientConnections()
			servers[i].Close()
		}
		if accessFile != nil {
			accessFile.Close()
			os.Remove(accessFile.Name())
		}
	}
	defer func() {
		if err != nil {
			closeStack()
		}
	}()
	serve := func(h http.Handler) *httptest.Server {
		s := httptest.NewServer(h)
		servers = append(servers, s)
		return s
	}
	var mu sync.Mutex
	envds := map[string]*fakeenvd.Server{}
	upstream := serve(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		id := r.Header.Get("OpenSandbox-Ingress-To")
		if id == "" {
			http.Error(w, "missing fixture identity", 403)
			return
		}
		mu.Lock()
		e := envds[id]
		if e == nil {
			e = fakeenvd.New(fakeenvd.Config{})
			envds[id] = e
		}
		mu.Unlock()
		e.ServeHTTP(w, r)
	}))
	fn := fakenative.New(fakenative.Config{APIKey: "devstack-native-test-only", DefaultEndpointBase: upstream.URL, DefaultTemplates: []fakenative.TemplateSpec{{ID: "native-base", Ready: true, InitialState: native.StateRunning}}})
	backendHandler := fn.Handler()
	if endpoint != "" {
		fn = fakenative.New(fakenative.Config{APIKey: "devstack-native-test-only", DefaultEndpointBase: endpoint, DefaultTemplates: []fakenative.TemplateSpec{{ID: "native-base", Ready: true, InitialState: native.StateRunning}}})
		var allocated bool
		backendHandler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodPost && r.URL.Path == "/v1/sandboxes" {
				mu.Lock()
				used := allocated
				allocated = true
				mu.Unlock()
				if used {
					http.Error(w, "single allocation fixture exhausted", http.StatusConflict)
					return
				}
			}
			fn.Handler().ServeHTTP(w, r)
		})
	}
	backend := serve(backendHandler)
	env := map[string]string{
		"E2B_SHIM_NATIVE_API_URL": backend.URL + "/v1", "E2B_SHIM_ADAPTER_ID": "devstack", "E2B_SHIM_HMAC_KEY_VERSION": "v1",
		"E2B_SHIM_TIMEOUT_MAX_SECONDS": "3600", "E2B_SHIM_ADAPTER_API_KEY": "devstack-public-test-key", "E2B_SHIM_NATIVE_API_KEY": "devstack-native-test-only", "E2B_SHIM_HMAC_KEY": "devstack-hmac-test-only",
		"E2B_SHIM_TEMPLATES": `[{"template_id":"base","native_template_id":"native-base","revision":"base.rev-1","default_user":"user","expected_envd_version":"0.8.0"}]`,
	}
	cfg, err := config.Load(config.Source{LookupEnv: func(k string) (string, bool) { v, ok := env[k]; return v, ok }})
	if err != nil {
		return
	}
	nc, err := native.NewClient(native.ClientConfig{BaseURL: cfg.NativeAPIURL, APIKey: cfg.NativeAPIKey})
	if err != nil {
		return
	}
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	rh, err := router.New(router.Options{Config: cfg, Native: nc, Logger: logger})
	if err != nil {
		return
	}
	rs := httptest.NewUnstartedServer(rh)
	rs.Config.Protocols = new(http.Protocols)
	rs.Config.Protocols.SetHTTP1(true)
	rs.Config.Protocols.SetUnencryptedHTTP2(true)
	rs.Start()
	servers = append(servers, rs)
	accessFile, err = os.CreateTemp("", "e2b-devstack-tls-access-*.jsonl")
	if err != nil {
		return
	}
	front, caPEM, err := newTLSFront(rs.URL, accessFile)
	if err != nil {
		return
	}
	servers = append(servers, front)
	ah, err := adapter.New(adapter.Options{Config: cfg, Native: nc, Initializer: envdinit.New(nil), Admission: rh, Logger: logger})
	if err != nil {
		return
	}
	as := serve(service.NewHandlerWithExtra(ah.Mount))
	err = json.NewEncoder(out).Encode(map[string]string{"api_url": as.URL + cfg.CompatPrefix, "router_url": rs.URL, "router_tls_url": front.URL, "router_tls_ca": string(caPEM), "router_tls_access_log": accessFile.Name(), "api_key": "devstack-public-test-key", "template": "base"})
	return
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--real-envd" {
		if err := runReal(); err != nil {
			os.Stderr.WriteString(err.Error() + "\n")
			os.Exit(1)
		}
		return
	}
	if len(os.Args) != 1 {
		os.Stderr.WriteString("usage: devstack (local fixtures only)\n")
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	closeStack, err := start(os.Stdout)
	if err != nil {
		os.Stderr.WriteString("devstack startup failed\n")
		os.Exit(1)
	}
	defer closeStack()
	<-ctx.Done()
}
