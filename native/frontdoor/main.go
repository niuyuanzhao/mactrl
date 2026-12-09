// Frontdoor keeps a stable HTTP listener across worker handoffs. It forwards
// HTTP and controls admission; routing, retries and protocol conversion stay in
// the worker.
package main

import (
	"container/list"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/http/httputil"
	"net/url"
	"os"
	"os/signal"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	serving        = "serving"
	holding        = "holding"
	switching      = "switching"
	phaseUpload    = "upload"
	phaseQueue     = "queue"
	healthPath     = "/health"
	expectedHeader = "X-UCP-Expected-Worker"
)

var (
	errQueueFull      = errors.New("queue_full")
	errQueueBytes     = errors.New("queue_bytes_limit")
	errBodyLimit      = errors.New("request_body_limit")
	errUploadTimeout  = errors.New("request_upload_expired")
	errUploadAborted  = errors.New("request_upload_aborted")
	errUploadDeadline = errors.New("upload_deadline_unavailable")
	errQueueStorage   = errors.New("queue_storage_unavailable")
)

// Paths reserved for worker-private control and callbacks never leave the frontdoor.
var blockedPrefixes = []string{"/internal-anthropic-shim", "/internal/", "/__lifecycle", "/__drain",
	"/__frontdoor", "/__control", "/control"}

type config struct {
	listen, controlSocket, spoolDir, target, generation string
	maxActive, maxQueued, retryAfterSec                 int
	maxQueuedBytes, maxBodyBytes                        int64
	queueTimeout, uploadTimeout, dialTimeout            time.Duration
	ResponseHeaderTimeout, WriteChunkTimeout            time.Duration
}

type worker struct {
	target     *url.URL
	generation string
}

type reservation struct {
	ctx    context.Context
	entry  *list.Element
	grant  chan worker
	ready  bool
	active bool
	bytes  int64
}

type status struct {
	Version     int    `json:"version"`
	InstanceID  string `json:"instance_id"`
	State       string `json:"state"`
	Owner       string `json:"owner"`
	WorkerBoot  string `json:"worker_boot"`
	Target      string `json:"target"`
	Active      int    `json:"active"`
	Queued      int    `json:"queued"`
	QueuedBytes int64  `json:"queued_bytes"`
	StoredBytes int64  `json:"stored_bytes"`
}

// Gate owns admission, queue storage reservations and the worker handoff.
type Gate struct {
	mu          sync.Mutex
	id          string
	state       string
	owner       string
	revision    uint64 // Advances on every control mutation; fences a resumed activation.
	current     worker
	active      int
	queue       list.List
	storedBytes int64 // Includes spooled bodies still in use after admission.
	cfg         config
	spoolDir    string
	transport   *http.Transport
	proxy       *httputil.ReverseProxy
	probe       *http.Client
}

type exchangeKey struct{}

type exchange struct {
	worker  worker
	upload  *UploadBody
	written <-chan error
}

func instanceID() string {
	var value [16]byte
	if _, err := rand.Read(value[:]); err != nil {
		panic("random_source_unavailable")
	}
	return hex.EncodeToString(value[:])
}

func newGate(c config) (*Gate, error) {
	if c.maxActive <= 0 || c.maxQueued <= 0 || c.maxQueuedBytes <= 0 || c.maxBodyBytes <= 0 ||
		c.queueTimeout <= 0 || c.uploadTimeout <= 0 || c.dialTimeout <= 0 || c.retryAfterSec <= 0 ||
		c.ResponseHeaderTimeout < 0 || c.WriteChunkTimeout <= 0 || !filepath.IsAbs(c.controlSocket) {
		return nil, errors.New("invalid frontdoor limits or control socket path")
	}
	target, err := parseTarget(c.target)
	if err != nil {
		return nil, err
	}
	if c.generation != "" && !validID(c.generation) {
		return nil, errors.New("invalid initial worker generation")
	}
	if err := privateDirectory(filepath.Dir(c.controlSocket)); err != nil {
		return nil, err
	}
	spoolDir := c.spoolDir
	if spoolDir == "" {
		spoolDir = filepath.Join(filepath.Dir(c.controlSocket), "queue")
	}
	if !filepath.IsAbs(spoolDir) {
		return nil, errors.New("spool directory must be absolute")
	}
	if err := privateDirectory(spoolDir); err != nil {
		return nil, err
	}
	g := &Gate{id: instanceID(), cfg: c, spoolDir: spoolDir, state: serving, current: worker{target, c.generation}}
	if c.generation == "" {
		g.state = holding // A fresh frontdoor never guesses that a worker generation is ready.
	}
	g.transport = &http.Transport{
		DialContext:         (&net.Dialer{Timeout: c.dialTimeout, KeepAlive: 30 * time.Second}).DialContext,
		TLSHandshakeTimeout: c.dialTimeout,
		// Zero disables the header wait: a generation may take minutes before its first byte.
		ResponseHeaderTimeout: c.ResponseHeaderTimeout,
		// No pooled worker connections: Go retries only on reused connections, and a
		// new worker address must not be masked by a pooled one. Active streams are unaffected.
		DisableKeepAlives:  true,
		DisableCompression: true,
	}
	g.probe = &http.Client{
		Transport: g.transport,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
		Timeout: 3 * time.Second,
	}
	g.proxy = &httputil.ReverseProxy{
		Transport:     g.transport,
		FlushInterval: -1,
		ErrorLog:      log.New(io.Discard, "", 0),
		Rewrite: func(p *httputil.ProxyRequest) {
			x := p.In.Context().Value(exchangeKey{}).(exchange)
			p.SetURL(x.worker.target)
			// Rewrite runs after ReverseProxy's hop-header cleanup. This ingress
			// relays HTTP streams, not protocol upgrades or request trailers.
			p.Out.Header.Del("Connection")
			p.Out.Header.Del("Upgrade")
			p.Out.Header.Del("Te")
			p.Out.Header.Del("Expect") // net/http handles Continue on the inbound socket.
			p.Out.Trailer = nil
			stripRequestControlHeaders(p.Out.Header)
			p.SetXForwarded()
			p.Out.Header.Set(expectedHeader, x.worker.generation)
		},
		ModifyResponse: func(r *http.Response) error {
			if r.StatusCode == http.StatusSwitchingProtocols {
				return errors.New("unexpected upstream upgrade")
			}
			stripInternalHeaders(r.Header)
			ctx := r.Request.Context()
			x := ctx.Value(exchangeKey{}).(exchange)
			if x.upload != nil {
				state, err := x.upload.result()
				if state != uploadDone {
					r.Close = true
					// ReverseProxy copies headers, not Response.Close, to the client.
					r.Header.Set("Connection", "close")
				}
				if state == uploadFailed {
					return err
				}
			}
			// An early success must not outrun validation or completion of the write
			// to the worker. The upload timer also bounds this wait.
			if x.written != nil && r.StatusCode >= 200 && r.StatusCode < 300 {
				select {
				case err := <-x.written:
					if err != nil {
						return err
					}
				case <-ctx.Done():
					return context.Cause(ctx)
				}
				if err := context.Cause(ctx); err != nil {
					return err
				}
			}
			if r.Trailer != nil {
				stripUnforwardableHeaders(r.Trailer)
			}
			r.Body = &filteredResponseBody{ReadCloser: r.Body, response: r}
			return nil
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, _ error) {
			x := r.Context().Value(exchangeKey{}).(exchange)
			if x.upload != nil {
				// Join the body reader before classifying a transport failure.
				_ = x.upload.Close()
				if state, err := x.upload.result(); state == uploadFailed {
					if !errors.Is(err, errUploadAborted) {
						WritePhaseError(w, phaseUpload, err, c.retryAfterSec)
						return
					}
					rejectUnreadBody(w)
				}
			}
			if errors.Is(context.Cause(r.Context()), errUploadTimeout) {
				WritePhaseError(w, phaseUpload, errUploadTimeout, c.retryAfterSec)
				return
			}
			writeError(w, http.StatusBadGateway, "upstream_unavailable")
		},
	}
	return g, nil
}

func parseTarget(raw string) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" ||
		u.User != nil || u.ForceQuery || u.RawQuery != "" || u.Fragment != "" || strings.Contains(raw, "#") ||
		(u.EscapedPath() != "" && u.EscapedPath() != "/") {
		return nil, errors.New("target must be an HTTP origin without credentials")
	}
	return u, nil
}

func validID(id string) bool {
	if len(id) == 0 || len(id) > 128 {
		return false
	}
	for _, c := range id {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || strings.ContainsRune("_.:-", c)) {
			return false
		}
	}
	return true
}

func stripInternalHeaders(h http.Header) {
	for name := range h {
		lower := strings.ToLower(name)
		if strings.HasPrefix(lower, "x-frontdoor-") || strings.HasPrefix(lower, "x-internal-") {
			delete(h, name)
		}
	}
}

// Clients may not choose a worker generation or other control metadata.
func stripRequestControlHeaders(h http.Header) {
	stripInternalHeaders(h)
	for name := range h {
		if strings.HasPrefix(strings.ToLower(name), "x-ucp-") {
			delete(h, name)
		}
	}
}

// Informational responses and trailers bypass ReverseProxy's final-header cleanup.
func stripUnforwardableHeaders(h http.Header) {
	stripInternalHeaders(h)
	for _, value := range h.Values("Connection") {
		for _, name := range strings.Split(value, ",") {
			h.Del(strings.TrimSpace(name))
		}
	}
	for _, name := range [...]string{"Connection", "Proxy-Connection", "Keep-Alive", "Proxy-Authenticate",
		"Proxy-Authorization", "Te", "Trailer", "Transfer-Encoding", "Upgrade"} {
		h.Del(name)
	}
}

type filteredResponseBody struct {
	io.ReadCloser
	response *http.Response
}

func (b *filteredResponseBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	if err == io.EOF {
		stripUnforwardableHeaders(b.response.Trailer)
	}
	return n, err
}

type filteredResponseWriter struct {
	http.ResponseWriter
	timeout time.Duration
	cancel  context.CancelCauseFunc
}

func (w *filteredResponseWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (w *filteredResponseWriter) armDeadline() error {
	err := http.NewResponseController(w.ResponseWriter).SetWriteDeadline(time.Now().Add(w.timeout))
	if err != nil {
		w.cancel(err)
	}
	return err
}

func (w *filteredResponseWriter) WriteHeader(code int) {
	if code < 200 {
		stripUnforwardableHeaders(w.Header())
	} else {
		// ReverseProxy already removed upstream hop-by-hop headers. A local
		// Connection: close and the rebuilt Trailer announcement must survive.
		stripInternalHeaders(w.Header())
	}
	if w.armDeadline() == nil {
		defer http.NewResponseController(w.ResponseWriter).SetWriteDeadline(time.Time{})
		w.ResponseWriter.WriteHeader(code)
	}
}

func (w *filteredResponseWriter) Write(p []byte) (int, error) {
	if err := w.armDeadline(); err != nil {
		return 0, err
	}
	defer http.NewResponseController(w.ResponseWriter).SetWriteDeadline(time.Time{})
	n, err := w.ResponseWriter.Write(p)
	if err != nil {
		w.cancel(err)
	}
	return n, err
}

func (w *filteredResponseWriter) Flush() { _ = w.FlushError() }

func (w *filteredResponseWriter) FlushError() error {
	if err := w.armDeadline(); err != nil {
		return err
	}
	controller := http.NewResponseController(w.ResponseWriter)
	defer controller.SetWriteDeadline(time.Time{})
	err := controller.Flush()
	if err != nil {
		// ReverseProxy ignores flush errors. Cancel its upstream read explicitly.
		w.cancel(err)
	}
	return err
}

func privatePath(raw string) bool {
	clean := path.Clean("/" + strings.TrimPrefix(raw, "/"))
	if clean == "/admin" || strings.HasPrefix(clean, "/admin/") {
		return true
	}
	for _, prefix := range blockedPrefixes {
		if strings.HasPrefix(clean, prefix) {
			return true
		}
	}
	return false
}

func (g *Gate) snapshotLocked() status {
	var queued int64
	for e := g.queue.Front(); e != nil; e = e.Next() {
		queued += e.Value.(*reservation).bytes
	}
	return status{Version: 1, InstanceID: g.id, State: g.state, Owner: g.owner, WorkerBoot: g.current.generation,
		Target: g.current.target.String(), Active: g.active, Queued: g.queue.Len(), QueuedBytes: queued,
		StoredBytes: g.storedBytes}
}

func (g *Gate) admit(ctx context.Context) (*reservation, worker, error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return nil, worker{}, err
	}
	r := &reservation{ctx: ctx}
	if g.state == serving && g.queue.Len() == 0 && g.active < g.cfg.maxActive {
		r.active = true
		g.active++
		return r, g.current, nil
	}
	if g.queue.Len() >= g.cfg.maxQueued {
		return nil, worker{}, errQueueFull
	}
	r.grant = make(chan worker, 1)
	r.entry = g.queue.PushBack(r)
	return r, worker{}, nil
}

func (g *Gate) pumpLocked() {
	for g.state == serving && g.active < g.cfg.maxActive && g.queue.Len() != 0 {
		e := g.queue.Front()
		r := e.Value.(*reservation)
		expired := r.ctx.Err() != nil
		if !expired && !r.ready {
			return // A ready follower cannot pass an uploading head.
		}
		g.queue.Remove(e)
		r.entry = nil
		if !expired {
			r.active = true
			g.active++
			r.grant <- g.current
		}
	}
}

func (g *Gate) release(r *reservation) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if r.entry != nil {
		g.queue.Remove(r.entry)
	}
	if r.active {
		g.active--
	}
	g.storedBytes -= r.bytes
	g.pumpLocked()
}

func (g *Gate) await(r *reservation) (worker, error) {
	g.mu.Lock()
	r.ready = true
	g.pumpLocked()
	g.mu.Unlock()
	select {
	case w := <-r.grant:
		return w, r.ctx.Err() // Cancellation may race a grant.
	case <-r.ctx.Done():
		return worker{}, r.ctx.Err()
	}
}

func (g *Gate) spool(r *reservation, file *os.File, body *UploadBody) error {
	buf := make([]byte, 32*1024)
	for {
		if err := r.ctx.Err(); err != nil {
			return err
		}
		n, err := body.Read(buf)
		if n != 0 {
			g.mu.Lock()
			if int64(n) > g.cfg.maxQueuedBytes-g.storedBytes {
				g.mu.Unlock()
				return errQueueBytes
			}
			r.bytes += int64(n)
			g.storedBytes += int64(n)
			g.mu.Unlock()
			if _, writeErr := file.Write(buf[:n]); writeErr != nil {
				return errQueueStorage
			}
		}
		if err == io.EOF {
			_, err = file.Seek(0, io.SeekStart)
			if err != nil {
				return errQueueStorage
			}
			return r.ctx.Err()
		}
		if err != nil {
			return err
		}
	}
}

type uploadState uint8

const (
	uploadPending uploadState = iota
	uploadDone
	uploadFailed
)

// UploadBody wraps net/http's body limiter with byte accounting and a read deadline.
// The transport can call Close concurrently with Read.
type UploadBody struct {
	body       io.ReadCloser
	controller *http.ResponseController
	deadline   time.Time
	timeoutErr error
	length     int64
	readMu     sync.Mutex
	mu         sync.Mutex
	readBytes  int64
	state      uploadState
	err        error
	closeOnce  sync.Once
	closeErr   error
}

func startUpload(w http.ResponseWriter, r *http.Request, max int64, deadline time.Time, timeoutErr error) (*UploadBody, error) {
	if r.Body == nil || r.Body == http.NoBody {
		return nil, nil
	}
	controller := http.NewResponseController(w)
	if err := controller.SetReadDeadline(deadline); err != nil {
		return nil, errUploadDeadline
	}
	// Transport reads on a separate goroutine. Only the handler writes errors.
	return &UploadBody{body: http.MaxBytesReader(nil, r.Body, max), controller: controller,
		deadline: deadline, timeoutErr: timeoutErr, length: r.ContentLength}, nil
}

// Read passes capped bytes through without allowing a failed read to complete the upload.
func (b *UploadBody) Read(p []byte) (int, error) {
	b.readMu.Lock()
	defer b.readMu.Unlock()
	b.mu.Lock()
	if b.state != uploadPending {
		err := b.err
		b.mu.Unlock()
		if err != nil {
			return 0, err
		}
		return 0, io.EOF
	}
	b.mu.Unlock()

	n, err := b.body.Read(p)
	b.mu.Lock()
	defer b.mu.Unlock()
	b.readBytes += int64(n)
	if b.state == uploadPending {
		var timeout net.Error
		switch {
		case errors.As(err, &timeout) && timeout.Timeout(), !time.Now().Before(b.deadline):
			err = b.timeoutErr
		case err == io.EOF && b.length > b.readBytes:
			err = io.ErrUnexpectedEOF
		}
		if err != nil && err != io.EOF {
			b.err = err
			b.state = uploadFailed
			_ = b.controller.SetReadDeadline(time.Now())
		} else if err == io.EOF || b.length > 0 && b.readBytes == b.length {
			b.state = uploadDone
			_ = b.controller.SetReadDeadline(time.Time{})
		}
	}
	if b.err != nil {
		return 0, b.err
	}
	return n, err
}

// Close unblocks and joins an in-flight read before closing the underlying body.
func (b *UploadBody) Close() error {
	b.closeOnce.Do(func() {
		b.mu.Lock()
		if b.state == uploadPending {
			b.state = uploadFailed
			b.err = errUploadAborted
			if !time.Now().Before(b.deadline) {
				b.err = b.timeoutErr
			}
			_ = b.controller.SetReadDeadline(time.Now())
		}
		done := b.state == uploadDone
		b.mu.Unlock()
		b.readMu.Lock()
		defer b.readMu.Unlock()
		// net/http owns the underlying request body. Closing it here on failure
		// would let it drain bytes that never passed through the limiter.
		if done {
			b.closeErr = b.body.Close()
		}
	})
	return b.closeErr
}

func (b *UploadBody) result() (uploadState, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.state, b.err
}

func rejectUnreadBody(w http.ResponseWriter) {
	w.Header().Set("Connection", "close")
	_ = http.NewResponseController(w).SetReadDeadline(time.Now())
}

// WritePhaseError renders a safe upload or queue error without exposing raw error text.
func WritePhaseError(w http.ResponseWriter, phase string, err error, retryAfterSec int) {
	code, message := http.StatusBadRequest, "request_upload_failed"
	if phase == phaseUpload {
		rejectUnreadBody(w)
	}
	var tooLarge *http.MaxBytesError
	var timeout net.Error
	retry := false
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		code, message = http.StatusGatewayTimeout, "update_queue_wait_expired"
	case errors.Is(err, errBodyLimit), errors.As(err, &tooLarge):
		code, message = http.StatusRequestEntityTooLarge, "request_body_limit"
	case errors.Is(err, errQueueBytes):
		code, message, retry = http.StatusServiceUnavailable, "queue_bytes_limit", true
	case phase == phaseQueue && errors.Is(err, errQueueFull):
		code, message, retry = http.StatusServiceUnavailable, "queue_full", true
	case phase == phaseUpload && (errors.Is(err, errUploadTimeout) || errors.As(err, &timeout) && timeout.Timeout()):
		code, message = http.StatusRequestTimeout, "request_upload_expired"
	case phase == phaseUpload && errors.Is(err, errUploadDeadline):
		code, message = http.StatusServiceUnavailable, "upload_deadline_unavailable"
	case phase == phaseUpload && errors.Is(err, errQueueStorage):
		code, message = http.StatusServiceUnavailable, "queue_storage_unavailable"
	}
	if retry && retryAfterSec > 0 {
		w.Header().Set("Retry-After", strconv.Itoa(retryAfterSec))
	}
	writeError(w, code, message)
}

func writeError(w http.ResponseWriter, code int, message string) {
	writeJSON(w, code, map[string]any{
		"type": "error", "error": map[string]string{"type": "frontdoor_error", "message": message},
	})
}

func writeJSON(w http.ResponseWriter, code int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(value)
}

// ServeHTTP admits and proxies public traffic in arrival order; reserved private paths answer 404.
func (g *Gate) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	ctx, cancelExchange := context.WithCancelCause(r.Context())
	defer cancelExchange(nil)
	filtered := &filteredResponseWriter{ResponseWriter: w, timeout: g.cfg.WriteChunkTimeout, cancel: cancelExchange}
	defer filtered.armDeadline() // Bound net/http's final flush after the handler returns.
	w = filtered
	if privatePath(r.URL.Path) {
		rejectUnreadBody(w)
		writeError(w, http.StatusNotFound, "not_found")
		return
	}
	if r.ContentLength > g.cfg.maxBodyBytes {
		WritePhaseError(w, phaseUpload, errBodyLimit, g.cfg.retryAfterSec)
		return
	}
	queueCtx, cancel := context.WithTimeout(r.Context(), g.cfg.queueTimeout)
	defer cancel()
	reservation, selected, err := g.admit(queueCtx)
	if err != nil {
		if r.Body != nil && r.Body != http.NoBody {
			rejectUnreadBody(w)
		}
		WritePhaseError(w, phaseQueue, err, g.cfg.retryAfterSec)
		return
	}
	defer g.release(reservation)

	deadline := time.Now().Add(g.cfg.uploadTimeout)
	timeoutErr := errUploadTimeout
	if reservation.grant == nil {
		cancel() // The queue timeout cannot cancel an admitted stream.
	} else if queueDeadline, _ := queueCtx.Deadline(); !deadline.Before(queueDeadline) {
		deadline, timeoutErr = queueDeadline, context.DeadlineExceeded
	}
	body, err := startUpload(w, r, g.cfg.maxBodyBytes, deadline, timeoutErr)
	if err != nil {
		WritePhaseError(w, phaseUpload, err, g.cfg.retryAfterSec)
		return
	}
	var forwardedBody io.ReadCloser = http.NoBody
	length := r.ContentLength
	if body != nil {
		defer body.Close()
		forwardedBody = body
	}
	if reservation.grant != nil {
		length = 0
		if body != nil {
			file, err := os.CreateTemp(g.spoolDir, "request-")
			if err != nil {
				WritePhaseError(w, phaseUpload, errQueueStorage, g.cfg.retryAfterSec)
				return
			}
			defer file.Close()
			// Keep only the descriptor, even if the frontdoor exits unexpectedly.
			if err := os.Remove(file.Name()); err != nil {
				WritePhaseError(w, phaseUpload, errQueueStorage, g.cfg.retryAfterSec)
				return
			}
			if err := g.spool(reservation, file, body); err != nil {
				WritePhaseError(w, phaseUpload, err, g.cfg.retryAfterSec)
				return
			}
			_ = body.Close()
			body = nil
			forwardedBody = http.NoBody
			length = reservation.bytes
			if length != 0 {
				forwardedBody = file
			}
		}
		selected, err = g.await(reservation)
		if err != nil {
			WritePhaseError(w, phaseQueue, err, g.cfg.retryAfterSec)
			return
		}
		cancel()
	}
	x := exchange{worker: selected, upload: body}
	if forwardedBody != http.NoBody {
		if body != nil {
			// Give Transport a way to interrupt a read on cancellation as well
			// as a write on its upstream socket.
			stopClose := context.AfterFunc(ctx, func() { _ = x.upload.Close() })
			defer stopClose()
		} else {
			deadline = time.Now().Add(g.cfg.uploadTimeout) // Queued body is already spooled.
		}
		written := make(chan error, 1)
		x.written = written
		timer := time.AfterFunc(time.Until(deadline), func() { cancelExchange(errUploadTimeout) })
		defer timer.Stop()
		ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{WroteRequest: func(info httptrace.WroteRequestInfo) {
			if info.Err == nil {
				timer.Stop()
			}
			written <- info.Err
		}})
	}
	request := r.WithContext(context.WithValue(ctx, exchangeKey{}, x))
	request.Body = forwardedBody
	request.ContentLength = length
	request.TransferEncoding = nil
	request.GetBody = nil
	g.proxy.ServeHTTP(w, request)
}

type command struct {
	Owner      string `json:"owner"`
	Instance   string `json:"instance_id,omitempty"`
	WorkerBoot string `json:"worker_boot,omitempty"`
	Target     string `json:"target,omitempty"`
}

// verifyWorker probes the staged worker's health with the generation fence it will receive.
func (g *Gate) verifyWorker(ctx context.Context, staged worker) bool {
	u := *staged.target
	u.Path, u.RawPath = healthPath, ""
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u.String(), nil)
	if err != nil {
		return false
	}
	req.Header.Set(expectedHeader, staged.generation)
	resp, err := g.probe.Do(req)
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return false
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4097))
	var health struct {
		Status           string `json:"status"`
		State            string `json:"state"`
		WorkerGeneration string `json:"worker_generation"`
	}
	return err == nil && len(body) <= 4096 && json.Unmarshal(body, &health) == nil &&
		health.Status == "ok" && health.State == serving && health.WorkerGeneration == staged.generation
}

// control applies one owner- and instance-fenced handoff action and returns the resulting status.
func (g *Gate) control(ctx context.Context, action string, c command) (status, int, string) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if action == "status" {
		return g.snapshotLocked(), http.StatusOK, ""
	}
	conflict := func() (status, int, string) {
		return g.snapshotLocked(), http.StatusConflict, "state_or_owner_conflict"
	}
	if !validID(c.Owner) || c.Instance != "" && c.Instance != g.id {
		return conflict()
	}
	if action != "activate" && c.WorkerBoot != "" && c.WorkerBoot != g.current.generation {
		return conflict()
	}
	if action != "activate" && c.Target != "" {
		return g.snapshotLocked(), http.StatusBadRequest, "invalid_control_request"
	}
	switch action {
	case "hold":
		if g.state == switching || g.owner != "" && g.owner != c.Owner {
			return conflict()
		}
		g.state, g.owner = holding, c.Owner
	case "switching":
		if (g.state != holding && g.state != switching) || g.owner != c.Owner || g.active != 0 {
			return conflict()
		}
		g.state = switching
	case "activate":
		if g.state != switching || g.owner != c.Owner || g.active != 0 {
			return conflict()
		}
		target, err := parseTarget(c.Target)
		if err != nil || !validID(c.WorkerBoot) {
			return g.snapshotLocked(), http.StatusBadRequest, "invalid_control_request"
		}
		staged, revision := worker{target, c.WorkerBoot}, g.revision
		g.mu.Unlock()
		verified := g.verifyWorker(ctx, staged)
		g.mu.Lock()
		if g.revision != revision || g.state != switching || g.owner != c.Owner || g.active != 0 {
			return conflict()
		}
		if !verified || ctx.Err() != nil {
			return g.snapshotLocked(), http.StatusServiceUnavailable, "worker_generation_unverified"
		}
		g.transport.CloseIdleConnections()
		g.current = staged
		g.state, g.owner = serving, ""
	case "cancel":
		if g.state != holding || g.owner != c.Owner || g.current.generation == "" {
			return conflict()
		}
		g.state, g.owner = serving, ""
	default:
		return g.snapshotLocked(), http.StatusBadRequest, "invalid_control_request"
	}
	g.revision++
	g.pumpLocked()
	return g.snapshotLocked(), http.StatusOK, ""
}

// ControlHTTP serves the private Unix listener: GET /status and POST /hold, /switching, /activate, /cancel.
func (g *Gate) ControlHTTP(w http.ResponseWriter, r *http.Request) {
	action := strings.TrimPrefix(r.URL.Path, "/")
	method := http.MethodPost
	switch action {
	case "status":
		method = http.MethodGet
	case "hold", "switching", "activate", "cancel":
	default:
		writeJSON(w, http.StatusNotFound, map[string]any{"error": "not_found", "status": g.snapshot()})
		return
	}
	if r.Method != method {
		w.Header().Set("Allow", method)
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method_not_allowed", "status": g.snapshot()})
		return
	}
	var c command
	if action != "status" {
		decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096))
		decoder.DisallowUnknownFields()
		var extra json.RawMessage
		if decoder.Decode(&c) != nil || decoder.Decode(&extra) != io.EOF {
			writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid_control_request", "status": g.snapshot()})
			return
		}
	}
	s, code, message := g.control(r.Context(), action, c)
	if code != http.StatusOK {
		writeJSON(w, code, map[string]any{"error": message, "status": s})
		return
	}
	writeJSON(w, code, s)
}

func (g *Gate) snapshot() status {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.snapshotLocked()
}

func privateDirectory(dir string) error {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	info, err := os.Lstat(dir)
	if err != nil {
		return err
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok || !info.IsDir() || info.Mode().Perm() != 0700 || stat.Uid != uint32(os.Geteuid()) {
		return errors.New("control and spool directories must be owned by the server with mode 0700")
	}
	return nil
}

type lockedControlListener struct {
	*net.UnixListener
	lock *os.File
	once sync.Once
	err  error
}

func (l *lockedControlListener) Close() error {
	l.once.Do(func() {
		// UnixListener removes the socket before the companion lock is released.
		l.err = errors.Join(l.UnixListener.Close(), l.lock.Close())
	})
	return l.err
}

// controlListener is called during startup, before serving either listener.
func controlListener(socket string) (*lockedControlListener, error) {
	if err := privateDirectory(filepath.Dir(socket)); err != nil {
		return nil, err
	}
	fd, err := syscall.Open(socket+".lock", syscall.O_RDWR|syscall.O_CREAT|syscall.O_CLOEXEC|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return nil, err
	}
	lock := os.NewFile(uintptr(fd), socket+".lock")
	keepLock := false
	defer func() {
		if !keepLock {
			_ = lock.Close()
		}
	}()
	info, err := lock.Stat()
	if err != nil {
		return nil, err
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok || !info.Mode().IsRegular() || info.Mode().Perm() != 0600 || stat.Uid != uint32(os.Geteuid()) || stat.Nlink != 1 {
		return nil, errors.New("control socket lock must be an owner-only regular file")
	}
	if err := syscall.Flock(fd, syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return nil, err
	}
	if info, err := os.Lstat(socket); err == nil {
		if info.Mode()&os.ModeSocket == 0 {
			return nil, errors.New("control socket path is not a socket")
		}
		if err := os.Remove(socket); err != nil {
			return nil, err
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	previousMask := syscall.Umask(0o177)
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: socket, Net: "unix"})
	syscall.Umask(previousMask)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(socket, 0600); err != nil {
		_ = listener.Close()
		return nil, err
	}
	keepLock = true
	return &lockedControlListener{UnixListener: listener, lock: lock}, nil
}

// serve runs until a signal; shutdown stops accepting and lets admitted and queued requests finish.
func serve(ctx context.Context, c config) error {
	g, err := newGate(c)
	if err != nil {
		return err
	}
	control, err := controlListener(c.controlSocket)
	if err != nil {
		return err
	}
	defer control.Close()
	public, err := net.Listen("tcp", c.listen)
	if err != nil {
		return err
	}
	defer public.Close()
	safeLog := log.New(io.Discard, "", 0)
	front := &http.Server{Handler: g, ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout: 90 * time.Second, MaxHeaderBytes: 1 << 20, ErrorLog: safeLog}
	admin := &http.Server{Handler: http.HandlerFunc(g.ControlHTTP), ReadTimeout: 5 * time.Second,
		WriteTimeout: 10 * time.Second, IdleTimeout: 5 * time.Second, MaxHeaderBytes: 8192, ErrorLog: safeLog}
	results := make(chan error, 2)
	go func() { results <- front.Serve(public) }()
	go func() { results <- admin.Serve(control) }()
	defer front.Close()
	defer admin.Close()
	select {
	case err := <-results:
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return err
	case <-ctx.Done():
		// No forced deadline: graceful maintenance must not cut accepted streams.
		return errors.Join(front.Shutdown(context.Background()), admin.Shutdown(context.Background()))
	}
}

type envSetting struct {
	name, fallback string
	allowZero      bool
	seconds        bool
}

func envInt(getenv func(string) string, s envSetting) (int64, error) {
	raw := getenv(s.name)
	if raw == "" {
		raw = s.fallback
	}
	n, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || n < 0 || (n == 0 && !s.allowZero) || n > 1<<40 || (s.seconds && n > 86400) {
		return 0, fmt.Errorf("invalid_config:%s", s.name)
	}
	return n, nil
}

func envString(getenv func(string) string, name, fallback string) string {
	if value := getenv(name); value != "" {
		return value
	}
	return fallback
}

// loadConfig reads UCP_FRONT_* environment defaults, then lets command-line flags override them.
func loadConfig(args []string, getenv func(string) string) (config, error) {
	c := config{
		listen:        envString(getenv, "UCP_FRONT_LISTEN", ":9223"),
		controlSocket: envString(getenv, "UCP_FRONT_CONTROL_SOCKET", "/run/ucp-frontdoor/control.sock"),
		spoolDir:      getenv("UCP_FRONT_SPOOL_DIR"),
		target:        envString(getenv, "UCP_FRONT_TARGET", "http://gateway:9223"),
		generation:    getenv("UCP_FRONT_WORKER_BOOT"),
	}
	ints := []struct {
		setting envSetting
		set     func(int64)
	}{
		{envSetting{"UCP_FRONT_MAX_QUEUE", "32", false, false}, func(n int64) { c.maxQueued = int(n) }},
		{envSetting{"UCP_FRONT_MAX_ACTIVE", "64", false, false}, func(n int64) { c.maxActive = int(n) }},
		{envSetting{"UCP_FRONT_MAX_BODY_BYTES", "67108864", false, false}, func(n int64) { c.maxBodyBytes = n }},
		{envSetting{"UCP_FRONT_MAX_QUEUE_BYTES", "268435456", false, false}, func(n int64) { c.maxQueuedBytes = n }},
		{envSetting{"UCP_FRONT_QUEUE_WAIT_SECONDS", "300", false, true}, func(n int64) { c.queueTimeout = time.Duration(n) * time.Second }},
		{envSetting{"UCP_FRONT_UPLOAD_SECONDS", "120", false, true}, func(n int64) { c.uploadTimeout = time.Duration(n) * time.Second }},
		{envSetting{"UCP_FRONT_CONNECT_SECONDS", "30", false, true}, func(n int64) { c.dialTimeout = time.Duration(n) * time.Second }},
		{envSetting{"UCP_FRONT_RETRY_AFTER_SECONDS", "5", false, true}, func(n int64) { c.retryAfterSec = int(n) }},
		{envSetting{"UCP_FRONT_RESPONSE_HEADER_SECONDS", "0", true, true}, func(n int64) { c.ResponseHeaderTimeout = time.Duration(n) * time.Second }},
		{envSetting{"UCP_FRONT_WRITE_SECONDS", "30", false, true}, func(n int64) { c.WriteChunkTimeout = time.Duration(n) * time.Second }},
	}
	for _, field := range ints {
		n, err := envInt(getenv, field.setting)
		if err != nil {
			return c, err
		}
		field.set(n)
	}
	fs := flag.NewFlagSet("frontdoor serve", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	fs.StringVar(&c.listen, "listen", c.listen, "public listen address")
	fs.StringVar(&c.controlSocket, "control-socket", c.controlSocket, "absolute path in an owner-only control directory")
	fs.StringVar(&c.spoolDir, "spool-dir", c.spoolDir, "owner-only directory for queued request bodies")
	fs.StringVar(&c.target, "target", c.target, "initial worker HTTP origin")
	for _, name := range []string{"worker-boot", "worker-generation"} {
		fs.StringVar(&c.generation, name, c.generation, "verified initial worker generation; empty starts in hold")
	}
	fs.IntVar(&c.maxActive, "max-active", c.maxActive, "maximum active requests")
	for _, name := range []string{"max-queued", "max-queue"} {
		fs.IntVar(&c.maxQueued, name, c.maxQueued, "maximum waiting requests")
	}
	fs.IntVar(&c.retryAfterSec, "retry-after-seconds", c.retryAfterSec, "retry delay for queue saturation")
	fs.Int64Var(&c.maxBodyBytes, "max-body-bytes", c.maxBodyBytes, "maximum bytes per upload")
	fs.Int64Var(&c.maxQueuedBytes, "max-queued-bytes", c.maxQueuedBytes, "maximum bytes retained in the queue spool")
	fs.DurationVar(&c.queueTimeout, "queue-timeout", c.queueTimeout, "maximum time to upload and wait for admission")
	fs.DurationVar(&c.uploadTimeout, "upload-timeout", c.uploadTimeout, "maximum upload duration")
	fs.DurationVar(&c.dialTimeout, "connect-timeout", c.dialTimeout, "worker connect and TLS handshake timeout")
	fs.DurationVar(&c.ResponseHeaderTimeout, "response-header-timeout", c.ResponseHeaderTimeout, "maximum wait for worker response headers; 0 disables")
	fs.DurationVar(&c.WriteChunkTimeout, "write-chunk-timeout", c.WriteChunkTimeout, "maximum time per downstream response write or flush")
	if err := fs.Parse(args); err != nil || fs.NArg() != 0 {
		return c, errors.New("invalid_arguments")
	}
	return c, nil
}

// ctl is the private control client: ctl <status|hold|switching|activate|cancel> [flags].
func ctl(args []string, getenv func(string) string, stdout io.Writer) int {
	if len(args) == 0 {
		fmt.Fprintln(stdout, `{"error":"missing_action"}`)
		return 2
	}
	action := args[0]
	fs := flag.NewFlagSet("ctl", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	var c command
	var socket string
	fs.StringVar(&c.Owner, "owner", "", "")
	fs.StringVar(&c.Instance, "instance", "", "")
	fs.StringVar(&c.WorkerBoot, "worker-boot", "", "")
	fs.StringVar(&c.Target, "target", "", "")
	fs.StringVar(&socket, "socket", envString(getenv, "UCP_FRONT_CONTROL_SOCKET", "/run/ucp-frontdoor/control.sock"), "")
	if fs.Parse(args[1:]) != nil || fs.NArg() != 0 {
		fmt.Fprintln(stdout, `{"error":"invalid_arguments"}`)
		return 2
	}
	transport := &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", socket)
	}}
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport, Timeout: 10 * time.Second}
	if action != "status" && c.Instance == "" {
		// Bind an unbound mutation to the frontdoor instance observed right now.
		resp, err := client.Get("http://control/status")
		if err != nil {
			fmt.Fprintln(stdout, `{"error":"control_unavailable"}`)
			return 1
		}
		var s status
		err = json.NewDecoder(io.LimitReader(resp.Body, 65536)).Decode(&s)
		resp.Body.Close()
		if err != nil || resp.StatusCode != http.StatusOK {
			fmt.Fprintln(stdout, `{"error":"control_status_invalid"}`)
			return 1
		}
		c.Instance = s.InstanceID
	}
	method := http.MethodPost
	var body io.Reader
	if action == "status" {
		method = http.MethodGet
	} else {
		encoded, _ := json.Marshal(c)
		body = strings.NewReader(string(encoded))
	}
	req, err := http.NewRequest(method, "http://control/"+action, body)
	if err != nil {
		fmt.Fprintln(stdout, `{"error":"invalid_action"}`)
		return 2
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		fmt.Fprintln(stdout, `{"error":"control_unavailable"}`)
		return 1
	}
	defer resp.Body.Close()
	var output any
	if json.NewDecoder(io.LimitReader(resp.Body, 65536)).Decode(&output) != nil {
		fmt.Fprintln(stdout, `{"error":"invalid_control_response"}`)
		return 1
	}
	_ = json.NewEncoder(stdout).Encode(output)
	if resp.StatusCode != http.StatusOK {
		return 1
	}
	return 0
}

func run(args []string) int {
	if len(args) > 0 && args[0] == "ctl" {
		return ctl(args[1:], os.Getenv, os.Stdout)
	}
	if len(args) > 0 && args[0] == "serve" {
		args = args[1:]
	} else if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		fmt.Fprintln(os.Stderr, "frontdoor: invalid_command")
		return 2
	}
	c, err := loadConfig(args, os.Getenv)
	if err == nil {
		ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
		defer stop()
		err = serve(ctx, c)
	}
	if err != nil {
		fmt.Fprintf(os.Stderr, "frontdoor: startup_or_server_failed: %v\n", err)
		return 1
	}
	return 0
}

func main() {
	os.Exit(run(os.Args[1:]))
}
