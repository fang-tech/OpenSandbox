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

package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"sync"
	"testing"
)

func TestLifecycle(t *testing.T) {
	var out bytes.Buffer
	closeStack, err := start(&out)
	if err != nil {
		t.Fatal(err)
	}
	stop := sync.OnceFunc(closeStack)
	t.Cleanup(stop)
	var c map[string]string
	if err := json.Unmarshal(out.Bytes(), &c); err != nil {
		t.Fatal(err)
	}
	if len(c) != 4 || c["api_url"] == "" || c["router_url"] == "" || c["api_key"] == "" || c["template"] == "" {
		t.Fatal("expected exactly the four public fixture fields")
	}
	url := c["api_url"] + "/v2/sandboxes"
	var previousID, previousToken string
	for range 2 {
		req, err := http.NewRequest(http.MethodPost, url, bytes.NewBufferString(`{"templateID":"base","timeout":60}`))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("X-API-KEY", c["api_key"])
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		var sandbox struct {
			ID    string `json:"sandboxID"`
			Token string `json:"envdAccessToken"`
		}
		err = json.NewDecoder(resp.Body).Decode(&sandbox)
		resp.Body.Close()
		if resp.StatusCode != http.StatusCreated {
			t.Fatalf("create = %d", resp.StatusCode)
		}
		if err != nil {
			t.Fatal(err)
		}
		if sandbox.ID == "" || sandbox.ID == previousID || sandbox.Token == "" || sandbox.Token == previousToken {
			t.Fatal("expected a distinct ID and token for each sandbox")
		}
		previousID, previousToken = sandbox.ID, sandbox.Token
	}
	stop()
	if resp, err := http.Get(url); err == nil {
		resp.Body.Close()
		t.Fatal("listener still open")
	}
}

func TestOutputFailure(t *testing.T) {
	if _, err := start(failingWriter{}); err == nil {
		t.Fatal("startup must fail if configuration cannot be delivered")
	}
}

type failingWriter struct{}

func (failingWriter) Write([]byte) (int, error) { return 0, io.ErrClosedPipe }
