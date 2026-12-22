package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func gateEmpty(t *testing.T, g *Gate) {
	t.Helper()
	waitStatus(t, g, func(s status) bool { return s.Active == 0 && s.Queued == 0 && s.StoredBytes == 0 })
}

func controlFails(t *testing.T, g *Gate, action string, c command) {
	t.Helper()
	if _, code, _ := g.control(context.Background(), action, c); code == http.StatusOK {
		t.Fatalf("%s %+v was accepted", action, c)
	}
}

func healthServer(t *testing.T, generation string, handler http.HandlerFunc) *httptest.Server {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == healthPath {
			workerHealth(w, generation)
			return
		}
		handler(w, r)
	}))
	t.Cleanup(server.Close)
	return server
}

func TestDispatchedClientDisconnectCancelsWorker(t *testing.T) {
	for _, queued := range []bool{false, true} {
		t.Run(fmt.Sprintf("queued=%t", queued), func(t *testing.T) {
			cancelled := make(chan struct{})
			finish, release := unblock()
			defer release()
			g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if _, err := io.Copy(io.Discard, r.Body); err != nil {
					return
				}
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprint(w, "data: start\n\n")
				w.(http.Flusher).Flush()
				select {
				case <-r.Context().Done():
					close(cancelled)
				case <-finish:
				}
			}), nil)
			if queued {
				change(t, g, "hold", command{Owner: "cancel-test"})
			}
			type reply struct {
				response *http.Response
				err      error
			}
			ready := make(chan reply, 1)
			go func() {
				r, err := front.Client().Post(front.URL+"/v1/messages", "application/json", strings.NewReader("synthetic"))
				ready <- reply{r, err}
			}()
			if queued {
				waitStatus(t, g, func(s status) bool { return s.QueuedBytes > 0 })
				change(t, g, "cancel", command{Owner: "cancel-test"})
			}
			got := receive(t, ready)
			if got.err != nil {
				t.Fatal(got.err)
			}
			line, err := bufio.NewReader(got.response.Body).ReadString('\n')
			if err != nil || line != "data: start\n" {
				t.Fatal("initial SSE event missing")
			}
			got.response.Body.Close()
			receive(t, cancelled)
			gateEmpty(t, g)
		})
	}
}

func TestRequestTimeoutDoesNotCancelUpdate(t *testing.T) {
	var calls atomic.Int32
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls.Add(1) }),
		func(c *config) { c.queueTimeout = 100 * time.Millisecond })
	change(t, g, "hold", command{Owner: "update-timeout"})
	expect(t, receive(t, send(t, front, http.MethodPost, "/v1/messages", strings.NewReader("prompt"), context.Background())),
		http.StatusGatewayTimeout, "update_queue_wait_expired")
	if calls.Load() != 0 {
		t.Fatal("expired prompt reached upstream")
	}
	if s := g.snapshot(); s.State != holding || s.Owner != "update-timeout" {
		t.Fatalf("request expiry cancelled the update: %+v", s)
	}
	gateEmpty(t, g)
	if files, _ := os.ReadDir(g.spoolDir); len(files) != 0 {
		t.Fatal("expired spool file retained")
	}
}

func TestCancelledQueueNeverExecutesAfterResume(t *testing.T) {
	var calls atomic.Int32
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		fmt.Fprint(w, "ok")
	}), nil)
	change(t, g, "hold", command{Owner: "update-cancel-request"})
	ctx, cancel := context.WithCancel(context.Background())
	pending := send(t, front, http.MethodPost, "/v1/messages", strings.NewReader("cancel-me"), ctx)
	waitStatus(t, g, func(s status) bool { return s.QueuedBytes > 0 })
	cancel()
	receive(t, pending)
	waitStatus(t, g, func(s status) bool { return s.Queued == 0 && s.StoredBytes == 0 })
	if g.snapshot().State != holding {
		t.Fatal("client cancellation changed the update")
	}
	change(t, g, "cancel", command{Owner: "update-cancel-request"})
	expect(t, receive(t, send(t, front, http.MethodPost, "/v1/messages", strings.NewReader("fresh"), context.Background())), 200, "ok")
	if calls.Load() != 1 {
		t.Fatal("cancelled prompt executed after resume")
	}
}

func TestOwnerGenerationAndCancelStageChecks(t *testing.T) {
	next := healthServer(t, "worker-new", func(w http.ResponseWriter, r *http.Request) {})
	g, _ := fixture(t, http.NotFoundHandler(), nil)
	change(t, g, "hold", command{Owner: "one", WorkerBoot: "worker-1"})
	change(t, g, "hold", command{Owner: "one", WorkerBoot: "worker-1"})
	controlFails(t, g, "hold", command{Owner: "second"})
	if g.snapshot().Owner != "one" {
		t.Fatal("a second updater stole the hold")
	}
	for _, c := range []command{{Owner: "two"}, {Owner: "one", Instance: "stale-front"}, {Owner: "one", WorkerBoot: "stale-worker"}} {
		controlFails(t, g, "cancel", c)
	}
	change(t, g, "switching", command{Owner: "one"})
	controlFails(t, g, "cancel", command{Owner: "one"})
	controlFails(t, g, "activate", command{Owner: "one", WorkerBoot: "worker-new", Target: "http://user:pass@127.0.0.1:1"})
	change(t, g, "activate", activation("one", "worker-new", next.URL))
	controlFails(t, g, "cancel", command{Owner: "one"})
	if s := g.snapshot(); s.State != serving || s.WorkerBoot != "worker-new" || s.Owner != "" {
		t.Fatalf("activation did not bind the new worker: %+v", s)
	}
}

func TestBootstrapWithoutGenerationStartsHolding(t *testing.T) {
	var calls atomic.Int32
	up := healthServer(t, "worker-new", func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		fmt.Fprint(w, r.Header.Get(expectedHeader))
	})
	g, front := fixture(t, up.Config.Handler, func(c *config) { c.generation = "" })
	if s := g.snapshot(); s.State != holding || s.WorkerBoot != "" {
		t.Fatalf("started without a verified worker: %+v", s)
	}
	pending := send(t, front, http.MethodPost, "/v1/messages", strings.NewReader("boot"), context.Background())
	waitStatus(t, g, func(s status) bool { return s.QueuedBytes > 0 })
	controlFails(t, g, "cancel", command{Owner: "boot"})
	change(t, g, "hold", command{Owner: "boot"})
	change(t, g, "switching", command{Owner: "boot"})
	change(t, g, "activate", activation("boot", "worker-new", up.URL))
	expect(t, receive(t, pending), 200, "worker-new")
	if calls.Load() != 1 {
		t.Fatal("bootstrap queue replayed or lost the request")
	}
}

func TestStreamWithoutHoldOutlivesQueueWait(t *testing.T) {
	finish, release := unblock()
	defer release()
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, err := io.Copy(io.Discard, r.Body); err != nil {
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "data: start\n\n")
		w.(http.Flusher).Flush()
		select {
		case <-finish:
		case <-r.Context().Done():
		}
	}), func(c *config) { c.queueTimeout = 40 * time.Millisecond })
	resp, err := front.Client().Post(front.URL+"/v1/messages", "application/json", strings.NewReader("old"))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if _, err := bufio.NewReader(resp.Body).ReadString('\n'); err != nil {
		t.Fatal(err)
	}
	time.Sleep(120 * time.Millisecond)
	if g.snapshot().Active != 1 {
		t.Fatalf("queue wait expiry cancelled an admitted stream: %+v", g.snapshot())
	}
}

func TestNoGenerationTimeoutByDefault(t *testing.T) {
	c, err := loadConfig(nil, func(string) string { return "" })
	if err != nil || c.ResponseHeaderTimeout != 0 {
		t.Fatalf("default worker header wait must be unbounded: %v %v", c.ResponseHeaderTimeout, err)
	}
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, err := io.Copy(io.Discard, r.Body); err != nil {
			return
		}
		time.Sleep(900 * time.Millisecond) // Longer than every other configured limit.
		fmt.Fprint(w, "generated")
	}), func(c *config) {
		c.ResponseHeaderTimeout = 0
		c.uploadTimeout, c.WriteChunkTimeout, c.queueTimeout = 300*time.Millisecond, 300*time.Millisecond, 300*time.Millisecond
	})
	expect(t, receive(t, send(t, front, http.MethodPost, "/v1/messages", strings.NewReader("{}"), context.Background())), 200, "generated")
	gateEmpty(t, g)
}

func TestAdminAndModelPathsReachWorker(t *testing.T) {
	type observation struct{ method, uri, generation string }
	seen := make(chan observation, 16)
	_, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen <- observation{r.Method, r.URL.RequestURI(), r.Header.Get(expectedHeader)}
		fmt.Fprint(w, `{"ok":true}`)
	}), nil)
	for _, tc := range []struct{ method, path string }{
		{http.MethodGet, "/__routes"}, {http.MethodPost, "/__routes/clear"}, {http.MethodGet, "/__catalog"},
		{http.MethodGet, "/__cpa/cooldowns"}, {http.MethodGet, "/__perf?window=1h&kind=request&kind=stream"},
		{http.MethodGet, "/v1/models"}, {http.MethodPost, "/v1/messages/count_tokens"}, {http.MethodGet, "/health"},
	} {
		expect(t, receive(t, send(t, front, tc.method, tc.path, nil, context.Background())), 200, `"ok":true`)
		got := receive(t, seen)
		gotPath, gotRawQuery, gotHasQuery := strings.Cut(got.uri, "?")
		wantPath, wantRawQuery, wantHasQuery := strings.Cut(tc.path, "?")
		gotQuery, gotErr := url.ParseQuery(gotRawQuery)
		wantQuery, wantErr := url.ParseQuery(wantRawQuery)
		// ReverseProxy can reorder keys; each key's values, including repeats, must survive.
		if got.method != tc.method || gotPath != wantPath || got.generation != "worker-1" ||
			gotHasQuery != wantHasQuery || gotErr != nil || wantErr != nil || gotQuery.Encode() != wantQuery.Encode() {
			t.Fatalf("worker observed %+v for %s %s (query parse errors: %v, %v)", got, tc.method, tc.path, gotErr, wantErr)
		}
	}
}

func TestUploadDeadlineReleasesAdmissionAndHold(t *testing.T) {
	for _, mode := range []string{"immediate", "queued-upload", "queued-budget"} {
		for _, framing := range []string{"known", "chunked"} {
			t.Run(mode+"/"+framing, func(t *testing.T) {
				var calls, executions atomic.Int32
				g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					body, err := io.ReadAll(r.Body)
					if err != nil || !json.Valid(body) {
						w.WriteHeader(http.StatusBadRequest)
						return
					}
					executions.Add(1)
				}), func(c *config) {
					c.maxBodyBytes, c.maxQueuedBytes = 1<<20, 1<<20
					c.uploadTimeout, c.queueTimeout = 150*time.Millisecond, 900*time.Millisecond
					if mode == "queued-budget" {
						c.uploadTimeout, c.queueTimeout = c.queueTimeout, c.uploadTimeout
					}
				})
				wantStatus, wantMessage := http.StatusRequestTimeout, "request_upload_expired"
				if mode == "queued-budget" {
					wantStatus, wantMessage = http.StatusGatewayTimeout, "update_queue_wait_expired"
				}
				if mode != "immediate" {
					change(t, g, "hold", command{Owner: "partial-upload"})
				}
				conn := rawPublicConn(t, front)
				if framing == "known" {
					fmt.Fprint(conn, "POST /v1/messages HTTP/1.1\r\nHost: fixture\r\nContent-Length: 100\r\n\r\n{\"prompt\":\"")
				} else {
					fmt.Fprint(conn, "POST /v1/messages HTTP/1.1\r\nHost: fixture\r\nTransfer-Encoding: chunked\r\n\r\n64\r\n{\"prompt\":\"")
				}
				if mode == "immediate" {
					waitStatus(t, g, func(s status) bool { return s.Active == 1 })
					change(t, g, "hold", command{Owner: "partial-upload"})
				} else {
					waitStatus(t, g, func(s status) bool { return s.Queued == 1 })
				}
				response, err := http.ReadResponse(bufio.NewReader(conn), nil)
				if err != nil {
					t.Fatal(err)
				}
				body, err := io.ReadAll(response.Body)
				expect(t, clientResult{code: response.StatusCode, body: string(body), err: err}, wantStatus, wantMessage)
				gateEmpty(t, g)
				if executions.Load() != 0 {
					t.Fatal("incomplete JSON triggered generation")
				}
				if mode != "immediate" && calls.Load() != 0 {
					t.Fatal("unfinished queued request reached the worker")
				}
				if s := g.snapshot(); s.State != holding || s.Owner != "partial-upload" {
					t.Fatalf("upload timeout changed update ownership: %+v", s)
				}
				change(t, g, "switching", command{Owner: "partial-upload"})
			})
		}
	}
}

func TestCompletedUploadOutlivesBudgetsAndReusesClientConnection(t *testing.T) {
	for _, queued := range []bool{false, true} {
		for _, framing := range []string{"known", "chunked", "empty"} {
			t.Run(fmt.Sprintf("queued=%t/%s", queued, framing), func(t *testing.T) {
				finish, release := unblock()
				defer release()
				var calls atomic.Int32
				g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					body, err := io.ReadAll(r.Body)
					if err != nil {
						t.Errorf("legal upload failed: %v", err)
						return
					}
					if calls.Add(1) != 1 {
						fmt.Fprint(w, "second")
						return
					}
					if want := map[bool]string{true: "", false: `{"prompt":"x"}`}[framing == "empty"]; string(body) != want {
						t.Errorf("upload altered: %q", body)
					}
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, "data: start\n\n")
					w.(http.Flusher).Flush()
					select {
					case <-finish:
					case <-r.Context().Done():
						return
					}
					fmt.Fprint(w, "data: end\n\n")
				}), func(c *config) { c.queueTimeout, c.uploadTimeout = 150*time.Millisecond, 200*time.Millisecond })
				if !g.transport.DisableKeepAlives {
					t.Fatal("worker connection reuse re-enabled")
				}
				if queued {
					change(t, g, "hold", command{Owner: "long-stream"})
				}
				conn := rawPublicConn(t, front)
				if err := conn.SetDeadline(time.Now().Add(3 * testTimeout)); err != nil {
					t.Fatal(err)
				}
				payload := `{"prompt":"x"}`
				switch framing {
				case "known":
					fmt.Fprintf(conn, "POST /v1/messages HTTP/1.1\r\nHost: fixture\r\nContent-Length: %d\r\n\r\n%s", len(payload), payload)
				case "chunked":
					fmt.Fprintf(conn, "POST /v1/messages HTTP/1.1\r\nHost: fixture\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n0\r\n\r\n", len(payload), payload)
				case "empty":
					fmt.Fprint(conn, "POST /v1/messages HTTP/1.1\r\nHost: fixture\r\nContent-Length: 0\r\n\r\n")
				}
				if queued {
					waitStatus(t, g, func(s status) bool {
						g.mu.Lock()
						defer g.mu.Unlock()
						front := g.queue.Front()
						return front != nil && front.Value.(*reservation).ready
					})
					change(t, g, "cancel", command{Owner: "long-stream"})
				}
				reader := bufio.NewReader(conn)
				response, err := http.ReadResponse(reader, nil)
				if err != nil {
					t.Fatal(err)
				}
				stream := bufio.NewReader(response.Body)
				line, err := stream.ReadString('\n')
				if err != nil || line != "data: start\n" {
					t.Fatalf("initial SSE event: %q %v", line, err)
				}
				time.Sleep(400 * time.Millisecond)
				if g.snapshot().Active != 1 {
					t.Fatalf("an upload or queue budget ended the stream: %+v", g.snapshot())
				}
				release()
				rest, err := io.ReadAll(stream)
				if err != nil || line+string(rest) != "data: start\n\ndata: end\n\n" {
					t.Fatalf("SSE truncated after the upload budget: %q %v", line+string(rest), err)
				}
				response.Body.Close()
				gateEmpty(t, g)
				// Reuse the same socket after both budgets expired: a stale deadline would poison it.
				fmt.Fprint(conn, "POST /v1/messages HTTP/1.1\r\nHost: fixture\r\nContent-Length: 2\r\n\r\n{}")
				second, err := http.ReadResponse(reader, nil)
				if err != nil {
					t.Fatal(err)
				}
				body, err := io.ReadAll(second.Body)
				if err != nil || second.StatusCode != 200 || string(body) != "second" || calls.Load() != 2 {
					t.Fatalf("next request poisoned: %d %q %v calls=%d", second.StatusCode, body, err, calls.Load())
				}
				gateEmpty(t, g)
			})
		}
	}
}

func envMap(values map[string]string) func(string) string {
	return func(name string) string { return values[name] }
}

func TestLoadConfigLegacyEnvironmentAndFlagAliases(t *testing.T) {
	c, err := loadConfig(nil, envMap(nil))
	if err != nil || c.listen != ":9223" || c.controlSocket != "/run/ucp-frontdoor/control.sock" ||
		c.spoolDir != "" || c.target != "http://gateway:9223" || c.generation != "" ||
		c.maxQueued != 32 || c.maxActive != 64 || c.maxBodyBytes != 64<<20 || c.maxQueuedBytes != 256<<20 ||
		c.queueTimeout != 300*time.Second || c.uploadTimeout != 120*time.Second || c.dialTimeout != 30*time.Second ||
		c.retryAfterSec != 5 || c.ResponseHeaderTimeout != 0 || c.WriteChunkTimeout != 30*time.Second {
		t.Fatalf("legacy defaults: %+v %v", c, err)
	}
	env := envMap(map[string]string{
		"UCP_FRONT_LISTEN": ":9300", "UCP_FRONT_CONTROL_SOCKET": "/run/x/control.sock", "UCP_FRONT_TARGET": "http://gateway:9223",
		"UCP_FRONT_WORKER_BOOT": "boot-1", "UCP_FRONT_SPOOL_DIR": "/run/x/q", "UCP_FRONT_MAX_QUEUE": "3",
		"UCP_FRONT_MAX_ACTIVE": "4", "UCP_FRONT_MAX_BODY_BYTES": "100", "UCP_FRONT_MAX_QUEUE_BYTES": "200",
		"UCP_FRONT_QUEUE_WAIT_SECONDS": "6", "UCP_FRONT_UPLOAD_SECONDS": "7", "UCP_FRONT_CONNECT_SECONDS": "8",
		"UCP_FRONT_RETRY_AFTER_SECONDS": "9", "UCP_FRONT_RESPONSE_HEADER_SECONDS": "10", "UCP_FRONT_WRITE_SECONDS": "11",
	})
	c, err = loadConfig(nil, env)
	if err != nil || c.listen != ":9300" || c.controlSocket != "/run/x/control.sock" || c.generation != "boot-1" ||
		c.spoolDir != "/run/x/q" || c.maxQueued != 3 || c.maxActive != 4 || c.maxBodyBytes != 100 || c.maxQueuedBytes != 200 ||
		c.queueTimeout != 6*time.Second || c.uploadTimeout != 7*time.Second || c.dialTimeout != 8*time.Second ||
		c.retryAfterSec != 9 || c.ResponseHeaderTimeout != 10*time.Second || c.WriteChunkTimeout != 11*time.Second {
		t.Fatalf("legacy environment: %+v %v", c, err)
	}
	c, err = loadConfig([]string{
		"--worker-generation=boot-2", "--max-queue=9", "--listen=:1",
		"--control-socket=/run/y/control.sock", "--spool-dir=/run/y/q", "--target=http://127.0.0.1:9224",
		"--max-active=12", "--retry-after-seconds=13", "--max-body-bytes=14", "--max-queued-bytes=15",
		"--queue-timeout=16ms", "--upload-timeout=17ms", "--connect-timeout=18ms",
		"--response-header-timeout=0s", "--write-chunk-timeout=19ms",
	}, env)
	if err != nil || c.generation != "boot-2" || c.maxQueued != 9 || c.listen != ":1" ||
		c.controlSocket != "/run/y/control.sock" || c.spoolDir != "/run/y/q" || c.target != "http://127.0.0.1:9224" ||
		c.maxActive != 12 || c.retryAfterSec != 13 || c.maxBodyBytes != 14 || c.maxQueuedBytes != 15 ||
		c.queueTimeout != 16*time.Millisecond || c.uploadTimeout != 17*time.Millisecond || c.dialTimeout != 18*time.Millisecond ||
		c.ResponseHeaderTimeout != 0 || c.WriteChunkTimeout != 19*time.Millisecond {
		t.Fatalf("flag overrides must beat the environment: %+v %v", c, err)
	}
	c, err = loadConfig([]string{"--worker-boot=boot-3", "--max-queued=11"}, env)
	if err != nil || c.generation != "boot-3" || c.maxQueued != 11 {
		t.Fatalf("canonical flags must override the environment: %+v %v", c, err)
	}
	// Environment validation runs before flag overrides; zero is valid only for response-header seconds.
	if c, err := loadConfig(nil, envMap(map[string]string{"UCP_FRONT_RESPONSE_HEADER_SECONDS": "0"})); err != nil || c.ResponseHeaderTimeout != 0 {
		t.Fatalf("zero response-header seconds rejected: %+v %v", c, err)
	}
	for _, value := range []string{"0", "-1", "abc", "86401"} {
		_, err := loadConfig([]string{"--upload-timeout=5s"}, envMap(map[string]string{"UCP_FRONT_UPLOAD_SECONDS": value}))
		if err == nil || err.Error() != "invalid_config:UCP_FRONT_UPLOAD_SECONDS" {
			t.Fatalf("invalid upload budget %q accepted: %v", value, err)
		}
	}
	if _, err := loadConfig(nil, envMap(map[string]string{"UCP_FRONT_RESPONSE_HEADER_SECONDS": "-1"})); err == nil ||
		err.Error() != "invalid_config:UCP_FRONT_RESPONSE_HEADER_SECONDS" {
		t.Fatalf("negative response-header seconds accepted: %v", err)
	}
	if _, err := loadConfig(nil, envMap(map[string]string{"UCP_FRONT_MAX_BODY_BYTES": "1099511627777"})); err == nil ||
		err.Error() != "invalid_config:UCP_FRONT_MAX_BODY_BYTES" {
		t.Fatalf("over-cap body bytes accepted: %v", err)
	}
	// Flags may override with non-positive values; newGate remains the runtime bounds authority.
	badFlagCfg, err := loadConfig([]string{"--control-socket=/tmp/fd.sock", "--write-chunk-timeout=0s"}, envMap(nil))
	if err != nil || badFlagCfg.WriteChunkTimeout != 0 {
		t.Fatalf("flag-level zero duration should defer bounds to newGate: %+v %v", badFlagCfg, err)
	}
	if _, err := newGate(badFlagCfg); err == nil {
		t.Fatal("newGate accepted zero write-chunk-timeout")
	}
	if _, err := loadConfig([]string{"positional"}, envMap(nil)); err == nil {
		t.Fatal("positional serve arguments accepted")
	}
}

func TestCtlPositionalCommandsBindInstance(t *testing.T) {
	g, _ := fixture(t, http.NotFoundHandler(), nil)
	socketClient(t, g)
	env := envMap(map[string]string{"UCP_FRONT_CONTROL_SOCKET": g.cfg.controlSocket})
	invoke := func(args ...string) (int, map[string]any) {
		t.Helper()
		var out bytes.Buffer
		code := ctl(args, env, &out)
		var value map[string]any
		if err := json.Unmarshal(out.Bytes(), &value); err != nil {
			t.Fatalf("ctl %v printed non-JSON %q", args, out.String())
		}
		return code, value
	}
	if code, out := invoke(); code != 2 || out["error"] != "missing_action" {
		t.Fatalf("missing action: %d %v", code, out)
	}
	if code, out := invoke("status", "extra"); code != 2 || out["error"] != "invalid_arguments" {
		t.Fatalf("extra positional: %d %v", code, out)
	}
	code, out := invoke("status")
	if code != 0 || out["instance_id"] != g.snapshot().InstanceID || out["worker_boot"] != "worker-1" {
		t.Fatalf("status: %d %v", code, out)
	}
	if code, out := invoke("hold", "--owner", "deploy", "--worker-boot", "worker-1"); code != 0 || out["state"] != holding {
		t.Fatalf("hold: %d %v", code, out)
	}
	if code, out := invoke("hold", "--owner", "other"); code != 1 || out["error"] != "state_or_owner_conflict" {
		t.Fatalf("foreign hold: %d %v", code, out)
	}
	if code, _ := invoke("cancel", "--owner", "deploy", "--instance", "stale-instance"); code != 1 {
		t.Fatal("stale instance fence accepted")
	}
	if code, out := invoke("cancel", "--owner", "deploy", "--worker-boot", "worker-1"); code != 0 || out["state"] != serving {
		t.Fatalf("cancel: %d %v", code, out)
	}
	missing := filepath.Join(filepath.Dir(g.cfg.controlSocket), "missing.sock")
	if code, out := invoke("status", "--socket", missing); code != 1 || out["error"] != "control_unavailable" {
		t.Fatalf("unreachable socket: %d %v", code, out)
	}
	if got := run([]string{"bogus"}); got != 2 {
		t.Fatalf("unknown command exit %d", got)
	}
}
