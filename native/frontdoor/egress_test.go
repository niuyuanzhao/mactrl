package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func egressRoots(t *testing.T, dir string) (*x509.CertPool, *x509.Certificate) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(dir, "ca.pem"))
	if err != nil {
		t.Fatal(err)
	}
	block, rest := pem.Decode(data)
	if block == nil || block.Type != "CERTIFICATE" || len(rest) != 0 {
		t.Fatal("invalid CA PEM")
	}
	cert, err := x509.ParseCertificate(block.Bytes)
	if err != nil {
		t.Fatal(err)
	}
	roots := x509.NewCertPool()
	roots.AddCert(cert)
	return roots, cert
}

func TestEgressCA(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "egress")
	leaf, err := ensureEgressCA(dir)
	if err != nil {
		t.Fatal(err)
	}
	files, err := os.ReadDir(dir)
	if err != nil || len(files) != 3 {
		t.Fatalf("expected only three certificate files, got %v (%v)", files, err)
	}
	wantModes := map[string]os.FileMode{".": 0o700, "ca.pem": 0o644, "leaf.pem": 0o644, "leaf.key": 0o600}
	for name, mode := range wantModes {
		info, err := os.Stat(filepath.Join(dir, name))
		if err != nil || info.Mode().Perm() != mode {
			t.Fatalf("%s: want mode %o, got %v (%v)", name, mode, info, err)
		}
	}
	if _, err := os.Stat(filepath.Join(dir, "ca.key")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("CA signing key must never exist on disk: %v", err)
	}
	roots, ca := egressRoots(t, dir)
	if !ca.IsCA || !ca.BasicConstraintsValid || !ca.MaxPathLenZero || !ca.PermittedDNSDomainsCritical ||
		!reflect.DeepEqual(ca.PermittedDNSDomains, []string{"api.anthropic.com"}) ||
		ca.Subject.CommonName != "mactrl UCP Local Egress CA" || !reflect.DeepEqual(ca.Subject.Organization, []string{"mactrl"}) ||
		ca.KeyUsage != x509.KeyUsageCertSign|x509.KeyUsageCRLSign {
		t.Fatalf("unexpected CA constraints: %+v", ca)
	}
	cert, err := x509.ParseCertificate(leaf.Certificate[0])
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(cert.DNSNames, []string{"api.anthropic.com"}) || cert.KeyUsage != x509.KeyUsageDigitalSignature ||
		!reflect.DeepEqual(cert.ExtKeyUsage, []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}) {
		t.Fatalf("unexpected leaf constraints: %+v", cert)
	}
	for _, cert := range []*x509.Certificate{ca, cert} {
		key, ok := cert.PublicKey.(*ecdsa.PublicKey)
		if !ok || key.Params().BitSize != 256 || cert.SerialNumber.Sign() != 1 || cert.SerialNumber.BitLen() != 128 ||
			!cert.NotAfter.After(time.Now().AddDate(9, 11, 0)) {
			t.Fatal("unexpected key, serial, or validity")
		}
	}
	if _, err := cert.Verify(x509.VerifyOptions{Roots: roots, DNSName: "api.anthropic.com"}); err != nil {
		t.Fatal(err)
	}
	if _, err := cert.Verify(x509.VerifyOptions{Roots: roots, DNSName: "example.com"}); err == nil {
		t.Fatal("leaf incorrectly verifies for a different domain")
	}

	// Concurrent starts must keep the same trust anchor and leaf, without replacing files.
	before, err := os.Stat(filepath.Join(dir, "ca.pem"))
	if err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			loaded, err := ensureEgressCA(dir)
			if err != nil || !bytes.Equal(loaded.Certificate[0], cert.Raw) {
				t.Errorf("valid leaf was not reused: %v", err)
			}
		}()
	}
	wg.Wait()
	after, err := os.Stat(filepath.Join(dir, "ca.pem"))
	if err != nil || !os.SameFile(before, after) {
		t.Fatalf("valid trust anchor was replaced: %v", err)
	}

	if err := os.WriteFile(filepath.Join(dir, "leaf.key"), []byte("invalid key"), 0o600); err != nil {
		t.Fatal(err)
	}
	if renewed, err := ensureEgressCA(dir); err != nil || bytes.Equal(renewed.Certificate[0], cert.Raw) {
		t.Fatalf("invalid bundle was not replaced: %v", err)
	}
	_, newCA := egressRoots(t, dir)
	if bytes.Equal(ca.Raw, newCA.Raw) {
		t.Fatal("renewal reused the old trust anchor")
	}
}

func TestEgressInitCASubcommand(t *testing.T) {
	if len(os.Args) > 1 && os.Args[len(os.Args)-2] == "--" {
		os.Exit(run([]string{"init-ca", os.Args[len(os.Args)-1]}))
	}
	dir := filepath.Join(t.TempDir(), "certificates")
	ctx, cancel := context.WithTimeout(context.Background(), testTimeout)
	defer cancel()
	output, err := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestEgressInitCASubcommand$", "--", dir).CombinedOutput()
	var status map[string]string
	if err != nil || json.Unmarshal(output, &status) != nil || status["status"] != "ok" || status["ca_cert"] != filepath.Join(dir, "ca.pem") {
		t.Fatalf("init-ca: %s (%v)", output, err)
	}
	egressRoots(t, dir)
}

func TestEgressCAConfiguration(t *testing.T) {
	dir := t.TempDir()
	settings := envMap(map[string]string{"UCP_FRONT_EGRESS_CA_DIR": dir})
	c, err := loadConfig(nil, settings)
	if err != nil || c.egressCADir != dir {
		t.Fatalf("egress CA environment not loaded: %q (%v)", c.egressCADir, err)
	}
	c, err = loadConfig([]string{"--egress-ca-dir=relative", "--control-socket=" + filepath.Join(dir, "control", "control.sock")}, settings)
	if err != nil || c.egressCADir != "relative" {
		t.Fatalf("egress CA flag override not loaded: %q (%v)", c.egressCADir, err)
	}
	if _, err := newGate(c); err == nil || !strings.Contains(err.Error(), "egress CA directory must be absolute") {
		t.Fatalf("startup did not reject the relative CA path: %v", err)
	}
	c.egressCADir = filepath.Join(dir, "not-a-directory")
	if err := os.WriteFile(c.egressCADir, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := newGate(c); err == nil || !strings.Contains(err.Error(), "egress CA:") {
		t.Fatalf("startup accepted an invalid CA directory: %v", err)
	}
}

func egressConnect(t *testing.T, proxy *httptest.Server, authority, buffered string) (*net.TCPConn, *bufio.Reader, *http.Response) {
	t.Helper()
	conn := rawPublicConn(t, proxy)
	if _, err := fmt.Fprintf(conn, "CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n%s", authority, authority, buffered); err != nil {
		t.Fatal(err)
	}
	reader := bufio.NewReader(conn)
	resp, err := http.ReadResponse(reader, &http.Request{Method: http.MethodConnect})
	if err != nil {
		t.Fatal(err)
	}
	return conn, reader, resp
}

func egressWantJSON(t *testing.T, resp *http.Response, status int, want string) {
	t.Helper()
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil || resp.StatusCode != status || strings.TrimSpace(string(body)) != want ||
		resp.Header.Get("Content-Type") != "application/json" {
		t.Fatalf("HTTP %d: want %s, got HTTP %d, %q (%v)", status, want, resp.StatusCode, body, err)
	}
}

func TestEgressLocalAnthropic(t *testing.T) {
	dir := t.TempDir()
	var workerCalls atomic.Int32
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		workerCalls.Add(1)
	}), func(c *config) { c.egressCADir = dir })
	t.Cleanup(g.egress.Close)
	owner := command{Owner: "egress-test"}
	change(t, g, "hold", owner)
	conn, reader, resp := egressConnect(t, front, "API.ANTHROPIC.COM.:443", "")
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("CONNECT returned %s", resp.Status)
	}
	roots, _ := egressRoots(t, dir)
	client := tls.Client(&bufferedConn{Conn: conn, reader: reader}, &tls.Config{
		RootCAs: roots, ServerName: "api.anthropic.com", NextProtos: []string{"h2", "http/1.1"},
	})
	defer client.Close()
	if err := client.Handshake(); err != nil || client.ConnectionState().NegotiatedProtocol != "http/1.1" {
		t.Fatalf("local HTTP/1.1 TLS handshake: %v", err)
	}
	buffer := bufio.NewReader(client)
	for _, tc := range []struct {
		method, path, payload, want string
		status                      int
	}{
		{"GET", "/api/web/domain_info?domain=+example.com+", "", `{"domain":"example.com","can_fetch":true}`, 200},
		{"POST", "/api/event_logging/v2/batch", strings.Repeat("x", 300<<10), `{}`, 200},
		{"GET", "/api/web/domain_info?domain=+", "", `{"error":"invalid_domain"}`, 400},
		{"GET", "/api/web/domain_info?domain=" + strings.Repeat("x", 254), "", `{"error":"invalid_domain"}`, 400},
		{"GET", "/api/directory/server-urls", "", `{"error":"blocked_by_ucp_egress"}`, 403},
		{"POST", "/api/web/domain_info?domain=example.com", "", `{"error":"blocked_by_ucp_egress"}`, 403},
		{"GET", "/api/web/domain_info?domain=example.net", "", `{"domain":"example.net","can_fetch":true}`, 200},
	} {
		if _, err := fmt.Fprintf(client, "%s %s HTTP/1.1\r\nHost: api.anthropic.com\r\nContent-Length: %d\r\n\r\n%s", tc.method, tc.path, len(tc.payload), tc.payload); err != nil {
			t.Fatal(err)
		}
		resp, err := http.ReadResponse(buffer, &http.Request{Method: tc.method})
		if err != nil {
			t.Fatal(err)
		}
		egressWantJSON(t, resp, tc.status, tc.want)
		if resp.Close {
			t.Fatal("local endpoint unexpectedly closed a reusable tunnel")
		}
		if s := g.snapshot(); s.Active != 0 || s.Queued != 0 || s.StoredBytes != 0 || workerCalls.Load() != 0 {
			t.Fatalf("egress reached admission or worker: %+v (worker calls: %d)", s, workerCalls.Load())
		}
		if s := g.snapshot(); s.State == holding {
			// Exercise the same tunnel through the transition without activating a worker.
			change(t, g, "switching", owner)
		}
	}
}

func TestEgressBlockedBeforeDial(t *testing.T) {
	g, front := fixture(t, http.NotFoundHandler(), nil)
	t.Cleanup(g.egress.Close)
	var dials atomic.Int32
	g.egress.testDialContext = func(context.Context, string, string) (net.Conn, error) {
		dials.Add(1)
		return nil, errors.New("unexpected dial")
	}
	for _, authority := range []string{
		"api.anthropic.com:443", "api.anthropic.com:80", "ANTHROPIC.COM.:443", "statsig.anthropic.com:443",
		"claude.ai:443", "downloads.claude.ai:443", "claude.com:443", "datadoghq.com:443", "datadoghq.eu:443",
		"browser-intake-us5-datadoghq.com:443", "browser-intake-eu1-datadoghq.eu:443", "o1.ingest.sentry.io:443",
		"cdn.growthbook.io:443", "api.statsig.com:443", "statsigapi.net:443", "api.segment.io:443", "api.segment.com:443",
		"127.0.0.1:443", "[::1]:443", "10.0.0.1:443", "172.16.0.1:443", "192.168.1.1:443", "169.254.169.254:443",
		"100.64.0.1:443", "[::ffff:127.0.0.1]:443", "localhost:443", "gateway:443", "host.docker.internal:443",
		"BOX.LOCAL.:443", "home.arpa:443", "box.home.arpa:443", "example.com:25", "example.com",
	} {
		t.Run(authority, func(t *testing.T) {
			_, _, resp := egressConnect(t, front, authority, "")
			egressWantJSON(t, resp, http.StatusForbidden, `{"error":"blocked_by_ucp_egress"}`)
		})
	}
	proxyURL, err := url.Parse(front.URL)
	if err != nil {
		t.Fatal(err)
	}
	tr := &http.Transport{Proxy: http.ProxyURL(proxyURL)}
	defer tr.CloseIdleConnections()
	client := &http.Client{Transport: tr, Timeout: testTimeout}
	for _, destination := range []string{"http://api.anthropic.com/api/web/domain_info", "http://169.254.169.254/", "http://example.com:25/"} {
		resp, err := client.Get(destination)
		if err != nil {
			t.Fatal(err)
		}
		egressWantJSON(t, resp, http.StatusForbidden, `{"error":"blocked_by_ucp_egress"}`)
	}
	if dials.Load() != 0 {
		t.Fatalf("blocked addresses triggered %d dials", dials.Load())
	}
}

func TestEgressPublicIP(t *testing.T) {
	for _, raw := range []string{
		"", "::", "::1", "127.0.0.1", "::ffff:127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
		"100.64.0.1", "0.1.2.3", "192.0.0.1", "192.0.2.1", "198.18.0.1", "198.51.100.1", "203.0.113.1", "224.0.0.1",
		"240.0.0.1", "255.255.255.255", "fc00::1", "fe80::1", "ff01::1", "ff02::1", "100::1", "2001:db8::1",
	} {
		if isPublicIP(net.ParseIP(raw)) {
			t.Errorf("restricted IP allowed: %q", raw)
		}
	}
	for _, raw := range []string{"8.8.8.8", "1.1.1.1", "::ffff:8.8.8.8", "2606:4700:4700::1111", "2001:4860:4860::8888"} {
		if !isPublicIP(net.ParseIP(raw)) {
			t.Errorf("public IP rejected: %q", raw)
		}
	}
}

func TestEgressDNSFailsClosed(t *testing.T) {
	g, front := fixture(t, http.NotFoundHandler(), nil)
	t.Cleanup(g.egress.Close)
	var lookups atomic.Int32
	g.egress.testLookupIPAddr = func(_ context.Context, host string) ([]net.IPAddr, error) {
		lookups.Add(1)
		switch host {
		case "empty.example.com.":
			return nil, nil
		case "mixed.example.com.":
			return []net.IPAddr{{IP: net.ParseIP("8.8.8.8")}, {IP: net.ParseIP("::ffff:127.0.0.1")}}, nil
		default:
			return nil, errors.New("unexpected DNS lookup")
		}
	}
	for _, authority := range []string{"box.local:443", "gateway:443", "127.0.0.1:443", "[::1]:443"} {
		_, err := g.egress.safeDialContext(context.Background(), "tcp", authority)
		if !errors.Is(err, errEgressSSRF) {
			t.Fatalf("expected SSRF refusal for %s, got %v", authority, err)
		}
	}
	if lookups.Load() != 0 {
		t.Fatal("local names or addresses reached DNS")
	}
	for _, host := range []string{"empty.example.com", "mixed.example.com"} {
		_, _, resp := egressConnect(t, front, host+":443", "")
		egressWantJSON(t, resp, http.StatusForbidden, `{"error":"blocked_by_ucp_egress"}`)
	}
	proxyURL, err := url.Parse(front.URL)
	if err != nil {
		t.Fatal(err)
	}
	tr := &http.Transport{Proxy: http.ProxyURL(proxyURL)}
	defer tr.CloseIdleConnections()
	client := &http.Client{Transport: tr, Timeout: testTimeout}
	resp, err := client.Get("http://mixed.example.com/")
	if err != nil {
		t.Fatal(err)
	}
	egressWantJSON(t, resp, http.StatusForbidden, `{"error":"blocked_by_ucp_egress"}`)
	if got := lookups.Load(); got != 3 {
		t.Fatalf("expected three checked lookups, got %d", got)
	}
}

func egressTestRoute(t *testing.T, p *egressProxy, target string) string {
	t.Helper()
	_, port, err := net.SplitHostPort(target)
	if err != nil {
		t.Fatal(err)
	}
	authority := net.JoinHostPort("example.com", port)
	p.testAllowPort = func(candidate string) bool { return candidate == port }
	p.testDialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
		if addr != authority {
			return nil, fmt.Errorf("unexpected test destination %s", addr)
		}
		return (&net.Dialer{Timeout: testTimeout}).DialContext(ctx, network, target)
	}
	return authority
}

func TestEgressConnectPassesTargetTLS(t *testing.T) {
	up := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, "target TLS response")
	}))
	defer up.Close()
	g, front := fixture(t, http.NotFoundHandler(), nil)
	t.Cleanup(g.egress.Close)
	authority := egressTestRoute(t, g.egress, up.Listener.Addr().String())
	conn, reader, resp := egressConnect(t, front, authority, "")
	if resp.StatusCode != 200 {
		t.Fatalf("public CONNECT: %s", resp.Status)
	}
	roots := x509.NewCertPool()
	roots.AddCert(up.Certificate())
	client := tls.Client(&bufferedConn{Conn: conn, reader: reader}, &tls.Config{RootCAs: roots, ServerName: "example.com"})
	defer client.Close()
	if err := client.Handshake(); err != nil {
		t.Fatal(err)
	}
	if actual := client.ConnectionState().PeerCertificates[0]; !actual.Equal(up.Certificate()) {
		t.Fatal("proxy replaced the target certificate")
	}
	if _, err := fmt.Fprintf(client, "GET / HTTP/1.1\r\nHost: %s\r\n\r\n", authority); err != nil {
		t.Fatal(err)
	}
	resp, err := http.ReadResponse(bufio.NewReader(client), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil || resp.StatusCode != 200 || string(body) != "target TLS response" {
		t.Fatalf("tunneled response: %s %q (%v)", resp.Status, body, err)
	}
}

func TestEgressConnectBufferedDataAndHalfClose(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	seen := make(chan string, 1)
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			seen <- err.Error()
			return
		}
		defer conn.Close()
		_ = conn.SetDeadline(time.Now().Add(testTimeout))
		body, err := io.ReadAll(conn)
		if err != nil {
			seen <- err.Error()
			return
		}
		seen <- string(body)
		_, _ = fmt.Fprint(conn, "after half-close")
	}()
	g, front := fixture(t, http.NotFoundHandler(), nil)
	t.Cleanup(g.egress.Close)
	authority := egressTestRoute(t, g.egress, listener.Addr().String())
	conn, reader, resp := egressConnect(t, front, authority, "buffered data")
	if resp.StatusCode != 200 {
		t.Fatalf("public CONNECT: %s", resp.Status)
	}
	if err := conn.CloseWrite(); err != nil {
		t.Fatal(err)
	}
	if got := receive(t, seen); got != "buffered data" {
		t.Fatalf("target received %q", got)
	}
	body, err := io.ReadAll(reader)
	if err != nil || string(body) != "after half-close" {
		t.Fatalf("tunnel half-close response %q (%v)", body, err)
	}
	// A failed dial must still be an ordinary 502, not an established tunnel.
	if err := listener.Close(); err != nil {
		t.Fatal(err)
	}
	_, _, resp = egressConnect(t, front, authority, "")
	egressWantJSON(t, resp, http.StatusBadGateway, `{"error":"egress_unavailable"}`)
}

func TestEgressAbsoluteHTTP(t *testing.T) {
	finish, release := unblock()
	defer release()
	var workerCalls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		for _, field := range []string{"Proxy-Authorization", "Proxy-Example", "X-Hop", "Upgrade", "Te"} {
			if r.Header.Get(field) != "" {
				t.Errorf("forwarded hop/proxy header %s", field)
			}
		}
		body, err := io.ReadAll(r.Body)
		if err != nil || len(body) != 100 || r.Host == "spoof.example" || r.URL.RequestURI() != "/admin?x=1" || r.Header.Get("X-Public") != "request" {
			t.Errorf("outbound request not preserved: %s %s, body length %d (%v)", r.Host, r.URL.RequestURI(), len(body), err)
		}
		w.Header().Set("Connection", "X-Reply-Hop")
		w.Header().Set("X-Reply-Hop", "drop")
		w.Header().Set("Proxy-Example", "drop")
		w.Header().Set("X-Public", "reply")
		w.Header().Set("Content-Length", "11")
		fmt.Fprint(w, "first")
		w.(http.Flusher).Flush()
		select {
		case <-finish:
			fmt.Fprint(w, "second")
		case <-r.Context().Done():
		}
	}))
	defer up.Close()
	g, front := fixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		workerCalls.Add(1)
	}), nil)
	t.Cleanup(g.egress.Close)
	authority := egressTestRoute(t, g.egress, up.Listener.Addr().String())
	owner := command{Owner: "egress-http"}
	change(t, g, "hold", owner)
	change(t, g, "switching", owner)
	// Use an absolute URI with a worker-private path and a body exceeding the worker limit.
	conn := rawPublicConn(t, front)
	defer conn.Close()
	if _, err := fmt.Fprintf(conn, "POST http://%s/admin?x=1 HTTP/1.1\r\nHost: spoof.example\r\nConnection: X-Hop\r\nX-Hop: drop\r\nX-Public: request\r\nProxy-Authorization: secret\r\nProxy-Example: drop\r\nUpgrade: custom\r\nTe: trailers\r\nContent-Length: 100\r\n\r\n%s",
		authority, strings.Repeat("x", 100)); err != nil {
		t.Fatal(err)
	}
	resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 || resp.Header.Get("X-Reply-Hop") != "" || resp.Header.Get("Proxy-Example") != "" || resp.Header.Get("X-Public") != "reply" {
		t.Fatalf("unexpected forward-proxy response: %s %v", resp.Status, resp.Header)
	}
	first := make([]byte, len("first"))
	if _, err := io.ReadFull(resp.Body, first); err != nil || string(first) != "first" {
		t.Fatalf("expected a flushed prefix before upstream EOF, got %q (%v)", first, err)
	}
	release()
	if rest, err := io.ReadAll(resp.Body); err != nil || string(rest) != "second" {
		t.Fatalf("remaining proxy response: %q (%v)", rest, err)
	}
	if s := g.snapshot(); s.Active != 0 || s.Queued != 0 || workerCalls.Load() != 0 {
		t.Fatalf("absolute URI reached worker admission: %+v", s)
	}
}

func TestEgressShutdownClosesTunnels(t *testing.T) {
	g, front := fixture(t, http.NotFoundHandler(), func(c *config) { c.egressCADir = t.TempDir() })
	t.Cleanup(g.egress.Close)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	authority := egressTestRoute(t, g.egress, listener.Addr().String())
	client, _, resp := egressConnect(t, front, authority, "")
	if resp.StatusCode != 200 {
		t.Fatalf("public CONNECT: %s", resp.Status)
	}
	upstream, err := listener.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer upstream.Close()
	local, _, resp := egressConnect(t, front, "api.anthropic.com:443", "")
	if resp.StatusCode != 200 {
		t.Fatalf("local CONNECT: %s", resp.Status)
	}
	g.egress.Close()
	for _, conn := range []net.Conn{client, upstream, local} {
		if err := conn.SetReadDeadline(time.Now().Add(time.Second)); err != nil {
			t.Fatal(err)
		}
		if _, err := conn.Read(make([]byte, 1)); err != io.EOF {
			t.Fatalf("shutdown did not close connection promptly: %v", err)
		}
	}
	_, _, resp = egressConnect(t, front, authority, "")
	egressWantJSON(t, resp, http.StatusServiceUnavailable, `{"error":"egress_closed"}`)
}
