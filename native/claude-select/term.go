// Raw terminal I/O, input parser, signal handling, and line-diff ANSI renderer.
package main

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"os/signal"
	"strconv"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"
	"unsafe"
)

type EventKind int

const (
	EvKey EventKind = iota
	EvMouse
	EvPaste
	EvResize
	EvSignal
	EvEOF
)

type KeyCode int

const (
	KeyNone KeyCode = iota
	KeyRune
	KeyEnter
	KeyEsc
	KeyTab
	KeyShiftTab
	KeyBackspace
	KeyDelete
	KeyUp
	KeyDown
	KeyLeft
	KeyRight
	KeyHome
	KeyEnd
	KeyPgUp
	KeyPgDn
	KeyCtrlA
	KeyCtrlC
	KeyCtrlD
	KeyCtrlE
	KeyCtrlK
	KeyCtrlL
	KeyCtrlQ
	KeyCtrlR
	KeyCtrlU
	KeyCtrlW
	KeyCtrlX
)

type MouseAction int

const (
	MousePress MouseAction = iota
	MouseRelease
	MouseWheelUp
	MouseWheelDown
)

type TermEvent struct {
	Kind  EventKind
	Key   KeyCode
	Rune  rune
	Text  string
	Mouse MouseAction
	X     int // 0-based column
	Y     int // 0-based row
	Shift bool
	Ctrl  bool
	W     int
	H     int
	Sig   os.Signal
}

const (
	// Enter: alt-screen, hide cursor, basic click/wheel mouse (1000+1006, NEVER 1002/1003), bracketed paste, clear screen.
	termEnterSeq   = "\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h\x1b[?2004h\x1b[2J"
	termRestoreSeq = "\x1b[?2004l\x1b[?1006l\x1b[?1000l\x1b[?25h\x1b[?1049l\x1b[0m"
	escTimeout     = 15 * time.Millisecond
)

type winsize struct {
	Row    uint16
	Col    uint16
	Xpixel uint16
	Ypixel uint16
}

// Terminal manages raw-mode stdin/stdout, signal forwarding, and diffed rendering.
type Terminal struct {
	inFd      int
	outFd     int
	inFile    *os.File
	outFile   *os.File
	origState syscall.Termios

	events    chan TermEvent
	sigCh     chan os.Signal
	stopCh    chan struct{}
	wakeR     int
	wakeW     int
	closeOnce sync.Once
	wg        sync.WaitGroup

	mu        sync.Mutex
	prevLines []string
	width     int
	height    int
	closed    bool
}

func ioctlGetTermios(fd int) (syscall.Termios, error) {
	var t syscall.Termios
	_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), uintptr(syscall.TIOCGETA), uintptr(unsafe.Pointer(&t)))
	if errno != 0 {
		return t, errno
	}
	return t, nil
}

func ioctlSetTermios(fd int, t *syscall.Termios) error {
	_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), uintptr(syscall.TIOCSETA), uintptr(unsafe.Pointer(t)))
	if errno != 0 {
		return errno
	}
	return nil
}

func ioctlGetWinsize(fd int) (int, int, error) {
	var ws winsize
	_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), uintptr(syscall.TIOCGWINSZ), uintptr(unsafe.Pointer(&ws)))
	if errno != 0 {
		return 0, 0, errno
	}
	w, h := int(ws.Col), int(ws.Row)
	if w <= 0 {
		w = 80
	}
	if h <= 0 {
		h = 24
	}
	return w, h, nil
}

// OpenTerminal switches stdin/stdout into raw alternate-screen mode and begins reading events.
func OpenTerminal() (*Terminal, error) {
	inFd := int(os.Stdin.Fd())
	outFd := int(os.Stdout.Fd())

	orig, err := ioctlGetTermios(inFd)
	if err != nil {
		return nil, fmt.Errorf("stdin is not a tty: %w", err)
	}
	if _, err := ioctlGetTermios(outFd); err != nil {
		return nil, fmt.Errorf("stdout is not a tty: %w", err)
	}

	raw := orig
	raw.Iflag &^= syscall.IXON | syscall.ICRNL | syscall.BRKINT | syscall.INPCK | syscall.ISTRIP
	raw.Cflag &^= syscall.CSIZE | syscall.PARENB
	raw.Cflag |= syscall.CS8
	raw.Lflag &^= syscall.ICANON | syscall.ECHO | syscall.ISIG | syscall.IEXTEN
	raw.Cc[syscall.VMIN] = 1
	raw.Cc[syscall.VTIME] = 0

	if err := ioctlSetTermios(inFd, &raw); err != nil {
		return nil, fmt.Errorf("failed to enable raw mode: %w", err)
	}

	var pipeFds [2]int
	if err := syscall.Pipe(pipeFds[:]); err != nil {
		_ = ioctlSetTermios(inFd, &orig)
		return nil, fmt.Errorf("failed to create wakeup pipe: %w", err)
	}
	_ = syscall.SetNonblock(pipeFds[0], true)
	_ = syscall.SetNonblock(pipeFds[1], true)

	w, h, err := ioctlGetWinsize(outFd)
	if err != nil {
		w, h, _ = ioctlGetWinsize(inFd)
	}
	if w <= 0 {
		w = 80
	}
	if h <= 0 {
		h = 24
	}

	t := &Terminal{
		inFd:      inFd,
		outFd:     outFd,
		inFile:    os.Stdin,
		outFile:   os.Stdout,
		origState: orig,
		events:    make(chan TermEvent, 256),
		sigCh:     make(chan os.Signal, 16),
		stopCh:    make(chan struct{}),
		wakeR:     pipeFds[0],
		wakeW:     pipeFds[1],
		width:     w,
		height:    h,
	}

	_, _ = t.outFile.Write([]byte(termEnterSeq))

	signal.Notify(t.sigCh, syscall.SIGWINCH, syscall.SIGTERM, syscall.SIGHUP)
	t.wg.Add(2)
	go t.signalLoop()
	go t.inputLoop()

	return t, nil
}

// Size returns the current terminal width and height in cells.
func (t *Terminal) Size() (int, int) {
	if w, h, err := ioctlGetWinsize(t.outFd); err == nil {
		t.mu.Lock()
		t.width = w
		t.height = h
		t.mu.Unlock()
		return w, h
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.width, t.height
}

// Events returns the event stream channel.
func (t *Terminal) Events() <-chan TermEvent {
	return t.events
}

// ForceFullRepaint clears the cached previous frame so the next Flush repaints every row.
func (t *Terminal) ForceFullRepaint() {
	t.mu.Lock()
	t.prevLines = nil
	t.mu.Unlock()
}

// Flush writes changed rows wrapped in DEC 2026 synchronized output as a single syscall.
func (t *Terminal) Flush(lines []string, cursorX, cursorY int, showCursor bool) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.closed {
		return
	}

	var buf bytes.Buffer
	buf.Grow(len(lines) * 96)
	buf.WriteString("\x1b[?2026h")
	buf.WriteString("\x1b[?25l")

	sameLen := len(t.prevLines) == len(lines)
	for i, line := range lines {
		if sameLen && t.prevLines[i] == line {
			continue
		}
		buf.WriteString("\x1b[")
		buf.WriteString(strconv.Itoa(i + 1))
		buf.WriteString(";1H")
		buf.WriteString(line)
		buf.WriteString("\x1b[0m")
	}
	if !sameLen && len(t.prevLines) > len(lines) {
		for i := len(lines); i < len(t.prevLines); i++ {
			buf.WriteString("\x1b[")
			buf.WriteString(strconv.Itoa(i + 1))
			buf.WriteString(";1H\x1b[2K")
		}
	}

	if showCursor {
		if cursorX < 0 {
			cursorX = 0
		}
		if cursorY < 0 {
			cursorY = 0
		}
		buf.WriteString("\x1b[")
		buf.WriteString(strconv.Itoa(cursorY + 1))
		buf.WriteByte(';')
		buf.WriteString(strconv.Itoa(cursorX + 1))
		buf.WriteString("H\x1b[?25h")
	}
	buf.WriteString("\x1b[?2026l")

	_, _ = t.outFile.Write(buf.Bytes())

	nextPrev := make([]string, len(lines))
	copy(nextPrev, lines)
	t.prevLines = nextPrev
}

// Close restores terminal state, disables mouse/paste/alt-screen, and stops background loops.
func (t *Terminal) Close() {
	t.closeOnce.Do(func() {
		t.mu.Lock()
		t.closed = true
		t.mu.Unlock()

		signal.Stop(t.sigCh)
		close(t.stopCh)
		if t.wakeW >= 0 {
			_, _ = syscall.Write(t.wakeW, []byte{0})
		}

		t.wg.Wait()

		if t.wakeR >= 0 {
			_ = syscall.Close(t.wakeR)
			t.wakeR = -1
		}
		if t.wakeW >= 0 {
			_ = syscall.Close(t.wakeW)
			t.wakeW = -1
		}

		_, _ = t.outFile.Write([]byte(termRestoreSeq))
		_ = ioctlSetTermios(t.inFd, &t.origState)
	})
}

func (t *Terminal) sendEvent(ev TermEvent) bool {
	select {
	case t.events <- ev:
		return true
	case <-t.stopCh:
		return false
	}
}

func (t *Terminal) signalLoop() {
	defer t.wg.Done()
	for {
		select {
		case <-t.stopCh:
			return
		case sig := <-t.sigCh:
			if sig == syscall.SIGWINCH {
				w, h := t.Size()
				t.ForceFullRepaint()
				if !t.sendEvent(TermEvent{Kind: EvResize, W: w, H: h}) {
					return
				}
			} else {
				if !t.sendEvent(TermEvent{Kind: EvSignal, Sig: sig}) {
					return
				}
			}
		}
	}
}

// waitReadable waits until inFd or wakeR is readable, or until timeoutMs elapses (-1 = block).
func waitReadable(inFd, wakeR int, timeoutMs int) (inReady bool, wakeReady bool, err error) {
	var rset syscall.FdSet
	fdSetBit(&rset, inFd)
	fdSetBit(&rset, wakeR)
	nfds := inFd
	if wakeR > nfds {
		nfds = wakeR
	}
	nfds++

	var tv *syscall.Timeval
	if timeoutMs >= 0 {
		t := syscall.Timeval{
			Sec:  int64(timeoutMs / 1000),
			Usec: int32((timeoutMs % 1000) * 1000),
		}
		tv = &t
	}
	err = syscall.Select(nfds, &rset, nil, nil, tv)
	if err != nil {
		if errors.Is(err, syscall.EINTR) {
			return false, false, nil
		}
		return false, false, err
	}
	return fdIsSet(&rset, inFd), fdIsSet(&rset, wakeR), nil
}

func fdSetBit(set *syscall.FdSet, fd int) {
	if fd < 0 {
		return
	}
	idx := fd / 32
	if idx >= len(set.Bits) {
		return
	}
	set.Bits[idx] |= int32(1 << uint(fd%32))
}

func fdIsSet(set *syscall.FdSet, fd int) bool {
	if fd < 0 {
		return false
	}
	idx := fd / 32
	if idx >= len(set.Bits) {
		return false
	}
	return (set.Bits[idx] & int32(1<<uint(fd%32))) != 0
}

func (t *Terminal) inputLoop() {
	defer t.wg.Done()

	type readChunk struct {
		data []byte
		eof  bool
	}
	rawCh := make(chan readChunk, 16)
	t.wg.Add(1)
	go func() {
		defer t.wg.Done()
		defer close(rawCh)
		readBuf := make([]byte, 4096)
		for {
			inReady, wakeReady, err := waitReadable(t.inFd, t.wakeR, -1)
			if wakeReady {
				var drain [64]byte
				_, _ = syscall.Read(t.wakeR, drain[:])
				return
			}
			if err != nil {
				select {
				case rawCh <- readChunk{eof: true}:
				case <-t.stopCh:
				}
				return
			}
			if !inReady {
				continue
			}
			n, rerr := syscall.Read(t.inFd, readBuf)
			if n > 0 {
				cp := make([]byte, n)
				copy(cp, readBuf[:n])
				select {
				case rawCh <- readChunk{data: cp}:
				case <-t.stopCh:
					return
				}
			}
			if rerr != nil {
				if errors.Is(rerr, syscall.EINTR) || errors.Is(rerr, syscall.EAGAIN) {
					continue
				}
				select {
				case rawCh <- readChunk{eof: true}:
				case <-t.stopCh:
				}
				return
			}
			if n == 0 {
				select {
				case rawCh <- readChunk{eof: true}:
				case <-t.stopCh:
				}
				return
			}
		}
	}()

	var pending []byte
	var escTimer *time.Timer
	var escC <-chan time.Time
	stopTimer := func() {
		if escTimer != nil {
			if !escTimer.Stop() {
				select {
				case <-escTimer.C:
				default:
				}
			}
			escTimer = nil
			escC = nil
		}
	}
	defer stopTimer()

	flushParsed := func(escExpired bool) bool {
		events, consumed, needMore := parseInputBytes(pending, escExpired)
		if consumed > 0 {
			pending = append(pending[:0], pending[consumed:]...)
		}
		for _, ev := range events {
			if !t.sendEvent(ev) {
				return false
			}
		}
		if needMore && !escExpired {
			if escTimer == nil {
				escTimer = time.NewTimer(escTimeout)
				escC = escTimer.C
			}
		} else {
			stopTimer()
		}
		return true
	}

	for {
		select {
		case <-t.stopCh:
			return
		case <-escC:
			escTimer = nil
			escC = nil
			if !flushParsed(true) {
				return
			}
		case chunk, ok := <-rawCh:
			if !ok || chunk.eof {
				if len(pending) > 0 {
					_ = flushParsed(true)
				}
				_ = t.sendEvent(TermEvent{Kind: EvEOF})
				return
			}
			pending = append(pending, chunk.data...)
			if !flushParsed(false) {
				return
			}
		}
	}
}

// parseInputBytes decodes raw terminal input into TermEvent values.
// When escExpired is false, incomplete ESC/CSI/paste sequences stop and set needMoreEsc=true.
func parseInputBytes(buf []byte, escExpired bool) (events []TermEvent, consumed int, needMoreEsc bool) {
	i := 0
	n := len(buf)
	for i < n {
		b := buf[i]

		// ESC sequence or standalone Esc.
		if b == 0x1b {
			ev, adv, emit, wait := parseEscapeSeq(buf[i:], escExpired)
			if wait {
				return events, i, true
			}
			if emit {
				events = append(events, ev)
			}
			i += adv
			continue
		}

		// Control bytes & ASCII.
		if b < 0x80 {
			switch b {
			case '\r', '\n':
				events = append(events, TermEvent{Kind: EvKey, Key: KeyEnter})
			case '\t':
				events = append(events, TermEvent{Kind: EvKey, Key: KeyTab})
			case 0x7f, 0x08:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyBackspace})
			case 0x01:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlA, Ctrl: true})
			case 0x03:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlC, Ctrl: true})
			case 0x04:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlD, Ctrl: true})
			case 0x05:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlE, Ctrl: true})
			case 0x0b:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlK, Ctrl: true})
			case 0x0c:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlL, Ctrl: true})
			case 0x11:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlQ, Ctrl: true})
			case 0x12:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlR, Ctrl: true})
			case 0x15:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlU, Ctrl: true})
			case 0x17:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlW, Ctrl: true})
			case 0x18:
				events = append(events, TermEvent{Kind: EvKey, Key: KeyCtrlX, Ctrl: true})
			default:
				if b >= 0x20 {
					events = append(events, TermEvent{Kind: EvKey, Key: KeyRune, Rune: rune(b)})
				}
			}
			i++
			continue
		}

		// Multi-byte UTF-8 sequence.
		if !utf8.FullRune(buf[i:]) {
			if !escExpired && n-i < utf8.UTFMax {
				return events, i, true
			}
			i++
			continue
		}
		r, sz := utf8.DecodeRune(buf[i:])
		if r == utf8.RuneError && sz == 1 {
			i++
			continue
		}
		events = append(events, TermEvent{Kind: EvKey, Key: KeyRune, Rune: r})
		i += sz
	}
	return events, i, false
}

func parseEscapeSeq(seq []byte, escExpired bool) (ev TermEvent, adv int, emit bool, wait bool) {
	if len(seq) == 1 {
		if !escExpired {
			return TermEvent{}, 0, false, true
		}
		return TermEvent{Kind: EvKey, Key: KeyEsc}, 1, true, false
	}

	switch seq[1] {
	case '[':
		return parseCSISeq(seq, escExpired)
	case 'O':
		return parseSS3Seq(seq, escExpired)
	case ']':
		return parseStringSeq(seq, escExpired, true)
	case 'P', '_', '^', 'X':
		// DCS / APC / PM / SOS terminated by ST (\x1b\\).
		return parseStringSeq(seq, escExpired, false)
	case 0x1b:
		// Double ESC: emit first ESC and re-parse from second.
		return TermEvent{Kind: EvKey, Key: KeyEsc}, 1, true, false
	default:
		// Alt+key or unknown 2-byte ESC sequence: swallow cleanly so garbage never leaks.
		return TermEvent{}, 2, false, false
	}
}

func parseSS3Seq(seq []byte, escExpired bool) (TermEvent, int, bool, bool) {
	if len(seq) < 3 {
		if !escExpired {
			return TermEvent{}, 0, false, true
		}
		return TermEvent{}, len(seq), false, false
	}
	var key KeyCode
	switch seq[2] {
	case 'A':
		key = KeyUp
	case 'B':
		key = KeyDown
	case 'C':
		key = KeyRight
	case 'D':
		key = KeyLeft
	case 'H':
		key = KeyHome
	case 'F':
		key = KeyEnd
	default:
		return TermEvent{}, 3, false, false
	}
	return TermEvent{Kind: EvKey, Key: key}, 3, true, false
}

// parseStringSeq consumes an escape string (OSC, DCS, SOS, PM, APC) through its terminator: ST (ESC \\)
// always, and BEL as well when bel is set (OSC). An unterminated string waits for more input until escExpired.
func parseStringSeq(seq []byte, escExpired, bel bool) (TermEvent, int, bool, bool) {
	for i := 2; i < len(seq); i++ {
		if bel && seq[i] == 0x07 {
			return TermEvent{}, i + 1, false, false
		}
		if seq[i] == 0x1b && i+1 < len(seq) && seq[i+1] == '\\' {
			return TermEvent{}, i + 2, false, false
		}
	}
	if !escExpired {
		return TermEvent{}, 0, false, true
	}
	return TermEvent{}, len(seq), false, false
}

var bracketedPasteEnd = []byte("\x1b[201~")

func parseCSISeq(seq []byte, escExpired bool) (TermEvent, int, bool, bool) {
	// Bracketed paste: \x1b[200~ ... \x1b[201~
	if bytes.HasPrefix(seq, []byte("\x1b[200~")) {
		body := seq[6:]
		idx := bytes.Index(body, bracketedPasteEnd)
		if idx < 0 {
			if !escExpired {
				return TermEvent{}, 0, false, true
			}
			// Timeout while paste still open: deliver what arrived so input does not stall.
			return TermEvent{Kind: EvPaste, Text: string(body)}, len(seq), true, false
		}
		text := string(body[:idx])
		return TermEvent{Kind: EvPaste, Text: text}, 6 + idx + len(bracketedPasteEnd), true, false
	}
	// Could still be typing prefix of \x1b[200~
	if len(seq) < 6 && bytes.HasPrefix([]byte("\x1b[200~"), seq) {
		if !escExpired {
			return TermEvent{}, 0, false, true
		}
		return TermEvent{}, len(seq), false, false
	}

	// Scan CSI parameters (0x30-0x3f) and intermediates (0x20-0x2f) until final byte (0x40-0x7e).
	pos := 2
	for pos < len(seq) {
		c := seq[pos]
		if c >= 0x40 && c <= 0x7e {
			break
		}
		if c < 0x20 || c > 0x3f {
			// Malformed CSI: consume up to and including this byte.
			return TermEvent{}, pos + 1, false, false
		}
		pos++
	}
	if pos >= len(seq) {
		if !escExpired {
			return TermEvent{}, 0, false, true
		}
		return TermEvent{}, len(seq), false, false
	}

	final := seq[pos]
	params := string(seq[2:pos])
	adv := pos + 1

	// SGR mouse: \x1b[<b;x;yM or \x1b[<b;x;ym
	if len(params) > 0 && params[0] == '<' && (final == 'M' || final == 'm') {
		ev, ok := parseSGRMouse(params[1:], final)
		return ev, adv, ok, false
	}

	// Legacy X10 mouse \x1b[M followed by 3 raw bytes (consume safely if ever received).
	if params == "" && final == 'M' {
		if len(seq) < adv+3 {
			if !escExpired {
				return TermEvent{}, 0, false, true
			}
			return TermEvent{}, len(seq), false, false
		}
		return TermEvent{}, adv + 3, false, false
	}

	// Decode modifier if CSI has 1;modX or code;mod~ form.
	mod := parseCSIModifier(params)
	shift := mod > 0 && ((mod-1)&1) != 0
	ctrl := mod > 0 && ((mod-1)&4) != 0

	switch final {
	case 'A':
		return TermEvent{Kind: EvKey, Key: KeyUp, Shift: shift, Ctrl: ctrl}, adv, true, false
	case 'B':
		return TermEvent{Kind: EvKey, Key: KeyDown, Shift: shift, Ctrl: ctrl}, adv, true, false
	case 'C':
		return TermEvent{Kind: EvKey, Key: KeyRight, Shift: shift, Ctrl: ctrl}, adv, true, false
	case 'D':
		return TermEvent{Kind: EvKey, Key: KeyLeft, Shift: shift, Ctrl: ctrl}, adv, true, false
	case 'H':
		return TermEvent{Kind: EvKey, Key: KeyHome, Shift: shift, Ctrl: ctrl}, adv, true, false
	case 'F':
		return TermEvent{Kind: EvKey, Key: KeyEnd, Shift: shift, Ctrl: ctrl}, adv, true, false
	case 'Z':
		return TermEvent{Kind: EvKey, Key: KeyShiftTab, Shift: true}, adv, true, false
	case '~':
		code := parseCSIFirstInt(params)
		switch code {
		case 1, 7:
			return TermEvent{Kind: EvKey, Key: KeyHome, Shift: shift, Ctrl: ctrl}, adv, true, false
		case 3:
			return TermEvent{Kind: EvKey, Key: KeyDelete, Shift: shift, Ctrl: ctrl}, adv, true, false
		case 4, 8:
			return TermEvent{Kind: EvKey, Key: KeyEnd, Shift: shift, Ctrl: ctrl}, adv, true, false
		case 5:
			return TermEvent{Kind: EvKey, Key: KeyPgUp, Shift: shift, Ctrl: ctrl}, adv, true, false
		case 6:
			return TermEvent{Kind: EvKey, Key: KeyPgDn, Shift: shift, Ctrl: ctrl}, adv, true, false
		}
	}

	// Unknown CSI sequence: consume cleanly without leaking bytes.
	return TermEvent{}, adv, false, false
}

func parseCSIFirstInt(params string) int {
	if params == "" {
		return 0
	}
	end := 0
	for end < len(params) && params[end] >= '0' && params[end] <= '9' {
		end++
	}
	if end == 0 {
		return 0
	}
	v, _ := strconv.Atoi(params[:end])
	return v
}

func parseCSIModifier(params string) int {
	semi := -1
	for i := 0; i < len(params); i++ {
		if params[i] == ';' {
			semi = i
			break
		}
	}
	if semi < 0 || semi+1 >= len(params) {
		return 0
	}
	rest := params[semi+1:]
	end := 0
	for end < len(rest) && rest[end] >= '0' && rest[end] <= '9' {
		end++
	}
	if end == 0 {
		return 0
	}
	v, _ := strconv.Atoi(rest[:end])
	return v
}

func parseSGRMouse(params string, term byte) (TermEvent, bool) {
	// Format: b;x;y
	parts := [3]int{}
	partIdx := 0
	start := 0
	for i := 0; i <= len(params); i++ {
		if i == len(params) || params[i] == ';' {
			if partIdx >= 3 {
				return TermEvent{}, false
			}
			v, err := strconv.Atoi(params[start:i])
			if err != nil {
				return TermEvent{}, false
			}
			parts[partIdx] = v
			partIdx++
			start = i + 1
		}
	}
	if partIdx != 3 {
		return TermEvent{}, false
	}
	b, x, y := parts[0], parts[1], parts[2]
	shift := (b & 4) != 0
	ctrl := (b & 16) != 0
	ev := TermEvent{
		Kind:  EvMouse,
		X:     x - 1,
		Y:     y - 1,
		Shift: shift,
		Ctrl:  ctrl,
	}

	// Wheel events have bit 64 set.
	if (b & 64) != 0 {
		switch b & 3 {
		case 0:
			ev.Mouse = MouseWheelUp
			return ev, true
		case 1:
			ev.Mouse = MouseWheelDown
			return ev, true
		default:
			return TermEvent{}, false
		}
	}

	// Motion events have bit 32 set (and not wheel): ignore cleanly.
	if (b & 32) != 0 {
		return TermEvent{}, false
	}

	btn := b & 3
	if term == 'M' && btn == 0 {
		ev.Mouse = MousePress
		return ev, true
	}
	if term == 'm' && (btn == 0 || btn == 3) {
		ev.Mouse = MouseRelease
		return ev, true
	}
	return TermEvent{}, false
}
