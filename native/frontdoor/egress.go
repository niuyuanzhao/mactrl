package main

import (
	"bufio"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"log"
	"math/big"
	"net"
	"net/http"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	anthropicEgressHost = "api.anthropic.com"
	egressCACertFile    = "ca.pem"
	egressLeafCertFile  = "leaf.pem"
	egressLeafKeyFile   = "leaf.key"
	egressBlocked       = "blocked_by_ucp_egress"
)

func ensureEgressCA(dir string) (*tls.Certificate, error) {
	if !filepath.IsAbs(dir) {
		return nil, errors.New("egress CA directory must be absolute")
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	// Serialize init-ca and serve without adding a fourth persistent file.
	directory, err := os.Open(dir)
	if err != nil {
		return nil, err
	}
	defer directory.Close()
	if err := syscall.Flock(int(directory.Fd()), syscall.LOCK_EX); err != nil {
		return nil, err
	}

	now := time.Now()
	if leaf := loadEgressLeaf(dir, now); leaf != nil {
		// Even a valid bundle needs a writable directory for future renewal.
		probe, err := os.CreateTemp(dir, ".egress-*")
		if err != nil {
			return nil, err
		}
		if err := errors.Join(probe.Close(), os.Remove(probe.Name())); err != nil {
			return nil, err
		}
		return leaf, nil
	}

	leafKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	caDER, leafDER, err := signEgressLeaf(now, &leafKey.PublicKey)
	if err != nil {
		return nil, err
	}
	keyDER, err := x509.MarshalECPrivateKey(leafKey)
	if err != nil {
		return nil, err
	}
	// Publish the trust anchor last. If interrupted, reuse verifies the whole bundle.
	for _, file := range []struct {
		name, pemType string
		mode          os.FileMode
		der           []byte
	}{
		{egressLeafKeyFile, "EC PRIVATE KEY", 0o600, keyDER},
		{egressLeafCertFile, "CERTIFICATE", 0o644, leafDER},
		{egressCACertFile, "CERTIFICATE", 0o644, caDER},
	} {
		if err := writeEgressPEM(dir, file.name, file.mode, file.pemType, file.der); err != nil {
			return nil, err
		}
	}
	if err := directory.Sync(); err != nil {
		return nil, err
	}
	return &tls.Certificate{Certificate: [][]byte{leafDER}, PrivateKey: leafKey}, nil
}

func loadEgressLeaf(dir string, now time.Time) *tls.Certificate {
	for _, file := range []struct {
		name string
		mode os.FileMode
	}{{egressCACertFile, 0o644}, {egressLeafCertFile, 0o644}, {egressLeafKeyFile, 0o600}} {
		info, err := os.Lstat(filepath.Join(dir, file.name))
		if err != nil || !info.Mode().IsRegular() || info.Mode().Perm() != file.mode {
			return nil
		}
	}
	leaf, err := tls.LoadX509KeyPair(filepath.Join(dir, egressLeafCertFile), filepath.Join(dir, egressLeafKeyFile))
	if err != nil {
		return nil
	}
	cert, err := x509.ParseCertificate(leaf.Certificate[0])
	if err != nil {
		return nil
	}
	caPEM, err := os.ReadFile(filepath.Join(dir, egressCACertFile))
	if err != nil {
		return nil
	}
	block, rest := pem.Decode(caPEM)
	if block == nil || block.Type != "CERTIFICATE" || len(strings.TrimSpace(string(rest))) != 0 {
		return nil
	}
	ca, err := x509.ParseCertificate(block.Bytes)
	renewAt := now.Add(30 * 24 * time.Hour)
	if err != nil || !ca.IsCA || !ca.NotAfter.After(renewAt) || !cert.NotAfter.After(renewAt) ||
		!ca.PermittedDNSDomainsCritical || len(ca.PermittedDNSDomains) != 1 ||
		ca.PermittedDNSDomains[0] != anthropicEgressHost {
		return nil
	}
	roots := x509.NewCertPool()
	roots.AddCert(ca)
	if _, err := cert.Verify(x509.VerifyOptions{Roots: roots, DNSName: anthropicEgressHost, CurrentTime: now}); err != nil {
		return nil
	}
	leaf.Leaf = cert
	return &leaf
}

func signEgressLeaf(now time.Time, publicKey *ecdsa.PublicKey) ([]byte, []byte, error) {
	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, nil, err
	}
	caSerial, err := egressCertSerial()
	if err != nil {
		return nil, nil, err
	}
	leafSerial, err := egressCertSerial()
	if err != nil {
		return nil, nil, err
	}
	notBefore, notAfter := now.Add(-time.Hour), now.AddDate(10, 0, 0)
	ca := &x509.Certificate{
		SerialNumber: caSerial,
		Subject: pkix.Name{
			CommonName:   "mactrl UCP Local Egress CA",
			Organization: []string{"mactrl"},
		},
		NotBefore:                   notBefore,
		NotAfter:                    notAfter,
		BasicConstraintsValid:       true,
		IsCA:                        true,
		MaxPathLenZero:              true,
		KeyUsage:                    x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
		PermittedDNSDomainsCritical: true,
		PermittedDNSDomains:         []string{anthropicEgressHost},
	}
	caDER, err := x509.CreateCertificate(rand.Reader, ca, ca, &caKey.PublicKey, caKey)
	if err != nil {
		return nil, nil, err
	}
	leaf := &x509.Certificate{
		SerialNumber: leafSerial,
		Subject:      pkix.Name{CommonName: anthropicEgressHost},
		DNSNames:     []string{anthropicEgressHost},
		NotBefore:    notBefore,
		NotAfter:     notAfter,
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	leafDER, err := x509.CreateCertificate(rand.Reader, leaf, ca, publicKey, caKey)
	// The signing key never leaves this function or enters a PEM block.
	return caDER, leafDER, err
}

func egressCertSerial() (*big.Int, error) {
	var serial [16]byte
	if _, err := rand.Read(serial[:]); err != nil {
		return nil, err
	}
	serial[0] |= 0x80 // Keep the serial positive and 128 bits long.
	return new(big.Int).SetBytes(serial[:]), nil
}

func writeEgressPEM(dir, name string, mode os.FileMode, kind string, der []byte) error {
	file, err := os.CreateTemp(dir, ".egress-*")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	err = pem.Encode(file, &pem.Block{Type: kind, Bytes: der})
	if err == nil {
		err = file.Chmod(mode)
	}
	if err == nil {
		err = file.Sync()
	}
	if err := errors.Join(err, file.Close()); err != nil {
		return err
	}
	return os.Rename(file.Name(), filepath.Join(dir, name))
}

type egressProxy struct {
	anthropicLeaf *tls.Certificate
	transport     *http.Transport
	dialer        net.Dialer
	ctx           context.Context
	cancel        context.CancelFunc
	slots         chan struct{}
	mu            sync.Mutex
	active        map[net.Conn]struct{}

	// Fixtures can use private listeners or deterministic DNS without changing production policy.
	testDialContext  func(context.Context, string, string) (net.Conn, error)
	testLookupIPAddr func(context.Context, string) ([]net.IPAddr, error)
	testAllowPort    func(string) bool
}

func newEgressProxy(caDir string, dialTimeout time.Duration) (*egressProxy, error) {
	var leaf *tls.Certificate
	if caDir != "" {
		var err error
		leaf, err = ensureEgressCA(caDir)
		if err != nil {
			return nil, fmt.Errorf("egress CA: %w", err)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	p := &egressProxy{
		anthropicLeaf: leaf,
		dialer:        net.Dialer{Timeout: dialTimeout, KeepAlive: 30 * time.Second},
		ctx:           ctx,
		cancel:        cancel,
		slots:         make(chan struct{}, 64),
		active:        make(map[net.Conn]struct{}),
	}
	p.transport = &http.Transport{
		DialContext:            p.dialContext,
		ResponseHeaderTimeout:  dialTimeout,
		MaxResponseHeaderBytes: 1 << 20,
		MaxIdleConnsPerHost:    -1,
		DisableCompression:     true,
	}
	return p, nil
}

func isProxyRequest(r *http.Request) bool {
	return r.Method == http.MethodConnect || r.URL.IsAbs()
}

func (p *egressProxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	connect := r.Method == http.MethodConnect
	host, port := egressDestination(r)
	local := connect && host == anthropicEgressHost && port == "443" && p.anthropicLeaf != nil
	if !local && (blockedEgressDomain(host) || !p.allowsPort(port) || !safeEgressHost(host)) {
		if r.Body != nil && r.Body != http.NoBody {
			rejectUnreadBody(w)
		}
		writeEgressError(w, http.StatusForbidden, egressBlocked)
		return
	}
	select {
	case p.slots <- struct{}{}:
		defer func() { <-p.slots }()
	default:
		writeEgressError(w, http.StatusServiceUnavailable, "egress_busy")
		return
	}
	if p.ctx.Err() != nil {
		writeEgressError(w, http.StatusServiceUnavailable, "egress_closed")
		return
	}
	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stop := context.AfterFunc(p.ctx, cancel)
	defer stop()
	r = r.WithContext(ctx)
	switch {
	case local:
		p.serveLocalAnthropic(w)
	case connect:
		p.serveConnect(w, r, net.JoinHostPort(host, port))
	default:
		p.forwardHTTP(w, r, host, port)
	}
}

func egressDestination(r *http.Request) (host, port string) {
	u := r.URL
	if u.User != nil || u.Opaque != "" || u.Fragment != "" {
		return "", ""
	}
	if r.Method == http.MethodConnect {
		if u.IsAbs() || u.Path != "" || u.ForceQuery || u.RawQuery != "" || (r.Body != nil && r.Body != http.NoBody) {
			return "", ""
		}
	} else if u.Scheme != "http" {
		return "", ""
	}
	if h, ps, err := net.SplitHostPort(u.Host); err == nil {
		host, port = h, ps
	} else if r.Method != http.MethodConnect {
		host = u.Hostname()
		// An implicit port is valid only for a bare hostname or a bracketed IPv6 literal.
		if host != "" && (!strings.ContainsAny(u.Host, ":[]") ||
			u.Host == "["+host+"]" && strings.Contains(host, ":")) {
			port = "80"
		}
	}
	return strings.TrimSuffix(strings.ToLower(host), "."), port
}

func blockedEgressDomain(host string) bool {
	for _, domain := range [...]string{
		"anthropic.com", "claude.ai", "claude.com", "datadoghq.com", "datadoghq.eu", "sentry.io",
		"statsig.com", "statsigapi.net", "growthbook.io", "segment.io", "segment.com",
	} {
		if host == domain || strings.HasSuffix(host, "."+domain) {
			return true
		}
	}
	return strings.HasSuffix(host, "-datadoghq.com") || strings.HasSuffix(host, "-datadoghq.eu")
}

func (p *egressProxy) allowsPort(port string) bool {
	switch port {
	case "80", "443", "8080", "8443":
		return true
	}
	return p.testAllowPort != nil && p.testAllowPort(port)
}

func safeEgressHost(host string) bool {
	if ip := net.ParseIP(host); ip != nil {
		return isPublicIP(ip)
	}
	if len(host) > 253 || !strings.Contains(host, ".") {
		return false
	}
	for _, suffix := range [...]string{"local", "internal", "localhost", "home.arpa"} {
		if host == suffix || strings.HasSuffix(host, "."+suffix) {
			return false
		}
	}
	for _, label := range strings.Split(host, ".") {
		if len(label) == 0 || len(label) > 63 || label[0] == '-' || label[len(label)-1] == '-' {
			return false
		}
		for _, c := range label {
			if !(c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c == '-') {
				return false
			}
		}
	}
	return true
}

var nonPublicEgressPrefixes = [...]netip.Prefix{
	netip.MustParsePrefix("0.0.0.0/8"),
	netip.MustParsePrefix("100.64.0.0/10"),
	netip.MustParsePrefix("192.0.0.0/24"),
	netip.MustParsePrefix("192.0.2.0/24"),
	netip.MustParsePrefix("198.18.0.0/15"),
	netip.MustParsePrefix("198.51.100.0/24"),
	netip.MustParsePrefix("203.0.113.0/24"),
	netip.MustParsePrefix("240.0.0.0/4"), // Includes limited broadcast.
	netip.MustParsePrefix("100::/64"),
	netip.MustParsePrefix("2001::/32"), // Teredo.
	netip.MustParsePrefix("2001:db8::/32"),
	netip.MustParsePrefix("2002::/16"), // 6to4.
	netip.MustParsePrefix("3fff::/20"), // Documentation.
}

var globalIPv6Egress = netip.MustParsePrefix("2000::/3")

func isPublicIP(ip net.IP) bool {
	a, ok := netip.AddrFromSlice(ip)
	if !ok {
		return false
	}
	a = a.Unmap()
	if !a.IsGlobalUnicast() || a.IsPrivate() || (a.Is6() && !globalIPv6Egress.Contains(a)) {
		return false
	}
	for _, prefix := range nonPublicEgressPrefixes {
		if prefix.Contains(a) {
			return false
		}
	}
	return true
}

var errEgressSSRF = errors.New("egress destination is not public")

func (p *egressProxy) dialContext(ctx context.Context, network, addr string) (net.Conn, error) {
	if p.testDialContext != nil {
		return p.testDialContext(ctx, network, addr)
	}
	return p.safeDialContext(ctx, network, addr)
}

func (p *egressProxy) safeDialContext(ctx context.Context, network, addr string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(addr)
	host = strings.TrimSuffix(strings.ToLower(host), ".")
	if err != nil || !safeEgressHost(host) {
		return nil, errEgressSSRF
	}
	ctx, cancel := context.WithTimeout(ctx, p.dialer.Timeout)
	defer cancel()
	if ip := net.ParseIP(host); ip != nil {
		return p.dialer.DialContext(ctx, network, net.JoinHostPort(ip.String(), port))
	}
	lookup := net.DefaultResolver.LookupIPAddr
	if p.testLookupIPAddr != nil {
		lookup = p.testLookupIPAddr
	}
	// An absolute DNS name prevents the resolver from appending a local search domain.
	ips, err := lookup(ctx, host+".")
	if err != nil {
		return nil, err
	}
	if len(ips) == 0 {
		return nil, errEgressSSRF
	}
	for _, ip := range ips {
		if ip.Zone != "" || !isPublicIP(ip.IP) {
			return nil, errEgressSSRF
		}
	}
	// Never resolve the hostname a second time. Only dial validated numeric addresses.
	for _, ip := range ips {
		var conn net.Conn
		conn, err = p.dialer.DialContext(ctx, network, net.JoinHostPort(ip.IP.String(), port))
		if err == nil {
			return conn, nil
		}
	}
	return nil, err
}

func writeEgressError(w http.ResponseWriter, code int, message string) {
	writeJSON(w, code, map[string]string{"error": message})
}

func writeEgressDialError(w http.ResponseWriter, err error) {
	if errors.Is(err, errEgressSSRF) {
		writeEgressError(w, http.StatusForbidden, egressBlocked)
	} else {
		writeEgressError(w, http.StatusBadGateway, "egress_unavailable")
	}
}

func (p *egressProxy) Close() {
	p.cancel()
	p.mu.Lock()
	defer p.mu.Unlock()
	for conn := range p.active {
		_ = conn.Close()
	}
}

func (p *egressProxy) track(conn net.Conn) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.ctx.Err() != nil {
		_ = conn.Close()
		return false
	}
	p.active[conn] = struct{}{}
	return true
}

func (p *egressProxy) closeConn(conn net.Conn) {
	_ = conn.Close()
	p.mu.Lock()
	delete(p.active, conn)
	p.mu.Unlock()
}

func (p *egressProxy) startTunnel(w http.ResponseWriter) (net.Conn, *bufio.Reader) {
	conn, rw, err := http.NewResponseController(w).Hijack()
	if err != nil {
		if conn != nil {
			_ = conn.Close()
		} else {
			writeEgressError(w, http.StatusBadGateway, "egress_tunnel_unavailable")
		}
		return nil, nil
	}
	if !p.track(conn) {
		return nil, nil
	}
	_ = conn.SetWriteDeadline(time.Now().Add(p.dialer.Timeout))
	if _, err := rw.WriteString("HTTP/1.1 200 Connection Established\r\n\r\n"); err == nil {
		if err := rw.Flush(); err == nil {
			_ = conn.SetWriteDeadline(time.Time{})
			return conn, rw.Reader
		}
	}
	p.closeConn(conn)
	return nil, nil
}

func (p *egressProxy) serveConnect(w http.ResponseWriter, r *http.Request, addr string) {
	upstream, err := p.dialContext(r.Context(), "tcp", addr)
	if err != nil {
		writeEgressDialError(w, err)
		return
	}
	if !p.track(upstream) {
		writeEgressError(w, http.StatusServiceUnavailable, "egress_closed")
		return
	}
	defer p.closeConn(upstream)
	client, reader := p.startTunnel(w)
	if client == nil {
		return
	}
	defer p.closeConn(client)

	copyHalf := func(dst, src net.Conn, reader io.Reader) {
		if _, err := io.Copy(dst, reader); err == nil {
			if conn, ok := dst.(interface{ CloseWrite() error }); ok && conn.CloseWrite() == nil {
				return
			}
		}
		_ = dst.Close()
		_ = src.Close()
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		copyHalf(upstream, client, reader)
	}()
	copyHalf(client, upstream, upstream)
	<-done
}

type bufferedConn struct {
	net.Conn
	reader *bufio.Reader
}

func (c *bufferedConn) Read(b []byte) (int, error) { return c.reader.Read(b) }

type singleEgressListener struct {
	conn     net.Conn
	accepted bool // Only the server's accept loop accesses this flag.
	done     chan struct{}
	once     sync.Once
}

func (l *singleEgressListener) Accept() (net.Conn, error) {
	if !l.accepted {
		l.accepted = true
		return l.conn, nil
	}
	<-l.done
	return nil, net.ErrClosed
}

func (l *singleEgressListener) Close() error {
	l.once.Do(func() { close(l.done) })
	return nil
}

func (l *singleEgressListener) Addr() net.Addr { return l.conn.LocalAddr() }

func (p *egressProxy) serveLocalAnthropic(w http.ResponseWriter) {
	client, reader := p.startTunnel(w)
	if client == nil {
		return
	}
	defer p.closeConn(client)
	conn := tls.Server(&bufferedConn{Conn: client, reader: reader}, &tls.Config{
		Certificates: []tls.Certificate{*p.anthropicLeaf},
		NextProtos:   []string{"http/1.1"},
		MinVersion:   tls.VersionTLS12,
	})
	listener := &singleEgressListener{conn: conn, done: make(chan struct{})}
	server := &http.Server{
		Handler:           http.HandlerFunc(egressLocalAnthropic),
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       30 * time.Second,
		MaxHeaderBytes:    1 << 20,
		ErrorLog:          log.New(io.Discard, "", 0),
		ConnState: func(_ net.Conn, state http.ConnState) {
			if state == http.StateClosed {
				_ = listener.Close()
			}
		},
	}
	_ = server.Serve(listener)
}

func egressLocalAnthropic(w http.ResponseWriter, r *http.Request) {
	switch {
	case r.Method == http.MethodGet && r.URL.Path == "/api/web/domain_info":
		drainEgressBody(w, r, 64<<10)
		domain := strings.TrimSpace(r.URL.Query().Get("domain"))
		if len(domain) == 0 || len(domain) > 253 {
			writeEgressError(w, http.StatusBadRequest, "invalid_domain")
			return
		}
		writeJSON(w, http.StatusOK, struct {
			Domain   string `json:"domain"`
			CanFetch bool   `json:"can_fetch"`
		}{domain, true})
	case r.Method == http.MethodPost && r.URL.Path == "/api/event_logging/v2/batch":
		drainEgressBody(w, r, 8<<20)
		writeJSON(w, http.StatusOK, struct{}{})
	default:
		drainEgressBody(w, r, 64<<10)
		writeEgressError(w, http.StatusForbidden, egressBlocked)
	}
}

func drainEgressBody(w http.ResponseWriter, r *http.Request, limit int64) {
	if r.Body == nil || r.Body == http.NoBody {
		return
	}
	controller := http.NewResponseController(w)
	_ = controller.SetReadDeadline(time.Now().Add(30 * time.Second))
	n, err := io.Copy(io.Discard, io.LimitReader(r.Body, limit))
	if err != nil || n == limit && n != r.ContentLength {
		// Prevent net/http from reading more than the cap on Body.Close.
		rejectUnreadBody(w)
	} else {
		_ = controller.SetReadDeadline(time.Time{})
	}
	_ = r.Body.Close()
}

func stripEgressHeaders(h http.Header) {
	stripUnforwardableHeaders(h)
	for name := range h {
		if strings.HasPrefix(strings.ToLower(name), "proxy-") {
			delete(h, name)
		}
	}
}

func (p *egressProxy) forwardHTTP(w http.ResponseWriter, r *http.Request, host, port string) {
	out := r.Clone(r.Context())
	out.RequestURI = ""
	out.URL.Host = net.JoinHostPort(host, port)
	// The absolute URI, not the incoming Host header, selects the origin.
	out.Host = out.URL.Host
	out.Trailer = nil
	out.TransferEncoding = nil
	out.Close = false
	stripEgressHeaders(out.Header)
	resp, err := p.transport.RoundTrip(out)
	if err != nil {
		if r.Body != nil && r.Body != http.NoBody {
			rejectUnreadBody(w)
		}
		writeEgressDialError(w, err)
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusSwitchingProtocols {
		writeEgressError(w, http.StatusBadGateway, "egress_upgrade_unavailable")
		return
	}
	stripEgressHeaders(resp.Header)
	for name, values := range resp.Header {
		w.Header()[name] = values
	}
	controller := http.NewResponseController(w)
	_ = controller.SetWriteDeadline(time.Now().Add(p.dialer.Timeout))
	w.WriteHeader(resp.StatusCode)
	if err := controller.Flush(); err != nil {
		return
	}
	_, err = io.Copy(egressWriteFunc(func(b []byte) (int, error) {
		_ = controller.SetWriteDeadline(time.Now().Add(p.dialer.Timeout))
		n, err := w.Write(b)
		if err == nil {
			err = controller.Flush()
		}
		return n, err
	}), resp.Body)
	if err != nil {
		panic(http.ErrAbortHandler) // Do not frame a truncated upstream body as complete.
	}
	_ = controller.SetWriteDeadline(time.Time{})
}

type egressWriteFunc func([]byte) (int, error)

func (f egressWriteFunc) Write(b []byte) (int, error) { return f(b) }
