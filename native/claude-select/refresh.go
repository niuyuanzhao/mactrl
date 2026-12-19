// Private HTTP-over-Unix-socket refresh trigger server for tmux hook notifications.
package main

import (
	"bufio"
	"bytes"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	sockDirEnv        = "CS_TUI_SOCK_DIR"
	defaultSockBase   = "/tmp"
	refreshSockName   = "f.sock"
	refreshStatusBody = "{\"ok\":true,\"ui\":\"go\"}\n"
	refreshTrigBody   = "ok\n"
	refreshErrBody    = "error\n"
	maxHeadBytes      = 8192
	maxBodyBytes      = 8192
	headReadTimeout   = 1 * time.Second
	bodyReadTimeout   = 500 * time.Millisecond
	connWriteTimeout  = 1 * time.Second
	stopDrainTimeout  = 1 * time.Second
)

// RefreshSocketServer listens on an owner-only Unix socket and turns non-GET HTTP requests into triggers.
type RefreshSocketServer struct {
	onTrigger   func()
	sockBaseDir string

	mu       sync.Mutex
	sockDir  string
	sockPath string
	listener net.Listener
	wg       sync.WaitGroup
	stopped  bool
}

// NewRefreshSocketServer constructs a RefreshSocketServer that invokes onTrigger on non-GET requests.
func NewRefreshSocketServer(onTrigger func(), sockBaseDir string) *RefreshSocketServer {
	base := strings.TrimSpace(sockBaseDir)
	if base == "" {
		base = strings.TrimSpace(os.Getenv(sockDirEnv))
	}
	if base == "" {
		base = defaultSockBase
	}
	return &RefreshSocketServer{
		onTrigger:   onTrigger,
		sockBaseDir: base,
	}
}

// Start creates a 0700 temp directory, binds the 0600 Unix socket, and starts accepting connections.
func (s *RefreshSocketServer) Start() (string, error) {
	s.mu.Lock()
	if s.listener != nil {
		path := s.sockPath
		s.mu.Unlock()
		return path, nil
	}
	s.stopped = false
	s.mu.Unlock()

	if err := os.MkdirAll(s.sockBaseDir, 0o755); err != nil {
		return "", err
	}
	dir, err := os.MkdirTemp(s.sockBaseDir, "cs.")
	if err != nil {
		return "", err
	}
	if err := os.Chmod(dir, 0o700); err != nil {
		_ = os.RemoveAll(dir)
		return "", err
	}
	sockPath := filepath.Join(dir, refreshSockName)
	ln, err := net.Listen("unix", sockPath)
	if err != nil {
		_ = os.RemoveAll(dir)
		return "", err
	}
	if err := os.Chmod(sockPath, 0o600); err != nil {
		_ = ln.Close()
		_ = os.RemoveAll(dir)
		return "", err
	}

	s.mu.Lock()
	s.sockDir = dir
	s.sockPath = sockPath
	s.listener = ln
	s.mu.Unlock()

	s.wg.Add(1)
	go s.acceptLoop(ln)
	return sockPath, nil
}

func (s *RefreshSocketServer) acceptLoop(ln net.Listener) {
	defer s.wg.Done()
	for {
		conn, err := ln.Accept()
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return
			}
			s.mu.Lock()
			stopped := s.stopped
			s.mu.Unlock()
			if stopped {
				return
			}
			continue
		}
		s.wg.Add(1)
		go func(c net.Conn) {
			defer s.wg.Done()
			s.handleConn(c)
		}(conn)
	}
}

func parseRefreshHead(raw []byte) (method string, contentLen int) {
	method = "POST"
	contentLen = 0
	if len(raw) == 0 {
		return method, contentLen
	}
	reqLine, headerBlock, _ := bytes.Cut(raw, []byte("\r\n"))
	fields := strings.Fields(string(reqLine))
	if len(fields) > 0 {
		method = strings.ToUpper(fields[0])
	}
	for _, line := range bytes.Split(headerBlock, []byte("\r\n")) {
		if len(line) == 0 {
			break
		}
		k, v, ok := bytes.Cut(line, []byte(":"))
		if !ok {
			continue
		}
		if strings.EqualFold(strings.TrimSpace(string(k)), "Content-Length") {
			n, err := strconv.Atoi(strings.TrimSpace(string(v)))
			if err == nil {
				if n < 0 {
					n = 0
				} else if n > maxBodyBytes {
					n = maxBodyBytes
				}
				contentLen = n
			}
			break
		}
	}
	return method, contentLen
}

func readHeadBounded(r *bufio.Reader) []byte {
	var buf bytes.Buffer
	for buf.Len() < maxHeadBytes {
		line, err := r.ReadBytes('\n')
		if len(line) > 0 {
			remain := maxHeadBytes - buf.Len()
			if len(line) > remain {
				buf.Write(line[:remain])
				return nil
			}
			buf.Write(line)
			if bytes.HasSuffix(buf.Bytes(), []byte("\r\n\r\n")) {
				return buf.Bytes()
			}
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				return buf.Bytes()
			}
			return nil
		}
	}
	return nil
}

func (s *RefreshSocketServer) handleConn(conn net.Conn) {
	defer conn.Close()

	_ = conn.SetReadDeadline(time.Now().Add(headReadTimeout))
	reader := bufio.NewReaderSize(conn, 4096)
	rawHead := readHeadBounded(reader)
	method, contentLen := parseRefreshHead(rawHead)

	if contentLen > 0 {
		_ = conn.SetReadDeadline(time.Now().Add(bodyReadTimeout))
		_, _ = io.CopyN(io.Discard, reader, int64(contentLen))
	}

	status := "200 OK"
	var body, ctype string
	if method == "GET" {
		body = refreshStatusBody
		ctype = "application/json"
	} else {
		body = refreshTrigBody
		ctype = "text/plain"
		if s.onTrigger != nil {
			func() {
				defer func() {
					if recover() != nil {
						status = "500 Internal Server Error"
						body = refreshErrBody
					}
				}()
				s.onTrigger()
			}()
		}
	}

	resp := fmt.Sprintf(
		"HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s",
		status, ctype, len(body), body,
	)
	_ = conn.SetWriteDeadline(time.Now().Add(connWriteTimeout))
	_, _ = io.WriteString(conn, resp)
}

// Stop closes the listener and removes the temporary socket directory; safe to call multiple times.
func (s *RefreshSocketServer) Stop() {
	s.mu.Lock()
	ln := s.listener
	s.listener = nil
	s.stopped = true
	dir := s.sockDir
	s.sockDir = ""
	s.sockPath = ""
	s.mu.Unlock()

	if ln != nil {
		_ = ln.Close()
		done := make(chan struct{})
		go func() {
			s.wg.Wait()
			close(done)
		}()
		select {
		case <-done:
		case <-time.After(stopDrainTimeout):
		}
	}
	if dir != "" {
		_ = os.RemoveAll(dir)
	}
}
