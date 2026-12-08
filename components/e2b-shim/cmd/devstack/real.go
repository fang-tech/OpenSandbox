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
	"context"
	"crypto/sha256"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"runtime"
	"syscall"
	"time"
)

// realIsolation fails closed before executing the daemon, which binds all interfaces.
func realIsolation() error {
	if runtime.GOOS != "linux" {
		return fmt.Errorf("real envd requires isolated Linux container")
	}
	if _, err := os.Stat("/.dockerenv"); err != nil {
		return fmt.Errorf("Docker container marker required")
	}
	interfaces, err := net.Interfaces()
	if err != nil {
		return err
	}
	for _, i := range interfaces {
		if i.Flags&net.FlagLoopback == 0 {
			return fmt.Errorf("only loopback network interface permitted")
		}
	}
	return nil
}

func runReal() error {
	if err := realIsolation(); err != nil {
		return err
	}
	data, err := os.ReadFile("/fixture/envd")
	if err != nil {
		return err
	}
	if fmt.Sprintf("%x", sha256.Sum256(data)) != "2d4afdd91fee4fbb5c2de528e7d3488fd3ad33a89fc85f32feda98a06459c5a5" {
		return fmt.Errorf("unexpected envd artifact digest")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	ctx, cancel := context.WithTimeout(ctx, 180*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "/fixture/envd", "-isnotfc", "-no-cgroups")
	cmd.Stderr = os.Stderr
	cmd.Stdout = os.Stderr
	if err := cmd.Start(); err != nil {
		return err
	}
	done := make(chan struct{})
	var processErr error
	go func() { processErr = cmd.Wait(); close(done) }()
	defer func() {
		cancel()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			_ = cmd.Process.Kill()
		}
	}()
	client := &http.Client{Timeout: time.Second}
	ready := false
	for deadline := time.Now().Add(15 * time.Second); time.Now().Before(deadline); {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-done:
			return fmt.Errorf("envd exited before readiness: %v", processErr)
		default:
		}
		resp, err := client.Get("http://127.0.0.1:49983/health")
		if err == nil {
			resp.Body.Close()
			ready = true
			break
		}
		time.Sleep(100 * time.Millisecond)
	}
	if !ready {
		return fmt.Errorf("envd readiness timeout")
	}
	closeStack, err := startWithEndpoint(os.Stdout, "http://127.0.0.1:49983")
	if err != nil {
		return err
	}
	defer closeStack()
	select {
	case <-ctx.Done():
		return nil
	case <-done:
		return fmt.Errorf("envd exited: %v", processErr)
	}
}
