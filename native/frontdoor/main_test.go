package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"net/textproto"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const testTimeout = 5 * time.Second

func fixture(t *testing.T, upstream http.Handler, adjust func(*config)) (*Gate, *httptest.Server) {
	t.Helper()
	backend := httptest.NewServer(upstream)
	t.Cleanup(backend.Close)
	// Keep the Unix address short even when the system's temporary path is long.
	dir, err := os.MkdirTemp("/tmp", "frontdoor-test-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.RemoveAll(dir); err != nil {
			t.Error(err)
		}
	})
	c := config{controlSocket: filepath.Join(dir, "control.sock"), target: backend.URL,
		generation: "worker-1", maxActive: 1, maxQueued: 4, maxQueuedBytes: 64,
		maxBodyBytes: 32, retryAfterSec: 7, queueTimeout: 3 * testTimeout,
		uploadTimeout: testTimeout, dialTimeout: testTimeout,
		ResponseHeaderTimeout: testTimeout, WriteChunkTimeout: testTimeout}
	if adjust != nil {
		adjust(&c)
	}
	g, err := newGate(c)
	if err != nil {
		t.Fatal(err)
	}
	front := httptest.NewServer(g)
	front.Client().Timeout = testTimeout
	t.Cleanup(front.Close)
	return g, front
}

func waitStatus(t *testing.T, g *Gate, matches func(status) bool) status {
	t.Helper()
	deadline := time.After(testTimeout)
	tick := time.NewTicker(time.Millisecond)
	defer tick.Stop()
	for {
		g.mu.Lock()
		s := g.snapshotLocked()
		g.mu.Unlock()
		if matches(s) {
			return s
		}
		select {
		case <-tick.C:
		case <-deadline:
			t.Fatalf("unexpected gate status: %+v", s)
		}
	}
}

func controlBody(owner, generation string) command {
	return command{Owner: owner, WorkerBoot: generation}
}

func activation(owner, generation, target string) command {
	return command{Owner: owner, WorkerBoot: generation, Target: target}
}

func change(t *testing.T, g *Gate, action string, c command) status {
	t.Helper()
	s, code, message := g.control(context.Background(), action, c)
	if code != http.StatusOK {
		t.Fatalf("%s: HTTP %d: %s", action, code, message)
	}
	return s
}

func unblock() (<-chan struct{}, func()) {
	c := make(chan struct{})
	var once sync.Once
	return c, func() { once.Do(func() { close(c) }) }
}

func workerHealth(w http.ResponseWriter, generation string) {
	fmt.Fprintf(w, `{"status":"ok","state":"serving","worker_generation":%q}`, generation)
}

func TestStreamsBeforeUpstreamEOF(t *testing.T) {
	for _, contentType := range []string{"text/event-stream", "application/octet-stream"} {
		t.Run(contentType, func(t *testing.T) {
			finish, release := unblock()
			const first, last = "data: first\n\n", "data: last\n\n"
			_, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", contentType)
				// The non-SSE case has neither implicit ReverseProxy flush rule.
				w.Header().Set("Content-Length", fmt.Sprint(len(first)+len(last)))
				fmt.Fprint(w, first)
				w.(http.Flusher).Flush()
				select {
				case <-finish:
					fmt.Fprint(w, last)
				case <-r.Context().Done():
				}
			}), nil)
			defer release()
			resp, err := front.Client().Get(front.URL + "/stream")
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			chunk := make([]byte, len(first))
			_, err = io.ReadFull(resp.Body, chunk)
			if err != nil || string(chunk) != first || resp.StatusCode != 200 {
				t.Fatalf("first chunk before EOF: status=%d chunk=%q err=%v", resp.StatusCode, chunk, err)
			}
			release()
			rest, err := io.ReadAll(resp.Body)
			if err != nil || string(rest) != last {
				t.Fatalf("stream remainder=%q err=%v", rest, err)
			}
		})
	}
}

type clientResult struct {
	code   int
	header http.Header
	body   string
	err    error
}

func result(client *http.Client, req *http.Request) clientResult {
	resp, err := client.Do(req)
	if err != nil {
		return clientResult{err: err}
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	return clientResult{resp.StatusCode, resp.Header, string(body), err}
}

func send(t *testing.T, front *httptest.Server, method, path string, body io.Reader, ctx context.Context) <-chan clientResult {
	t.Helper()
	req, err := http.NewRequestWithContext(ctx, method, front.URL+path, body)
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan clientResult, 1)
	go func() { done <- result(front.Client(), req) }()
	return done
}

func receive[T any](t *testing.T, ch <-chan T) T {
	t.Helper()
	select {
	case v := <-ch:
		return v
	case <-time.After(testTimeout):
		t.Fatal("timed out waiting for test event")
		var zero T
		return zero
	}
}

func expect(t *testing.T, got clientResult, code int, contains string) {
	t.Helper()
	if got.err != nil || got.code != code || !strings.Contains(got.body, contains) {
		t.Fatalf("want HTTP %d with %q: got %+v", code, contains, got)
	}
}

func TestFIFOHoldsReadyFollowerBehindUpload(t *testing.T) {
	arrivals := make(chan string, 2)
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/health" {
			workerHealth(w, "worker-2")
			return
		}
		body, err := io.ReadAll(r.Body)
		if err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		arrivals <- r.URL.Path
		fmt.Fprintf(w, "%s:%s", r.Header.Get(expectedHeader), body)
	}), nil)
	change(t, g, "hold", controlBody("release-1", "worker-1"))
	reader, writer := io.Pipe()
	defer writer.Close()
	first := send(t, front, http.MethodPost, "/first", reader, context.Background())
	waitStatus(t, g, func(s status) bool { return s.Queued == 1 })
	second := send(t, front, http.MethodPost, "/second", strings.NewReader("two"), context.Background())
	waitStatus(t, g, func(s status) bool { return s.Queued == 2 && s.QueuedBytes == 3 })
	change(t, g, "switching", controlBody("release-1", "worker-1"))
	s := change(t, g, "activate", activation("release-1", "worker-2", g.cfg.target))
	if s.Active != 0 || s.Queued != 2 {
		t.Fatalf("unfinished head was bypassed: %+v", s)
	}
	if _, err := io.WriteString(writer, "one"); err != nil {
		t.Fatal(err)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	if a, b := receive(t, arrivals), receive(t, arrivals); a != "/first" || b != "/second" {
		t.Fatalf("FIFO dispatch order: %q, %q", a, b)
	}
	expect(t, receive(t, first), http.StatusOK, "worker-2:one")
	expect(t, receive(t, second), http.StatusOK, "worker-2:two")
	waitStatus(t, g, func(s status) bool { return s.Active+s.Queued == 0 && s.QueuedBytes == 0 })
}

func TestQueueBudgetsReleasedOnDisconnect(t *testing.T) {
	g, front := fixture(t, http.NotFoundHandler(), func(c *config) {
		c.maxQueued = 2
		c.maxQueuedBytes = 4
	})
	change(t, g, "hold", controlBody("release-1", "worker-1"))
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	first := send(t, front, http.MethodPost, "/first", strings.NewReader("1234"), ctx)
	waitStatus(t, g, func(s status) bool { return s.Queued == 1 && s.QueuedBytes == 4 })
	overflow := receive(t, send(t, front, http.MethodPost, "/bytes", strings.NewReader("5"), context.Background()))
	expect(t, overflow, http.StatusServiceUnavailable, "queue_bytes_limit")
	if overflow.header.Get("Retry-After") != "7" {
		t.Fatalf("byte saturation headers: %v", overflow.header)
	}
	ctx2, cancel2 := context.WithCancel(context.Background())
	defer cancel2()
	second := send(t, front, http.MethodGet, "/second", nil, ctx2)
	waitStatus(t, g, func(s status) bool { return s.Queued == 2 })
	full := receive(t, send(t, front, http.MethodGet, "/full", nil, context.Background()))
	expect(t, full, http.StatusServiceUnavailable, "queue_full")
	if full.header.Get("Retry-After") != "7" {
		t.Fatalf("queue saturation headers: %v", full.header)
	}
	cancel()
	if got := receive(t, first); !errors.Is(got.err, context.Canceled) {
		t.Fatalf("expected client cancellation: %+v", got)
	}
	waitStatus(t, g, func(s status) bool { return s.Queued == 1 && s.QueuedBytes == 0 })
	ctx3, cancel3 := context.WithCancel(context.Background())
	defer cancel3()
	third := send(t, front, http.MethodPost, "/third", strings.NewReader("abcd"), ctx3)
	waitStatus(t, g, func(s status) bool { return s.Queued == 2 && s.QueuedBytes == 4 })
	cancel2()
	cancel3()
	receive(t, second)
	receive(t, third)
	waitStatus(t, g, func(s status) bool { return s.Queued == 0 && s.QueuedBytes == 0 })
}

func TestQueueDeadlineReleasesReservation(t *testing.T) {
	g, front := fixture(t, http.NotFoundHandler(), func(c *config) { c.queueTimeout = 250 * time.Millisecond })
	change(t, g, "hold", controlBody("release-1", "worker-1"))
	got := receive(t, send(t, front, http.MethodPost, "/waiting", strings.NewReader("queued"), context.Background()))
	expect(t, got, http.StatusGatewayTimeout, "update_queue_wait_expired")
	waitStatus(t, g, func(s status) bool { return s.Queued == 0 && s.QueuedBytes == 0 })
}

func TestIncompleteQueuedUploadExpires(t *testing.T) {
	g, front := fixture(t, http.NotFoundHandler(), func(c *config) { c.queueTimeout = 500 * time.Millisecond })
	change(t, g, "hold", controlBody("release-1", "worker-1"))
	conn, err := net.DialTimeout("tcp", front.Listener.Addr().String(), testTimeout)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	if err := conn.SetDeadline(time.Now().Add(testTimeout)); err != nil {
		t.Fatal(err)
	}
	if _, err := io.WriteString(conn, "POST /upload HTTP/1.1\r\nHost: local\r\nContent-Length: 8\r\n\r\nabc"); err != nil {
		t.Fatal(err)
	}
	waitStatus(t, g, func(s status) bool { return s.Queued == 1 && s.QueuedBytes == 3 })
	resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	expect(t, clientResult{code: resp.StatusCode, body: string(body), err: err}, 504, "update_queue_wait_expired")
	if !resp.Close {
		t.Fatal("an incomplete upload left a reusable socket")
	}
	waitStatus(t, g, func(s status) bool { return s.Queued == 0 && s.QueuedBytes == 0 })
}

func TestUploadBodyLimits(t *testing.T) {
	for _, tc := range []struct {
		name    string
		payload string
		code    int
	}{
		{"below", "123", http.StatusNoContent},
		{"exact", "1234", http.StatusNoContent},
		{"over", "12345", http.StatusRequestEntityTooLarge},
	} {
		t.Run(tc.name, func(t *testing.T) {
			observed := make(chan int64, 1)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				b, err := startUpload(w, r, 4, time.Now().Add(testTimeout), errUploadTimeout)
				if err != nil {
					t.Error(err)
					w.WriteHeader(http.StatusInternalServerError)
					return
				}
				defer b.Close()
				_, err = io.Copy(io.Discard, b)
				observed <- b.readBytes
				if err != nil {
					var limit *http.MaxBytesError
					if !errors.As(err, &limit) || limit.Limit != 4 {
						t.Errorf("unexpected read error: %v", err)
					}
					WritePhaseError(w, phaseUpload, err, 7)
					return
				}
				w.WriteHeader(http.StatusNoContent)
			}))
			defer server.Close()
			server.Client().Timeout = testTimeout
			// Do not infer a Content-Length: exercise the reader, not the header check.
			body := struct{ io.Reader }{strings.NewReader(tc.payload)}
			got := receive(t, send(t, server, http.MethodPost, "/", body, context.Background()))
			expect(t, got, tc.code, "")
			if n := receive(t, observed); n != min(int64(len(tc.payload)), 4) {
				t.Fatalf("accounted bytes=%d", n)
			}
		})
	}
}

func TestProxyRejectsOversizeUploads(t *testing.T) {
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, err := io.Copy(io.Discard, r.Body); err == nil {
			w.WriteHeader(http.StatusNoContent)
		}
	}), func(c *config) { c.maxBodyBytes = 4 })
	for _, body := range []io.Reader{strings.NewReader("excess"), struct{ io.Reader }{strings.NewReader("excess")}} {
		expect(t, receive(t, send(t, front, http.MethodPost, "/upload", body, context.Background())),
			http.StatusRequestEntityTooLarge, "request_body_limit")
	}
	waitStatus(t, g, func(s status) bool { return s.Active == 0 })
}

func TestWritePhaseError(t *testing.T) {
	for _, tc := range []struct {
		name, phase string
		err         error
		code        int
		message     string
		retry       string
	}{
		{"queue full", phaseQueue, errQueueFull, 503, "queue_full", "11"},
		{"upload full is not queue full", phaseUpload, errQueueFull, 400, "request_upload_failed", ""},
		{"upload timeout", phaseUpload, errUploadTimeout, 408, "request_upload_expired", ""},
		{"socket timeout", phaseUpload, os.ErrDeadlineExceeded, 408, "request_upload_expired", ""},
		{"queue timeout", phaseQueue, context.DeadlineExceeded, 504, "update_queue_wait_expired", ""},
		{"queue deadline during upload", phaseUpload, context.DeadlineExceeded, 504, "update_queue_wait_expired", ""},
		{"upload cap", phaseUpload, &http.MaxBytesError{Limit: 4}, 413, "request_body_limit", ""},
		{"queue cap", phaseQueue, errBodyLimit, 413, "request_body_limit", ""},
		{"upload bytes", phaseUpload, errQueueBytes, 503, "queue_bytes_limit", "11"},
		{"queue bytes", phaseQueue, errQueueBytes, 503, "queue_bytes_limit", "11"},
		{"opaque error", phaseUpload, errors.New("sensitive detail"), 400, "request_upload_failed", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := httptest.NewRecorder()
			WritePhaseError(w, tc.phase, tc.err, 11)
			expect(t, clientResult{code: w.Code, body: w.Body.String()}, tc.code, tc.message)
			if w.Header().Get("Retry-After") != tc.retry ||
				(w.Header().Get("Connection") == "close") != (tc.phase == phaseUpload) ||
				w.Header().Get("Content-Type") != "application/json" || strings.Contains(w.Body.String(), "sensitive detail") {
				t.Fatalf("unexpected response: headers=%v body=%s", w.Header(), w.Body)
			}
		})
	}
}

func socketClient(t *testing.T, g *Gate) *http.Client {
	t.Helper()
	listener, err := controlListener(g.cfg.controlSocket)
	if err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: http.HandlerFunc(g.ControlHTTP), ReadTimeout: testTimeout}
	done := make(chan error, 1)
	go func() { done <- server.Serve(listener) }()
	t.Cleanup(func() {
		_ = listener.Close()
		_ = server.Close()
		if err := receive(t, done); !errors.Is(err, http.ErrServerClosed) && !errors.Is(err, net.ErrClosed) {
			t.Errorf("control listener: %v", err)
		}
	})
	info, err := os.Lstat(g.cfg.controlSocket)
	if err != nil || info.Mode().Perm() != 0600 || info.Mode()&os.ModeSocket == 0 {
		t.Fatalf("control socket mode: %v, err=%v", info, err)
	}
	if other, err := controlListener(g.cfg.controlSocket); err == nil {
		other.Close()
		t.Fatal("second listener displaced the control socket")
	}
	transport := &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", g.cfg.controlSocket)
	}}
	t.Cleanup(transport.CloseIdleConnections)
	return &http.Client{Transport: transport, Timeout: testTimeout}
}

func callSocket(t *testing.T, client *http.Client, method, path string, body string) clientResult {
	t.Helper()
	req, err := http.NewRequest(method, "http://control"+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	return result(client, req)
}

func TestUnixControlFencesOwnerGenerationAndActiveStream(t *testing.T) {
	finish, release := unblock()
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "data: existing\n\n")
		w.(http.Flusher).Flush()
		select {
		case <-finish:
		case <-r.Context().Done():
		}
	}), nil)
	defer release()
	var ready atomic.Bool
	var healthChecks atomic.Int32
	next := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/health" {
			healthChecks.Add(1)
			if r.Header.Get(expectedHeader) != "worker-2" {
				w.WriteHeader(http.StatusServiceUnavailable)
				return
			}
			if ready.Load() {
				workerHealth(w, "worker-2")
			} else {
				workerHealth(w, "worker-1")
			}
			return
		}
		fmt.Fprint(w, r.Header.Get(expectedHeader))
	}))
	defer next.Close()
	client := socketClient(t, g)
	resp, err := front.Client().Get(front.URL + "/stream")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	line, err := bufio.NewReader(resp.Body).ReadString('\n')
	if err != nil || line != "data: existing\n" {
		t.Fatalf("expected active stream, got %q (%v)", line, err)
	}
	post := func(action string, c command) clientResult {
		b, err := json.Marshal(c)
		if err != nil {
			t.Fatal(err)
		}
		return callSocket(t, client, http.MethodPost, "/"+action, string(b))
	}
	instance := g.snapshot().InstanceID
	expect(t, callSocket(t, client, http.MethodGet, "/status", ""), 200, `"active":1`)
	expect(t, callSocket(t, client, http.MethodGet, "/status", ""), 200, `"instance_id":"`+instance+`"`)
	expect(t, callSocket(t, client, http.MethodGet, "/hold", ""), 405, "method_not_allowed")
	expect(t, callSocket(t, client, http.MethodGet, "/control/status", ""), 404, "not_found")
	expect(t, callSocket(t, client, http.MethodPost, "/hold", `{"owner":"deploy","unknown":1}`), 400, "invalid_control_request")
	expect(t, post("hold", controlBody("deploy", "stale")), 409, "state_or_owner_conflict")
	expect(t, post("hold", command{Owner: "deploy", Instance: "other-instance"}), 409, "state_or_owner_conflict")
	expect(t, post("hold", command{Owner: "deploy", Instance: instance, WorkerBoot: "worker-1"}), 200, `"state":"holding"`)
	expect(t, post("hold", controlBody("deploy", "worker-1")), 200, `"state":"holding"`)
	expect(t, post("hold", controlBody("different", "worker-1")), 409, "state_or_owner_conflict")
	expect(t, post("switching", controlBody("deploy", "worker-1")), 409, "state_or_owner_conflict")
	release()
	if _, err := io.Copy(io.Discard, resp.Body); err != nil {
		t.Fatal(err)
	}
	waitStatus(t, g, func(s status) bool { return s.Active == 0 })
	expect(t, post("switching", controlBody("different", "worker-1")), 409, "state_or_owner_conflict")
	expect(t, post("switching", controlBody("deploy", "worker-1")), 200, `"state":"switching"`)
	expect(t, post("cancel", controlBody("deploy", "worker-1")), 409, "state_or_owner_conflict")
	expect(t, post("activate", activation("different", "worker-2", next.URL)), 409, "state_or_owner_conflict")
	expect(t, post("activate", activation("deploy", "worker 2", next.URL)), 400, "invalid_control_request")
	expect(t, post("activate", activation("deploy", "worker-2", "http://user:secret@127.0.0.1:1")), 400, "invalid_control_request")
	if got := healthChecks.Load(); got != 0 {
		t.Fatalf("unfenced operation reached staged worker: %d", got)
	}
	expect(t, post("activate", activation("deploy", "worker-2", next.URL)), 503, "worker_generation_unverified")
	expect(t, callSocket(t, client, http.MethodGet, "/status", ""), 200, `"state":"switching"`)
	ready.Store(true)
	expect(t, post("activate", activation("deploy", "worker-2", next.URL)), 200, `"state":"serving"`)
	expect(t, callSocket(t, client, http.MethodGet, "/status", ""), 200, `"worker_boot":"worker-2"`)
	expect(t, receive(t, send(t, front, http.MethodGet, "/after", nil, context.Background())), 200, "worker-2")
	expect(t, post("hold", controlBody("deploy", "worker-1")), 409, "state_or_owner_conflict")
}

func TestPublicHeaderAndRouteBoundaries(t *testing.T) {
	_, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		for _, h := range []string{"Connection", "X-Hop", "X-Internal-Owner", "X-Frontdoor-Owner", "Forwarded", "Te", "X-UCP-Route"} {
			if r.Header.Get(h) != "" && !(h == "Connection" && r.Header.Get(h) == "close") {
				t.Errorf("untrusted header reached upstream: %s", h)
			}
		}
		if r.Header.Get(expectedHeader) != "worker-1" || r.Header.Get("X-Forwarded-For") == "spoof" ||
			r.Header.Get("Authorization") != "test-value" {
			t.Error("generation, forwarding, or end-to-end authorization header was mishandled")
		}
		// net/http strips the entire Connection field when it sees a close token.
		// Write the fixture response as sent on the wire, without that token.
		conn, buf, err := http.NewResponseController(w).Hijack()
		if err != nil {
			t.Error(err)
			return
		}
		defer conn.Close()
		fmt.Fprint(buf, "HTTP/1.1 204 No Content\r\nConnection: X-Reply-Hop\r\nX-Reply-Hop: private\r\nX-Internal-Owner: private\r\n\r\n")
		if err := buf.Flush(); err != nil {
			t.Error(err)
		}
	}), nil)
	for _, path := range []string{"/control/hold", "/%63ontrol/status", "/admin/release/drain", "/public/../internal/status",
		"/__lifecycle/status", "/__drain", "/__frontdoor/x", "/__control", "/internal-anthropic-shim/v1/messages", "/admin"} {
		expect(t, receive(t, send(t, front, http.MethodPost, path, nil, context.Background())), 404, "not_found")
	}
	req, err := http.NewRequest(http.MethodGet, front.URL+"/public", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Connection", "X-Hop")
	for _, h := range []string{"X-Hop", "X-Internal-Owner", "X-Frontdoor-Owner", "Forwarded", "X-Forwarded-For", expectedHeader, "X-UCP-Route"} {
		req.Header.Set(h, "spoof")
	}
	req.Header.Set("Te", "trailers")
	req.Header.Set("Authorization", "test-value")
	got := result(front.Client(), req)
	expect(t, got, http.StatusNoContent, "")
	if got.header.Get("X-Internal-Owner") != "" || got.header.Get("X-Reply-Hop") != "" {
		t.Fatalf("private response headers leaked: %v", got.header)
	}
}

func rawPublicConn(t *testing.T, front *httptest.Server) *net.TCPConn {
	t.Helper()
	conn, err := net.DialTimeout("tcp", front.Listener.Addr().String(), testTimeout)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	if err := conn.SetDeadline(time.Now().Add(testTimeout)); err != nil {
		t.Fatal(err)
	}
	return conn.(*net.TCPConn)
}

func TestEarlyWorkerSuccessCannotMaskUploadFailure(t *testing.T) {
	for _, tc := range []struct {
		name, remaining, message string
		code                     int
	}{
		{"oversize", "5\r\n12345\r\n0\r\n\r\n", "request_body_limit", http.StatusRequestEntityTooLarge},
		{"timeout", "", "request_upload_expired", http.StatusRequestTimeout},
	} {
		t.Run(tc.name, func(t *testing.T) {
			finish, release := unblock()
			g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if err := http.NewResponseController(w).EnableFullDuplex(); err != nil {
					t.Error(err)
					return
				}
				w.WriteHeader(http.StatusOK)
				fmt.Fprint(w, "premature success")
				w.(http.Flusher).Flush()
				<-finish
			}), func(c *config) { c.maxBodyBytes, c.uploadTimeout = 4, 750*time.Millisecond })
			defer release()
			seen := make(chan struct{})
			modify := g.proxy.ModifyResponse
			g.proxy.ModifyResponse = func(resp *http.Response) error {
				close(seen)
				return modify(resp)
			}
			conn := rawPublicConn(t, front)
			if _, err := io.WriteString(conn, "POST / HTTP/1.1\r\nHost: local\r\nTransfer-Encoding: chunked\r\n\r\n"); err != nil {
				t.Fatal(err)
			}
			receive(t, seen)
			if tc.remaining != "" {
				if _, err := io.WriteString(conn, tc.remaining); err != nil {
					t.Fatal(err)
				}
			}
			resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			body, err := io.ReadAll(resp.Body)
			expect(t, clientResult{code: resp.StatusCode, body: string(body), err: err}, tc.code, tc.message)
			if !resp.Close {
				t.Fatal("failed upload left a reusable connection")
			}
			waitStatus(t, g, func(s status) bool { return s.Active == 0 })
		})
	}
}

type zeroReader struct{}

func (zeroReader) Read(p []byte) (int, error) {
	clear(p)
	return len(p), nil
}

func TestWorkerNotReadingUploadReleasesPermit(t *testing.T) {
	for _, queued := range []bool{false, true} {
		t.Run(fmt.Sprint("queued=", queued), func(t *testing.T) {
			const size = 32 << 20
			finish, release := unblock()
			arrived := make(chan struct{})
			g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/health" {
					workerHealth(w, "worker-2")
					return
				}
				close(arrived)
				<-finish // Neither read the upload nor send a response.
			}), func(c *config) {
				c.maxBodyBytes, c.maxQueuedBytes = size, size
				c.uploadTimeout = time.Second
			})
			defer release()
			if queued {
				change(t, g, "hold", controlBody("deploy", "worker-1"))
			}
			conn := rawPublicConn(t, front)
			if _, err := fmt.Fprintf(conn, "POST /upload HTTP/1.1\r\nHost: local\r\nContent-Length: %d\r\n\r\n", size); err != nil {
				t.Fatal(err)
			}
			sent := make(chan struct{})
			go func() {
				defer close(sent)
				// On the direct path a correct early 408 can interrupt this write.
				_, _ = io.CopyN(conn, zeroReader{}, size)
			}()
			defer func() {
				_ = conn.Close()
				<-sent
			}()
			if queued {
				waitStatus(t, g, func(s status) bool { return s.QueuedBytes == size })
				change(t, g, "switching", controlBody("deploy", "worker-1"))
				change(t, g, "activate", activation("deploy", "worker-2", g.cfg.target))
			}
			receive(t, arrived)
			resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			body, err := io.ReadAll(resp.Body)
			expect(t, clientResult{code: resp.StatusCode, body: string(body), err: err}, http.StatusRequestTimeout, "request_upload_expired")
			waitStatus(t, g, func(s status) bool { return s.Active == 0 && s.QueuedBytes == 0 })
		})
	}
}

func TestInformationalHeadersAndResponseTrailers(t *testing.T) {
	_, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		h := w.Header()
		h.Set("Link", "</style.css>; rel=preload")
		h.Set("X-Frontdoor-Owner", "secret")
		h.Set("X-Internal-Epoch", "secret")
		h.Set("Connection", "X-Hop")
		h.Set("X-Hop", "secret")
		h.Set("Keep-Alive", "timeout=30")
		w.WriteHeader(http.StatusEarlyHints)
		clear(h)
		h.Set("Trailer", "X-Public-Result, X-Internal-Announced")
		fmt.Fprint(w, "payload")
		w.(http.Flusher).Flush()
		h.Set("X-Public-Result", "verified")
		h.Set("X-Internal-Announced", "secret")
		h.Set(http.TrailerPrefix+"X-Frontdoor-Late", "secret")
		h.Set(http.TrailerPrefix+"X-Public-Late", "verified")
	}), nil)
	var hints http.Header
	trace := &httptrace.ClientTrace{Got1xxResponse: func(code int, h textproto.MIMEHeader) error {
		if code != http.StatusEarlyHints {
			return fmt.Errorf("unexpected informational status %d", code)
		}
		hints = http.Header(h).Clone()
		return nil
	}}
	req, err := http.NewRequestWithContext(httptrace.WithClientTrace(context.Background(), trace), http.MethodGet, front.URL, nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := front.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if len(hints) != 1 || hints.Get("Link") != "</style.css>; rel=preload" {
		t.Fatalf("unexpected informational headers: %v", hints)
	}
	if len(resp.Trailer) != 1 {
		t.Fatalf("unexpected trailer announcement: %v", resp.Trailer)
	}
	if body, err := io.ReadAll(resp.Body); err != nil || string(body) != "payload" {
		t.Fatalf("body=%q err=%v", body, err)
	}
	if len(resp.Trailer) != 2 || resp.Trailer.Get("X-Public-Result") != "verified" || resp.Trailer.Get("X-Public-Late") != "verified" {
		t.Fatalf("unexpected response trailers: %v", resp.Trailer)
	}
}

func TestControlListenerRecoversStaleSocketButRefusesLiveOwner(t *testing.T) {
	g, _ := fixture(t, http.NotFoundHandler(), nil)
	socket := g.cfg.controlSocket
	previous, err := controlListener(socket)
	if err != nil {
		t.Fatal(err)
	}
	defer previous.Close()
	previous.SetUnlinkOnClose(false) // Emulate a crash leaving the inode with no lock owner.
	if err := previous.Close(); err != nil {
		t.Fatal(err)
	}
	if info, err := os.Lstat(socket); err != nil || info.Mode()&os.ModeSocket == 0 {
		t.Fatalf("expected stale socket, got %v (%v)", info, err)
	}
	live, err := controlListener(socket)
	if err != nil {
		t.Fatal(err)
	}
	defer live.Close()
	info, err := os.Lstat(socket)
	if err != nil || info.Mode().Perm() != 0600 || info.Mode()&os.ModeSocket == 0 {
		t.Fatalf("rebound socket has wrong mode: %v (%v)", info, err)
	}
	if other, err := controlListener(socket); err == nil {
		other.Close()
		t.Fatal("second owner acquired live socket lock")
	}
	if after, err := os.Lstat(socket); err != nil || !os.SameFile(info, after) {
		t.Fatalf("live socket was displaced: %v (%v)", after, err)
	}
	if err := live.Close(); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(socket, []byte("preserve"), 0600); err != nil {
		t.Fatal(err)
	}
	if other, err := controlListener(socket); err == nil {
		other.Close()
		t.Fatal("nonsocket path was accepted")
	}
	if data, err := os.ReadFile(socket); err != nil || string(data) != "preserve" {
		t.Fatalf("nonsocket path was changed: %q (%v)", data, err)
	}
}

func TestResponseHeaderTimeoutReleasesPermit(t *testing.T) {
	arrived := make(chan struct{})
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/wait" {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		close(arrived)
		<-r.Context().Done()
	}), func(c *config) { c.ResponseHeaderTimeout = 200 * time.Millisecond })
	waiting := send(t, front, http.MethodGet, "/wait", nil, context.Background())
	receive(t, arrived)
	expect(t, receive(t, waiting), http.StatusBadGateway, "upstream_unavailable")
	expect(t, receive(t, send(t, front, http.MethodGet, "/next", nil, context.Background())), http.StatusNoContent, "")
	waitStatus(t, g, func(s status) bool { return s.Active == 0 })
}

func TestChunkWriteTimeoutDoesNotLimitHealthySSE(t *testing.T) {
	const limit = 100 * time.Millisecond
	next := make(chan struct{}, 1)
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, err := io.Copy(io.Discard, r.Body); err != nil {
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		for i := 0; i < 3; i++ {
			fmt.Fprintf(w, "data: %d\n\n", i)
			w.(http.Flusher).Flush()
			if i < 2 {
				select {
				case <-next:
				case <-r.Context().Done():
					return
				}
			}
		}
	}), func(c *config) {
		c.ResponseHeaderTimeout, c.WriteChunkTimeout, c.uploadTimeout = testTimeout, limit, 500*time.Millisecond
	})
	resp, err := front.Client().Post(front.URL, "text/plain", strings.NewReader("payload"))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	for i := 0; i < 3; i++ {
		want := fmt.Sprintf("data: %d\n\n", i)
		got := make([]byte, len(want))
		if _, err := io.ReadFull(resp.Body, got); err != nil || string(got) != want {
			t.Fatalf("SSE event %d: %q (%v)", i, got, err)
		}
		if i < 2 {
			time.Sleep(3 * limit) // Also make the stream outlive the upload timeout.
			next <- struct{}{}
		}
	}
	waitStatus(t, g, func(s status) bool { return s.Active == 0 })
}

func TestChunkWriteTimeoutReleasesStalledReader(t *testing.T) {
	started := make(chan struct{})
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.(http.Flusher).Flush()
		close(started)
		chunk := make([]byte, 32<<10)
		for i := 0; i < 1024; i++ {
			if _, err := w.Write(chunk); err != nil {
				return
			}
			w.(http.Flusher).Flush()
		}
	}), func(c *config) { c.WriteChunkTimeout = 200 * time.Millisecond })
	conn := rawPublicConn(t, front)
	if err := conn.SetReadBuffer(1024); err != nil {
		t.Fatal(err)
	}
	if _, err := io.WriteString(conn, "GET / HTTP/1.1\r\nHost: local\r\n\r\n"); err != nil {
		t.Fatal(err)
	}
	receive(t, started)
	waitStatus(t, g, func(s status) bool { return s.Active == 0 })
}

func TestQueuedAndStoredBytesAcrossAdmissionAndLateSpoolCancel(t *testing.T) {
	t.Run("active-retains-stored-not-queued", func(t *testing.T) {
		finish, release := unblock()
		arrived := make(chan struct{})
		g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == healthPath {
				workerHealth(w, "worker-2")
				return
			}
			close(arrived)
			_, _ = io.Copy(io.Discard, r.Body)
			<-finish
			w.WriteHeader(http.StatusNoContent)
		}), func(c *config) {
			c.maxQueued = 2
			c.maxQueuedBytes = 10
		})
		defer release()

		change(t, g, "hold", controlBody("release-1", "worker-1"))
		first := send(t, front, http.MethodPost, "/first", strings.NewReader("123456"), context.Background())
		waitStatus(t, g, func(s status) bool { return s.Queued == 1 && s.QueuedBytes == 6 && s.StoredBytes == 6 })

		change(t, g, "switching", controlBody("release-1", "worker-1"))
		change(t, g, "activate", activation("release-1", "worker-2", g.cfg.target))
		receive(t, arrived)
		waitStatus(t, g, func(s status) bool { return s.Active == 1 && s.Queued == 0 && s.QueuedBytes == 0 && s.StoredBytes == 6 })

		// Remaining spool budget reflects the active request's retained storedBytes (10 - 6 = 4).
		overflow := receive(t, send(t, front, http.MethodPost, "/over", strings.NewReader("12345"), context.Background()))
		expect(t, overflow, http.StatusServiceUnavailable, "queue_bytes_limit")
		waitStatus(t, g, func(s status) bool { return s.Active == 1 && s.Queued == 0 && s.QueuedBytes == 0 && s.StoredBytes == 6 })

		release()
		expect(t, receive(t, first), http.StatusNoContent, "")
		waitStatus(t, g, func(s status) bool { return s.Active == 0 && s.Queued == 0 && s.QueuedBytes == 0 && s.StoredBytes == 0 })
	})

	t.Run("expired-head-pumped-mid-spool-releases-once", func(t *testing.T) {
		dir, err := os.MkdirTemp("/tmp", "frontdoor-spool-")
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.RemoveAll(dir) })
		g, err := newGate(config{
			controlSocket: filepath.Join(dir, "control.sock"), target: "http://127.0.0.1:1",
			generation: "worker-1", maxActive: 1, maxQueued: 4, maxQueuedBytes: 64,
			maxBodyBytes: 32, retryAfterSec: 5, queueTimeout: testTimeout,
			uploadTimeout: testTimeout, dialTimeout: testTimeout,
			ResponseHeaderTimeout: testTimeout, WriteChunkTimeout: testTimeout,
		})
		if err != nil {
			t.Fatal(err)
		}

		// Hold gate, queue an uploading head, and queue a second request with a known charge.
		change(t, g, "hold", controlBody("release-1", "worker-1"))
		headCtx, cancelHead := context.WithCancel(context.Background())
		headRes, _, err := g.admit(headCtx)
		if err != nil {
			t.Fatal(err)
		}
		tailRes, _, err := g.admit(context.Background())
		if err != nil {
			t.Fatal(err)
		}
		defer g.release(tailRes)

		file, err := os.CreateTemp(g.spoolDir, "head-")
		if err != nil {
			t.Fatal(err)
		}
		defer file.Close()
		_ = os.Remove(file.Name())

		// Pump removes the expired head while its body.Read is still delivering a chunk.
		firstChunk := true
		body := &UploadBody{
			body: &hookReadCloser{read: func(p []byte) (int, error) {
				if firstChunk {
					firstChunk = false
					return copy(p, "abc"), nil
				}
				cancelHead()
				// Trigger pumpLocked via cancel->serving while head is mid-read.
				change(t, g, "cancel", controlBody("release-1", "worker-1"))
				return copy(p, "defg"), nil
			}},
			controller: http.NewResponseController(httptest.NewRecorder()),
			deadline:   time.Now().Add(testTimeout),
			timeoutErr: errUploadTimeout,
		}
		// Charge tailRes 10 bytes so any double subtraction underflows visibly.
		g.mu.Lock()
		tailRes.bytes = 10
		g.queuedBytes += 10
		g.storedBytes += 10
		g.mu.Unlock()

		if err := g.spool(headRes, file, body); !errors.Is(err, context.Canceled) {
			t.Fatalf("expected cancellation after pumped read, got %v", err)
		}
		s := g.snapshot()
		if s.Queued != 1 || s.QueuedBytes != 10 || s.StoredBytes != 17 {
			t.Fatalf("mid-spool evicted head accounting mismatch: %+v", s)
		}
		g.release(headRes)
		s = g.snapshot()
		if s.Queued != 1 || s.QueuedBytes != 10 || s.StoredBytes != 10 {
			t.Fatalf("post-release accounting drifted (double subtraction?): %+v", s)
		}
	})
}

type hookReadCloser struct {
	read func([]byte) (int, error)
}

func (h *hookReadCloser) Read(p []byte) (int, error) { return h.read(p) }
func (h *hookReadCloser) Close() error               { return nil }

type deadlineSpyWriter struct {
	header     http.Header
	deadlines  []time.Time
	setErr     error
	writeErr   error
	flushErr   error
	wroteCode  int
	writeCalls int
	flushCalls int
}

func (w *deadlineSpyWriter) Header() http.Header {
	if w.header == nil {
		w.header = make(http.Header)
	}
	return w.header
}
func (w *deadlineSpyWriter) WriteHeader(code int) { w.wroteCode = code }
func (w *deadlineSpyWriter) Write(p []byte) (int, error) {
	w.writeCalls++
	if w.writeErr != nil {
		return 0, w.writeErr
	}
	return len(p), nil
}
func (w *deadlineSpyWriter) FlushError() error {
	w.flushCalls++
	return w.flushErr
}
func (w *deadlineSpyWriter) SetWriteDeadline(d time.Time) error {
	w.deadlines = append(w.deadlines, d)
	return w.setErr
}

func TestFilteredResponseWriterDeadlineBracket(t *testing.T) {
	newWriter := func(spy *deadlineSpyWriter) (*filteredResponseWriter, context.Context) {
		ctx, cancel := context.WithCancelCause(context.Background())
		return &filteredResponseWriter{
			ResponseWriter: spy,
			controller:     http.NewResponseController(spy),
			timeout:        50 * time.Millisecond,
			cancel:         cancel,
		}, ctx
	}
	checkBracket := func(t *testing.T, spy *deadlineSpyWriter, wantOps int) {
		t.Helper()
		if len(spy.deadlines) != wantOps*2 {
			t.Fatalf("deadline transitions=%d want %d", len(spy.deadlines), wantOps*2)
		}
		for i := 0; i < len(spy.deadlines); i += 2 {
			if spy.deadlines[i].IsZero() || !spy.deadlines[i+1].IsZero() {
				t.Fatalf("pair %d not armed then cleared: %v -> %v", i/2, spy.deadlines[i], spy.deadlines[i+1])
			}
		}
	}

	t.Run("arms-and-clears-header-write-flush", func(t *testing.T) {
		spy := &deadlineSpyWriter{}
		fw, ctx := newWriter(spy)
		fw.Header().Set("X-Internal-Secret", "drop")
		fw.Header().Set("Connection", "close")
		fw.WriteHeader(http.StatusOK)
		if spy.wroteCode != http.StatusOK || fw.Header().Get("X-Internal-Secret") != "" || fw.Header().Get("Connection") != "close" {
			t.Fatalf("final header filtering failed: code=%d headers=%v", spy.wroteCode, fw.Header())
		}
		if n, err := fw.Write([]byte("ok")); err != nil || n != 2 {
			t.Fatalf("Write=%d,%v", n, err)
		}
		if err := fw.FlushError(); err != nil {
			t.Fatalf("FlushError=%v", err)
		}
		if ctx.Err() != nil {
			t.Fatalf("unexpected cancel: %v", context.Cause(ctx))
		}
		checkBracket(t, spy, 3)
	})

	t.Run("arm-error-cancels-and-skips-op", func(t *testing.T) {
		armErr := errors.New("deadline_unsupported")
		spy := &deadlineSpyWriter{setErr: armErr}
		fw, ctx := newWriter(spy)
		fw.WriteHeader(http.StatusOK)
		if spy.wroteCode != 0 {
			t.Fatalf("WriteHeader ran despite arm failure: %d", spy.wroteCode)
		}
		if _, err := fw.Write([]byte("x")); !errors.Is(err, armErr) || spy.writeCalls != 0 {
			t.Fatalf("Write did not short-circuit: err=%v calls=%d", err, spy.writeCalls)
		}
		if err := fw.FlushError(); !errors.Is(err, armErr) || spy.flushCalls != 0 {
			t.Fatalf("FlushError did not short-circuit: err=%v calls=%d", err, spy.flushCalls)
		}
		if !errors.Is(context.Cause(ctx), armErr) {
			t.Fatalf("expected arm error cancel cause, got %v", context.Cause(ctx))
		}
	})

	t.Run("write-and-flush-errors-clear-and-cancel", func(t *testing.T) {
		writeErr := errors.New("broken_pipe")
		spyW := &deadlineSpyWriter{writeErr: writeErr}
		fwW, ctxW := newWriter(spyW)
		if _, err := fwW.Write([]byte("x")); !errors.Is(err, writeErr) {
			t.Fatalf("Write error=%v", err)
		}
		if !errors.Is(context.Cause(ctxW), writeErr) {
			t.Fatalf("Write error did not cancel: %v", context.Cause(ctxW))
		}
		checkBracket(t, spyW, 1)

		flushErr := errors.New("flush_timeout")
		spyF := &deadlineSpyWriter{flushErr: flushErr}
		fwF, ctxF := newWriter(spyF)
		fwF.Flush()
		if !errors.Is(context.Cause(ctxF), flushErr) {
			t.Fatalf("Flush error did not cancel: %v", context.Cause(ctxF))
		}
		checkBracket(t, spyF, 1)
	})
}
