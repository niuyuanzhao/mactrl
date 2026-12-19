// Background job name follower keeping jobs/<id>/state.json aligned with newest agent-name records.
package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const (
	jobNameChunkSize     = 256 << 10
	jobNameMaxWrites     = 3
	jobNameKeepNames     = 64
	jobNameSchemaVersion = 2
)

var (
	agentNameHead     = []byte(`{"type":"agent-name"`)
	errDigestMismatch = errors.New("on-disk digest does not match expected precondition")
)

type jobNameLogFn func(event string, fields map[string]any)

type jobMemory struct {
	SchemaV int                         `json:"schema_v,omitempty"`
	Jobs    map[string]*jobMemoryRecord `json:"jobs"`
}

type jobMemoryRecord struct {
	Session    string   `json:"session"`
	Transcript string   `json:"transcript,omitempty"`
	Offset     *int64   `json:"offset,omitempty"`
	FromZero   bool     `json:"from_zero,omitempty"`
	Names      []string `json:"names,omitempty"`
	Tried      []any    `json:"tried,omitempty"`
}

type orderedJSONField struct {
	key string
	val any
}

type orderedJSONObject struct {
	fields []orderedJSONField
}

func (o *orderedJSONObject) get(key string) (any, bool) {
	for _, f := range o.fields {
		if f.key == key {
			return f.val, true
		}
	}
	return nil, false
}

func (o *orderedJSONObject) set(key string, val any) {
	for i := range o.fields {
		if o.fields[i].key == key {
			o.fields[i].val = val
			return
		}
	}
	o.fields = append(o.fields, orderedJSONField{key: key, val: val})
}

func (o *orderedJSONObject) cloneWithName(name string) *orderedJSONObject {
	copied := &orderedJSONObject{fields: make([]orderedJSONField, len(o.fields))}
	copy(copied.fields, o.fields)
	copied.set("name", name)
	return copied
}

func defaultJobNamesStatePath(stateDir string) string {
	return filepath.Join(stateDir, "job-names.json")
}

func canonicalUUID(raw string) (string, bool) {
	s := strings.TrimSpace(raw)
	if strings.HasPrefix(s, "urn:uuid:") || strings.HasPrefix(s, "URN:UUID:") {
		s = s[9:]
	}
	if len(s) >= 2 && s[0] == '{' && s[len(s)-1] == '}' {
		s = s[1 : len(s)-1]
	}
	var hexBuf [32]byte
	n := 0
	for i := 0; i < len(s); i++ {
		c := s[i]
		if c == '-' {
			continue
		}
		if n >= 32 {
			return "", false
		}
		switch {
		case c >= '0' && c <= '9':
			hexBuf[n] = c
		case c >= 'a' && c <= 'f':
			hexBuf[n] = c
		case c >= 'A' && c <= 'F':
			hexBuf[n] = c - 'A' + 'a'
		default:
			return "", false
		}
		n++
	}
	if n != 32 {
		return "", false
	}
	h := string(hexBuf[:])
	return h[0:8] + "-" + h[8:12] + "-" + h[12:16] + "-" + h[16:20] + "-" + h[20:32], true
}

func parseOrderedJSONValue(dec *json.Decoder, firstTok json.Token) (any, error) {
	switch tok := firstTok.(type) {
	case json.Delim:
		switch tok {
		case '{':
			obj := &orderedJSONObject{}
			for dec.More() {
				keyTok, err := dec.Token()
				if err != nil {
					return nil, err
				}
				key, ok := keyTok.(string)
				if !ok {
					return nil, errors.New("expected string object key")
				}
				valTok, err := dec.Token()
				if err != nil {
					return nil, err
				}
				val, err := parseOrderedJSONValue(dec, valTok)
				if err != nil {
					return nil, err
				}
				obj.set(key, val)
			}
			endTok, err := dec.Token()
			if err != nil {
				return nil, err
			}
			if endDelim, ok := endTok.(json.Delim); !ok || endDelim != '}' {
				return nil, errors.New("expected closing brace")
			}
			return obj, nil
		case '[':
			arr := make([]any, 0)
			for dec.More() {
				elemTok, err := dec.Token()
				if err != nil {
					return nil, err
				}
				elem, err := parseOrderedJSONValue(dec, elemTok)
				if err != nil {
					return nil, err
				}
				arr = append(arr, elem)
			}
			endTok, err := dec.Token()
			if err != nil {
				return nil, err
			}
			if endDelim, ok := endTok.(json.Delim); !ok || endDelim != ']' {
				return nil, errors.New("expected closing bracket")
			}
			return arr, nil
		default:
			return nil, errors.New("unexpected delimiter")
		}
	default:
		return tok, nil
	}
}

func parseOrderedJSONObject(raw []byte) (*orderedJSONObject, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	tok, err := dec.Token()
	if err != nil {
		return nil, err
	}
	val, err := parseOrderedJSONValue(dec, tok)
	if err != nil {
		return nil, err
	}
	obj, ok := val.(*orderedJSONObject)
	if !ok {
		return nil, errors.New("top-level JSON value must be an object")
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, errors.New("trailing JSON data")
	}
	return obj, nil
}

func marshalPythonJSONString(buf *bytes.Buffer, s string) {
	buf.WriteByte('"')
	for _, r := range s {
		switch r {
		case '"':
			buf.WriteString(`\"`)
		case '\\':
			buf.WriteString(`\\`)
		case '\b':
			buf.WriteString(`\b`)
		case '\f':
			buf.WriteString(`\f`)
		case '\n':
			buf.WriteString(`\n`)
		case '\r':
			buf.WriteString(`\r`)
		case '\t':
			buf.WriteString(`\t`)
		default:
			if r < 0x20 {
				fmt.Fprintf(buf, `\u%04x`, r)
			} else {
				buf.WriteRune(r)
			}
		}
	}
	buf.WriteByte('"')
}

func writePythonJSONValue(buf *bytes.Buffer, v any, indent, depth int) error {
	switch val := v.(type) {
	case nil:
		buf.WriteString("null")
	case bool:
		if val {
			buf.WriteString("true")
		} else {
			buf.WriteString("false")
		}
	case json.Number:
		buf.WriteString(val.String())
	case float64:
		buf.WriteString(strconv.FormatFloat(val, 'f', -1, 64))
	case int:
		buf.WriteString(strconv.Itoa(val))
	case int64:
		buf.WriteString(strconv.FormatInt(val, 10))
	case string:
		marshalPythonJSONString(buf, val)
	case []any:
		if len(val) == 0 {
			buf.WriteString("[]")
			return nil
		}
		buf.WriteByte('[')
		for i, elem := range val {
			if i > 0 {
				buf.WriteByte(',')
			}
			if indent > 0 {
				buf.WriteByte('\n')
				for j := 0; j < (depth+1)*indent; j++ {
					buf.WriteByte(' ')
				}
			} else if i > 0 {
				buf.WriteByte(' ')
			}
			if err := writePythonJSONValue(buf, elem, indent, depth+1); err != nil {
				return err
			}
		}
		if indent > 0 {
			buf.WriteByte('\n')
			for j := 0; j < depth*indent; j++ {
				buf.WriteByte(' ')
			}
		}
		buf.WriteByte(']')
	case *orderedJSONObject:
		if len(val.fields) == 0 {
			buf.WriteString("{}")
			return nil
		}
		buf.WriteByte('{')
		for i, f := range val.fields {
			if i > 0 {
				buf.WriteByte(',')
			}
			if indent > 0 {
				buf.WriteByte('\n')
				for j := 0; j < (depth+1)*indent; j++ {
					buf.WriteByte(' ')
				}
			} else if i > 0 {
				buf.WriteByte(' ')
			}
			marshalPythonJSONString(buf, f.key)
			buf.WriteString(": ")
			if err := writePythonJSONValue(buf, f.val, indent, depth+1); err != nil {
				return err
			}
		}
		if indent > 0 {
			buf.WriteByte('\n')
			for j := 0; j < depth*indent; j++ {
				buf.WriteByte(' ')
			}
		}
		buf.WriteByte('}')
	default:
		return fmt.Errorf("unsupported JSON value type %T", v)
	}
	return nil
}

func marshalOrderedPythonJSON(obj *orderedJSONObject, indent int) ([]byte, error) {
	var buf bytes.Buffer
	if err := writePythonJSONValue(&buf, obj, indent, 0); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

func sha256HexBytes(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func withFileLock(lockPath string, fn func() error) error {
	if err := os.MkdirAll(filepath.Dir(lockPath), 0o755); err != nil {
		return err
	}
	fd, err := syscall.Open(lockPath, syscall.O_CREAT|syscall.O_RDWR|syscall.O_NOFOLLOW, 0o600)
	if err != nil {
		return err
	}
	defer func() { _ = syscall.Close(fd) }()

	var st syscall.Stat_t
	if err := syscall.Fstat(fd, &st); err != nil {
		return err
	}
	if st.Mode&syscall.S_IFMT != syscall.S_IFREG {
		return errors.New("lock path must be a regular file")
	}
	if err := syscall.Flock(fd, syscall.LOCK_EX); err != nil {
		return err
	}
	defer func() { _ = syscall.Flock(fd, syscall.LOCK_UN) }()
	return fn()
}

func fsyncDir(dir string) {
	fd, err := syscall.Open(dir, syscall.O_RDONLY, 0)
	if err != nil {
		return
	}
	defer func() { _ = syscall.Close(fd) }()
	_ = syscall.Fsync(fd)
}

func writeFileAtomicMode(target string, data []byte, mode os.FileMode) error {
	parent := filepath.Dir(target)
	if err := os.MkdirAll(parent, 0o755); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(parent, "."+filepath.Base(target)+".*.tmp")
	if err != nil {
		return err
	}
	tmpPath := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpPath)
		}
	}()

	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return err
	}
	if mode != 0 {
		if err := tmp.Chmod(mode); err != nil {
			_ = tmp.Close()
			return err
		}
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpPath, target); err != nil {
		return err
	}
	cleanup = false
	fsyncDir(parent)
	return nil
}

func writeFileLockedCAS(target string, data []byte, mode os.FileMode, expectedDigest string, alreadyLocked bool) error {
	execWrite := func() error {
		if expectedDigest != "" {
			curBytes, err := os.ReadFile(target)
			if err != nil {
				if os.IsNotExist(err) {
					return errDigestMismatch
				}
				return err
			}
			if sha256HexBytes(curBytes) != expectedDigest {
				return errDigestMismatch
			}
		}
		return writeFileAtomicMode(target, data, mode)
	}
	if alreadyLocked {
		return execWrite()
	}
	lockPath := filepath.Join(filepath.Dir(target), "."+filepath.Base(target)+".lock")
	return withFileLock(lockPath, execWrite)
}

func extractAgentNamesInChunk(data []byte, session string) []string {
	var found []string
	for _, line := range bytes.Split(data, []byte{'\n'}) {
		if !bytes.HasPrefix(line, agentNameHead) {
			continue
		}
		var record map[string]any
		if err := json.Unmarshal(line, &record); err != nil || record == nil {
			continue
		}
		recType, _ := record["type"].(string)
		recSession, _ := record["sessionId"].(string)
		name, ok := record["agentName"].(string)
		if recType == "agent-name" && recSession == session && ok && strings.TrimSpace(name) != "" {
			found = append(found, name)
		}
	}
	return found
}

func scanTranscriptAgentNames(path string, start, size int64, session string) ([]string, int64, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, start, err
	}
	defer f.Close()

	if _, err := f.Seek(start, io.SeekStart); err != nil {
		return nil, start, err
	}
	var found []string
	offset := start
	pos := start
	var carry []byte
	buf := make([]byte, jobNameChunkSize)
	for pos < size {
		want := int64(jobNameChunkSize)
		if rem := size - pos; rem < want {
			want = rem
		}
		n, readErr := f.Read(buf[:want])
		if n == 0 {
			if readErr == nil || errors.Is(readErr, io.EOF) {
				break
			}
			return found, offset, readErr
		}
		pos += int64(n)
		var data []byte
		if len(carry) > 0 {
			data = make([]byte, len(carry)+n)
			copy(data, carry)
			copy(data[len(carry):], buf[:n])
		} else {
			data = buf[:n]
		}
		cut := bytes.LastIndexByte(data, '\n') + 1
		if cut == 0 {
			carry = append([]byte(nil), data...)
			if readErr != nil && !errors.Is(readErr, io.EOF) {
				return found, offset, readErr
			}
			continue
		}
		chunk := data[:cut]
		carry = append([]byte(nil), data[cut:]...)
		offset += int64(cut)
		if bytes.Contains(chunk, agentNameHead) {
			found = append(found, extractAgentNamesInChunk(chunk, session)...)
		}
		if readErr != nil {
			if errors.Is(readErr, io.EOF) {
				break
			}
			return found, offset, readErr
		}
	}
	return found, offset, nil
}

func catchUpJobRecord(resolver *TitleResolver, session string, record *jobMemoryRecord, rebuild bool) error {
	transcript := ""
	if record.Transcript != "" && isRegularFile(record.Transcript) {
		transcript = record.Transcript
	}
	if transcript == "" {
		found := resolver.findTranscript(session)
		if found == "" {
			return nil
		}
		transcript = found
		record.Transcript = found
	}
	info, err := os.Stat(transcript)
	if err != nil {
		return err
	}
	size := info.Size()
	var start int64
	if rebuild || record.Offset == nil || size < *record.Offset || !record.FromZero {
		start = 0
		record.Names = []string{}
		record.FromZero = true
	} else {
		start = *record.Offset
	}
	if size <= start {
		off := start
		record.Offset = &off
		return nil
	}
	foundNames, newOffset, err := scanTranscriptAgentNames(transcript, start, size, session)
	if err != nil {
		return err
	}
	record.Offset = &newOffset
	seen := make(map[string]bool, len(record.Names)+len(foundNames))
	for _, existing := range record.Names {
		seen[existing] = true
	}
	for _, name := range foundNames {
		if !seen[name] {
			seen[name] = true
			record.Names = append(record.Names, name)
		}
	}
	if len(record.Names) > jobNameKeepNames {
		record.Names = append([]string(nil), record.Names[len(record.Names)-jobNameKeepNames:]...)
	}
	return nil
}

func renameJobStateFile(path string, raw []byte, state *orderedJSONObject, name string) (bool, error) {
	canonical, err := marshalOrderedPythonJSON(state, 2)
	if err != nil || !bytes.Equal(canonical, raw) {
		return false, errors.New("state_format_unrecognized")
	}
	updated, err := marshalOrderedPythonJSON(state.cloneWithName(name), 2)
	if err != nil {
		return false, err
	}
	info, err := os.Stat(path)
	if err != nil {
		return false, err
	}
	mode := info.Mode().Perm()
	err = writeFileLockedCAS(path, updated, mode, sha256HexBytes(raw), false)
	if errors.Is(err, errDigestMismatch) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return true, nil
}

func parseTriedPair(tried []any) (string, int) {
	if len(tried) < 2 {
		return "", 0
	}
	name, _ := tried[0].(string)
	switch v := tried[1].(type) {
	case int:
		return name, v
	case int64:
		return name, int(v)
	case float64:
		return name, int(v)
	case json.Number:
		if n, err := v.Int64(); err == nil {
			return name, int(n)
		}
	}
	return name, 0
}

func followJobNames(claudeDir string, memory *jobMemory, dryRun bool, emit jobNameLogFn) *jobMemory {
	if memory == nil {
		memory = &jobMemory{}
	}
	if memory.Jobs == nil {
		memory.Jobs = make(map[string]*jobMemoryRecord)
	}
	if emit == nil {
		emit = func(string, map[string]any) {}
	}
	resolver := newTitleResolver(claudeDir)
	rebuild := memory.SchemaV != jobNameSchemaVersion
	present := make(map[string]bool)

	matches, _ := filepath.Glob(filepath.Join(claudeDir, "jobs", "*", "state.json"))
	sort.Strings(matches)
	for _, path := range matches {
		job := filepath.Base(filepath.Dir(path))
		linfo, err := os.Lstat(path)
		if err != nil || linfo.Mode()&os.ModeSymlink != 0 {
			continue
		}
		raw, err := os.ReadFile(path)
		if err != nil {
			continue
		}
		state, err := parseOrderedJSONObject(raw)
		if err != nil {
			continue
		}
		rawSessionVal, hasSession := state.get("sessionId")
		if !hasSession || rawSessionVal == nil {
			continue
		}
		rawSessionStr, ok := rawSessionVal.(string)
		if !ok {
			continue
		}
		session, ok := canonicalUUID(rawSessionStr)
		if !ok {
			continue
		}
		present[job] = true
		record := memory.Jobs[job]
		if record == nil || record.Session != session {
			record = &jobMemoryRecord{Session: session}
			memory.Jobs[job] = record
		}
		if err := catchUpJobRecord(resolver, session, record, rebuild); err != nil {
			continue
		}

		nameSourceVal, _ := state.get("nameSource")
		nameSource, _ := nameSourceVal.(string)
		currentVal, _ := state.get("name")
		current, currentIsStr := currentVal.(string)
		if nameSource != "auto" || !currentIsStr || current == "" {
			continue
		}
		if len(record.Names) == 0 || record.Names[len(record.Names)-1] == current {
			continue
		}
		newest := record.Names[len(record.Names)-1]
		triedName, count := parseTriedPair(record.Tried)
		if triedName != newest {
			count = 0
		}
		if count >= jobNameMaxWrites {
			if count == jobNameMaxWrites {
				emit("gave_up", map[string]any{
					"job":    job,
					"name":   newest,
					"was":    current,
					"writes": count,
				})
				record.Tried = []any{newest, count + 1}
			}
			continue
		}
		if dryRun {
			emit("would_rename", map[string]any{
				"job":  job,
				"name": newest,
				"was":  current,
			})
			continue
		}
		written, err := renameJobStateFile(path, raw, state, newest)
		if err != nil {
			record.Tried = []any{newest, count + 1}
			emit("rename_failed", map[string]any{
				"job":   job,
				"error": err.Error(),
			})
			continue
		}
		if written {
			record.Tried = []any{newest, count + 1}
			emit("renamed", map[string]any{
				"job":  job,
				"name": newest,
				"was":  current,
			})
		}
	}

	for job := range memory.Jobs {
		if !present[job] {
			delete(memory.Jobs, job)
		}
	}
	if !dryRun {
		memory.SchemaV = jobNameSchemaVersion
	}
	return memory
}

func loadJobMemory(path string) *jobMemory {
	raw, err := os.ReadFile(path)
	if err != nil {
		return &jobMemory{Jobs: make(map[string]*jobMemoryRecord)}
	}
	var mem jobMemory
	if err := json.Unmarshal(raw, &mem); err != nil {
		return &jobMemory{Jobs: make(map[string]*jobMemoryRecord)}
	}
	if mem.Jobs == nil {
		mem.Jobs = make(map[string]*jobMemoryRecord)
	}
	return &mem
}

func marshalNoHTMLEscape(v any) ([]byte, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		return nil, err
	}
	out := buf.Bytes()
	if len(out) > 0 && out[len(out)-1] == '\n' {
		out = out[:len(out)-1]
	}
	return out, nil
}

func appendJobNameLog(logPath string, line []byte) error {
	fd, err := syscall.Open(logPath, syscall.O_WRONLY|syscall.O_CREAT|syscall.O_APPEND|syscall.O_NOFOLLOW, 0o600)
	if err != nil {
		return err
	}
	f := os.NewFile(uintptr(fd), logPath)
	defer f.Close()
	_, err = f.Write(append(line, '\n'))
	return err
}

func runJobNameFollower(claudeDir, statePath string, dryRun bool) int {
	logPath := filepath.Join(filepath.Dir(statePath), "job-names.log")
	emit := func(event string, fields map[string]any) {
		payload := make(map[string]any, len(fields)+2)
		payload["at"] = time.Now().Format("2006-01-02T15:04:05")
		payload["event"] = event
		for k, v := range fields {
			payload[k] = v
		}
		line, err := marshalNoHTMLEscape(payload)
		if err != nil {
			return
		}
		if dryRun {
			_, _ = os.Stdout.Write(append(line, '\n'))
			return
		}
		_ = appendJobNameLog(logPath, line)
	}

	if dryRun {
		followJobNames(claudeDir, loadJobMemory(statePath), true, emit)
		return 0
	}

	if err := os.MkdirAll(filepath.Dir(statePath), 0o700); err != nil {
		return 1
	}
	lockPath := statePath + ".lock"
	err := withFileLock(lockPath, func() error {
		prevRaw, prevErr := os.ReadFile(statePath)
		mem := followJobNames(claudeDir, loadJobMemory(statePath), false, emit)
		encoded, err := marshalNoHTMLEscape(mem)
		if err != nil {
			return err
		}
		if prevErr == nil && bytes.Equal(prevRaw, encoded) {
			return nil
		}
		return writeFileLockedCAS(statePath, encoded, 0o600, "", true)
	})
	if err != nil {
		return 1
	}
	return 0
}
