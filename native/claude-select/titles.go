// Claude transcript title resolution and tmux tab display-width layout.
package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"unicode"
)

const (
	tailCap            = 1 << 24
	tailStep           = 1 << 18
	cwdMaxLines        = 500
	tabMinCols         = 4
	tabMaxCols         = 13
	storeNameMax       = 200
	interruptedJobName = "Interrupted coding session"
	titleCacheLimit    = 512
)

var (
	uuidJSONLRe   = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl$`)
	nonAlnumRunRe = regexp.MustCompile(`[^a-zA-Z0-9]`)
)

type runeRange struct {
	lo rune
	hi rune
}

// eastAsianWideRanges lists Unicode East_Asian_Width=W|F codepoint intervals
// matching Python's unicodedata.east_asian_width in ("W", "F").
var eastAsianWideRanges = []runeRange{
	{0x1100, 0x115F}, {0x231A, 0x231B}, {0x2329, 0x232A}, {0x23E9, 0x23EC},
	{0x23F0, 0x23F0}, {0x23F3, 0x23F3}, {0x25FD, 0x25FE}, {0x2614, 0x2615},
	{0x2630, 0x2637}, {0x2648, 0x2653}, {0x267F, 0x267F}, {0x268A, 0x268F},
	{0x2693, 0x2693}, {0x26A1, 0x26A1}, {0x26AA, 0x26AB}, {0x26BD, 0x26BE},
	{0x26C4, 0x26C5}, {0x26CE, 0x26CE}, {0x26D4, 0x26D4}, {0x26EA, 0x26EA},
	{0x26F2, 0x26F3}, {0x26F5, 0x26F5}, {0x26FA, 0x26FA}, {0x26FD, 0x26FD},
	{0x2705, 0x2705}, {0x270A, 0x270B}, {0x2728, 0x2728}, {0x274C, 0x274C},
	{0x274E, 0x274E}, {0x2753, 0x2755}, {0x2757, 0x2757}, {0x2795, 0x2797},
	{0x27B0, 0x27B0}, {0x27BF, 0x27BF}, {0x2B1B, 0x2B1C}, {0x2B50, 0x2B50},
	{0x2B55, 0x2B55}, {0x2E80, 0x2E99}, {0x2E9B, 0x2EF3}, {0x2F00, 0x2FD5},
	{0x2FF0, 0x303E}, {0x3041, 0x3096}, {0x3099, 0x30FF}, {0x3105, 0x312F},
	{0x3131, 0x318E}, {0x3190, 0x31E5}, {0x31EF, 0x321E}, {0x3220, 0x3247},
	{0x3250, 0xA48C}, {0xA490, 0xA4C6}, {0xA960, 0xA97C}, {0xAC00, 0xD7A3},
	{0xF900, 0xFAFF}, {0xFE10, 0xFE19}, {0xFE30, 0xFE52}, {0xFE54, 0xFE66},
	{0xFE68, 0xFE6B}, {0xFF01, 0xFF60}, {0xFFE0, 0xFFE6}, {0x16FE0, 0x16FE4},
	{0x16FF0, 0x16FF6}, {0x17000, 0x18CD5}, {0x18CFF, 0x18D1E}, {0x18D80, 0x18DF2},
	{0x1AFF0, 0x1AFF3}, {0x1AFF5, 0x1AFFB}, {0x1AFFD, 0x1AFFE}, {0x1B000, 0x1B122},
	{0x1B132, 0x1B132}, {0x1B150, 0x1B152}, {0x1B155, 0x1B155}, {0x1B164, 0x1B167},
	{0x1B170, 0x1B2FB}, {0x1D300, 0x1D356}, {0x1D360, 0x1D376}, {0x1F004, 0x1F004},
	{0x1F0CF, 0x1F0CF}, {0x1F18E, 0x1F18E}, {0x1F191, 0x1F19A}, {0x1F200, 0x1F202},
	{0x1F210, 0x1F23B}, {0x1F240, 0x1F248}, {0x1F250, 0x1F251}, {0x1F260, 0x1F265},
	{0x1F300, 0x1F320}, {0x1F32D, 0x1F335}, {0x1F337, 0x1F37C}, {0x1F37E, 0x1F393},
	{0x1F3A0, 0x1F3CA}, {0x1F3CF, 0x1F3D3}, {0x1F3E0, 0x1F3F0}, {0x1F3F4, 0x1F3F4},
	{0x1F3F8, 0x1F43E}, {0x1F440, 0x1F440}, {0x1F442, 0x1F4FC}, {0x1F4FF, 0x1F53D},
	{0x1F54B, 0x1F54E}, {0x1F550, 0x1F567}, {0x1F57A, 0x1F57A}, {0x1F595, 0x1F596},
	{0x1F5A4, 0x1F5A4}, {0x1F5FB, 0x1F64F}, {0x1F680, 0x1F6C5}, {0x1F6CC, 0x1F6CC},
	{0x1F6D0, 0x1F6D2}, {0x1F6D5, 0x1F6D8}, {0x1F6DC, 0x1F6DF}, {0x1F6EB, 0x1F6EC},
	{0x1F6F4, 0x1F6FC}, {0x1F7E0, 0x1F7EB}, {0x1F7F0, 0x1F7F0}, {0x1F90C, 0x1F93A},
	{0x1F93C, 0x1F945}, {0x1F947, 0x1F9FF}, {0x1FA70, 0x1FA7C}, {0x1FA80, 0x1FA8A},
	{0x1FA8E, 0x1FAC6}, {0x1FAC8, 0x1FAC8}, {0x1FACD, 0x1FADC}, {0x1FADF, 0x1FAEA},
	{0x1FAEF, 0x1FAF8}, {0x20000, 0x2FFFD}, {0x30000, 0x3FFFD},
}

func isEastAsianWide(r rune) bool {
	if r < 0x1100 {
		return false
	}
	lo, hi := 0, len(eastAsianWideRanges)-1
	for lo <= hi {
		mid := lo + (hi-lo)/2
		rng := eastAsianWideRanges[mid]
		if r < rng.lo {
			hi = mid - 1
		} else if r > rng.hi {
			lo = mid + 1
		} else {
			return true
		}
	}
	return false
}

// charWidth returns the terminal column width for r:
// East Asian wide/fullwidth = 2, combining/control/ZWJ/VS = 0, else 1.
func charWidth(r rune) int {
	if r < 32 || r == 127 || r == 0xFE0F || r == 0xFE0E || r == 0x200D {
		return 0
	}
	if unicode.Is(unicode.Mn, r) || unicode.Is(unicode.Me, r) {
		return 0
	}
	if isEastAsianWide(r) {
		return 2
	}
	return 1
}

// displayWidth returns the terminal column width of s.
func displayWidth(s string) int {
	total := 0
	for _, r := range s {
		total += charWidth(r)
	}
	return total
}

// takeColumns splits s into the longest rune prefix fitting cols columns and the remainder.
func takeColumns(s string, cols int) (string, string) {
	if cols <= 0 || s == "" {
		return "", s
	}
	used := 0
	splitByte := len(s)
	for i, r := range s {
		w := charWidth(r)
		if used+w > cols {
			splitByte = i
			break
		}
		used += w
	}
	return s[:splitByte], s[splitByte:]
}

// padColumns right-pads s with spaces to at least cols display columns.
func padColumns(s string, cols int) string {
	pad := cols - displayWidth(s)
	if pad <= 0 {
		return s
	}
	return s + strings.Repeat(" ", pad)
}

// splitHalves pre-splits a tab label into padded two-row halves for active and inactive tabs.
func splitHalves(name string) (a0, a1, i0, i1 string, k int) {
	bestK, bestN := tabMinCols, -1
	for cand := tabMinCols; cand <= tabMaxCols; cand++ {
		head, rest := takeColumns(name, cand)
		tail, _ := takeColumns(rest, cand)
		shown := len([]rune(head)) + len([]rune(tail))
		if shown > bestN {
			bestN = shown
			bestK = cand
		}
	}
	head, rest := takeColumns(name, bestK)
	tail, _ := takeColumns(rest, bestK)
	ihead, irest := takeColumns(name, tabMinCols)
	itail, _ := takeColumns(irest, tabMinCols)
	return padColumns(head, bestK), padColumns(tail, bestK),
		padColumns(ihead, tabMinCols), padColumns(itail, tabMinCols), bestK
}

// sanitizeTitle replaces ASCII control characters with spaces and trims surrounding whitespace.
func sanitizeTitle(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		if r < 32 || r == 127 {
			b.WriteByte(' ')
		} else {
			b.WriteRune(r)
		}
	}
	return strings.TrimSpace(b.String())
}

// windowLabel converts a session title into a tmux-safe window name capped at two tab rows.
func windowLabel(title string) string {
	label := sanitizeTitle(strings.ReplaceAll(title, "#", string(rune(0xFF03))))
	out, _ := takeColumns(label, 2*tabMaxCols)
	return out
}

// mangleProjectPath returns Claude Code's lossy project store directory name for path.
func mangleProjectPath(path string) string {
	return nonAlnumRunRe.ReplaceAllString(path, "-")
}

func projectStoreDirs(projectsDir, cwd string) []string {
	mangled := mangleProjectPath(cwd)
	if len(mangled) <= storeNameMax {
		return []string{filepath.Join(projectsDir, mangled)}
	}
	prefix := mangled[:storeNameMax] + "-"
	entries, err := os.ReadDir(projectsDir)
	if err != nil {
		return nil
	}
	var out []string
	for _, entry := range entries {
		if strings.HasPrefix(entry.Name(), prefix) {
			out = append(out, filepath.Join(projectsDir, entry.Name()))
		}
	}
	sort.Strings(out)
	return out
}

// headCWD returns the first non-empty "cwd" recorded within the first 500 JSON lines of path.
func headCWD(path string) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()

	reader := bufio.NewReaderSize(f, 64*1024)
	cwdNeedle := []byte(`"cwd"`)
	for i := 0; i < cwdMaxLines; i++ {
		line, readErr := reader.ReadBytes('\n')
		if len(line) > 0 && bytes.Contains(line, cwdNeedle) {
			var record map[string]any
			if err := json.Unmarshal(line, &record); err == nil && record != nil {
				if raw, ok := record["cwd"]; ok && raw != nil {
					if s, ok := raw.(string); ok {
						if s != "" {
							return s
						}
					} else if formatted := strings.TrimSpace(anyToString(raw)); formatted != "" {
						return formatted
					}
				}
			}
		}
		if readErr != nil {
			break
		}
	}
	return ""
}

func anyToString(v any) string {
	switch val := v.(type) {
	case string:
		return val
	case float64:
		return strconv.FormatFloat(val, 'f', -1, 64)
	case bool:
		return strconv.FormatBool(val)
	default:
		return ""
	}
}

func jsonStringField(line []byte, key string) (string, bool) {
	var record map[string]any
	if err := json.Unmarshal(line, &record); err != nil || record == nil {
		return "", false
	}
	raw, ok := record[key]
	if !ok {
		return "", false
	}
	s, ok := raw.(string)
	return s, ok
}

// tailTitlePair tail-reads a transcript in doubling blocks for (effective title, isCustom).
// The newest non-empty customTitle wins; a cleared customTitle ("") falls back to the newest aiTitle.
func tailTitlePair(path string) (string, bool) {
	f, err := os.Open(path)
	if err != nil {
		return "", false
	}
	defer f.Close()

	info, err := f.Stat()
	if err != nil {
		return "", false
	}
	size := info.Size()
	if size <= 0 {
		return "", false
	}

	end := size
	step := int64(tailStep)
	var buf []byte
	hasCT := false
	lastCT := ""
	hasAI := false
	lastAI := ""

	ctNeedle := []byte(`"customTitle"`)
	aiNeedle := []byte(`"aiTitle"`)

	for end > 0 && size-end < tailCap {
		start := end - step
		if start < 0 {
			start = 0
		}
		chunkLen := int(end - start)
		chunk := make([]byte, chunkLen)
		if _, err := f.Seek(start, io.SeekStart); err != nil {
			return "", false
		}
		n, err := io.ReadFull(f, chunk)
		if err != nil && err != io.EOF && err != io.ErrUnexpectedEOF {
			return "", false
		}
		chunk = chunk[:n]
		if len(buf) > 0 {
			combined := make([]byte, len(chunk)+len(buf))
			copy(combined, chunk)
			copy(combined[len(chunk):], buf)
			buf = combined
		} else {
			buf = chunk
		}

		lines := bytes.Split(buf, []byte{'\n'})
		candidates := lines
		if start > 0 && len(lines) > 0 {
			candidates = lines[1:]
		}
		aiAtFront := false
		for idx := len(candidates) - 1; idx >= 0; idx-- {
			line := candidates[idx]
			if !hasCT && bytes.Contains(line, ctNeedle) {
				if custom, ok := jsonStringField(line, "customTitle"); ok {
					hasCT = true
					lastCT = strings.TrimSpace(custom)
				}
			}
			if !hasAI && bytes.Contains(line, aiNeedle) {
				if generated, ok := jsonStringField(line, "aiTitle"); ok {
					trimmed := strings.TrimSpace(generated)
					if trimmed != "" {
						hasAI = true
						lastAI = trimmed
						aiAtFront = idx == 0 && start > 0
					}
				}
			}
			if hasCT && lastCT != "" {
				return lastCT, true
			}
		}
		if hasCT && lastCT == "" && hasAI {
			return lastAI, false
		}
		if hasAI && (hasCT || !aiAtFront) {
			return lastAI, false
		}
		end = start
		step *= 2
	}
	if hasCT && lastCT != "" {
		return lastCT, true
	}
	if hasAI {
		return lastAI, false
	}
	return "", false
}

type jobCacheEntry struct {
	mtime float64
	name  string
}

type titleCacheEntry struct {
	transcript string
	fileMtime  float64
	jobMtime   float64
	resolved   string
}

// TitleResolver resolves Claude session titles with mtime-keyed caches.
// Precedence: non-empty customTitle > job state name (excluding interrupted placeholder) > newest aiTitle > fallback.
type TitleResolver struct {
	projectsDir string
	jobsDir     string

	mu         sync.Mutex
	pathCache  map[string]string
	jobCache   map[string]jobCacheEntry
	titleCache map[string]titleCacheEntry
}

func newTitleResolver(claudeDir string) *TitleResolver {
	return &TitleResolver{
		projectsDir: filepath.Join(claudeDir, "projects"),
		jobsDir:     filepath.Join(claudeDir, "jobs"),
		pathCache:   make(map[string]string),
		jobCache:    make(map[string]jobCacheEntry),
		titleCache:  make(map[string]titleCacheEntry),
	}
}

func fileMtimeSeconds(path string) (float64, bool) {
	info, err := os.Stat(path)
	if err != nil {
		return 0, false
	}
	return float64(info.ModTime().UnixNano()) / 1e9, true
}

func isRegularFile(path string) bool {
	info, err := os.Stat(path)
	return err == nil && !info.IsDir()
}

func (r *TitleResolver) findTranscript(sid string) string {
	if !validSafeSID(sid) {
		return ""
	}
	r.mu.Lock()
	cached := r.pathCache[sid]
	r.mu.Unlock()
	if cached != "" && isRegularFile(cached) {
		return cached
	}
	fname := sid + ".jsonl"
	entries, err := os.ReadDir(r.projectsDir)
	if err != nil {
		return ""
	}
	for _, entry := range entries {
		storePath := filepath.Join(r.projectsDir, entry.Name())
		if !entry.IsDir() && !isDir(storePath) {
			continue
		}
		candidate := filepath.Join(storePath, fname)
		if isRegularFile(candidate) {
			r.mu.Lock()
			if len(r.pathCache) > titleCacheLimit {
				clear(r.pathCache)
			}
			r.pathCache[sid] = candidate
			r.mu.Unlock()
			return candidate
		}
	}
	return ""
}

func (r *TitleResolver) jobTitle(sid string) (string, float64) {
	if !validSafeSID(sid) || len(sid) < 8 {
		return "", 0
	}
	statePath := filepath.Join(r.jobsDir, sid[:8], "state.json")
	mtime, ok := fileMtimeSeconds(statePath)
	if !ok {
		return "", 0
	}
	r.mu.Lock()
	cached, hit := r.jobCache[sid]
	r.mu.Unlock()
	if hit && cached.mtime == mtime {
		if cached.name != "" {
			return cached.name, mtime
		}
		return "", 0
	}

	name := ""
	if raw, err := os.ReadFile(statePath); err == nil {
		var state map[string]any
		if err := json.Unmarshal(raw, &state); err == nil && state != nil {
			if sessionID, ok := state["sessionId"].(string); ok && sessionID == sid {
				if val, ok := state["name"].(string); ok {
					trimmed := strings.TrimSpace(val)
					if trimmed != "" && trimmed != interruptedJobName {
						name = trimmed
					}
				}
			}
		}
	}

	r.mu.Lock()
	if len(r.jobCache) > titleCacheLimit {
		clear(r.jobCache)
	}
	r.jobCache[sid] = jobCacheEntry{mtime: mtime, name: name}
	r.mu.Unlock()
	if name != "" {
		return name, mtime
	}
	return "", 0
}

func (r *TitleResolver) sessionTitle(transcript, sid string) (string, bool) {
	title, isCustom := tailTitlePair(transcript)
	if isCustom && title != "" {
		return title, true
	}
	jobName, _ := r.jobTitle(sid)
	if jobName != "" {
		return jobName, false
	}
	return title, false
}

func (r *TitleResolver) gate(sid string) (transcript, token string, ok bool) {
	transcript = r.findTranscript(sid)
	if transcript == "" {
		return "", "", false
	}
	_, jobMtime := r.jobTitle(sid)
	fileMtime, mtimeOK := fileMtimeSeconds(transcript)
	if !mtimeOK {
		return "", "", false
	}
	fileStr := strconv.FormatFloat(fileMtime, 'f', -1, 64)
	if jobMtime != 0 {
		jobStr := strconv.FormatFloat(jobMtime, 'f', -1, 64)
		return transcript, fileStr + ":" + jobStr, true
	}
	return transcript, fileStr, true
}

func (r *TitleResolver) projectTranscripts(cwd string) []string {
	type timedPath struct {
		mtime int64
		path  string
	}
	var found []timedPath
	for _, store := range projectStoreDirs(r.projectsDir, cwd) {
		entries, err := os.ReadDir(store)
		if err != nil {
			continue
		}
		for _, entry := range entries {
			name := entry.Name()
			if !uuidJSONLRe.MatchString(name) {
				continue
			}
			full := filepath.Join(store, name)
			info, err := os.Stat(full)
			if err != nil {
				continue
			}
			found = append(found, timedPath{mtime: info.ModTime().UnixNano(), path: full})
		}
	}
	sort.Slice(found, func(i, j int) bool {
		if found[i].mtime != found[j].mtime {
			return found[i].mtime > found[j].mtime
		}
		return found[i].path > found[j].path
	})
	out := make([]string, len(found))
	for i, item := range found {
		out[i] = item.path
	}
	return out
}

func (r *TitleResolver) resolve(sid, fallback string) string {
	if sid == "" {
		return fallback
	}
	_, jobMtime := r.jobTitle(sid)
	transcript := r.findTranscript(sid)
	fileMtime := 0.0
	if transcript != "" {
		if m, ok := fileMtimeSeconds(transcript); ok {
			fileMtime = m
		} else {
			transcript = ""
			fileMtime = 0.0
		}
	}

	r.mu.Lock()
	cached, hit := r.titleCache[sid]
	r.mu.Unlock()
	if hit && cached.transcript == transcript && cached.fileMtime == fileMtime && cached.jobMtime == jobMtime {
		if cached.resolved != "" {
			return cached.resolved
		}
		return fallback
	}

	var title string
	if transcript != "" {
		title, _ = r.sessionTitle(transcript, sid)
	} else {
		title, _ = r.jobTitle(sid)
	}
	resolved := sanitizeTitle(title)

	r.mu.Lock()
	if len(r.titleCache) > titleCacheLimit {
		clear(r.titleCache)
	}
	r.titleCache[sid] = titleCacheEntry{
		transcript: transcript,
		fileMtime:  fileMtime,
		jobMtime:   jobMtime,
		resolved:   resolved,
	}
	r.mu.Unlock()

	if resolved != "" {
		return resolved
	}
	return fallback
}
