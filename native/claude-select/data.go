// Data producers for claude-select: projects, sessions, tools, directories, direct agents, and launch ledger.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	projectCWDCandidates = 5
	ledgerProjectLimit   = 200
	ledgerSessionLimit   = 500
	datalessWaitSec      = 10
	ufDatalessFlag       = 0x40000000
	sqlite3Bin           = "/usr/bin/sqlite3"
)

var recordedClaudeModes = map[string]bool{
	"claude-gw":     true,
	"claude-direct": true,
}

func formatAge(seconds float64) string {
	if seconds < 0 {
		seconds = 0
	}
	if seconds < 3600 {
		return fmt.Sprintf("%dm", int(seconds/60))
	}
	if seconds < 86400 {
		return fmt.Sprintf("%dh", int(seconds/3600))
	}
	return fmt.Sprintf("%dd", int(seconds/86400))
}

func normRealpath(path string) string {
	if path == "" {
		return ""
	}
	if resolved, err := filepath.EvalSymlinks(path); err == nil && resolved != "" {
		return filepath.Clean(resolved)
	}
	return filepath.Clean(path)
}

// excludedProjectCWDs returns realpaths of internal working directories hidden from recent projects.
func excludedProjectCWDs(env map[string]string, home string) map[string]bool {
	if env == nil {
		env = envMapFromEnviron()
	}
	if home == "" {
		home = strings.TrimSpace(env["HOME"])
	}
	if home == "" {
		home, _ = os.UserHomeDir()
	}
	cache := filepath.Join(home, "Library", "Caches", "mactrl")
	if v := strings.TrimSpace(env["MACTRL_CACHE_DIR"]); v != "" {
		cache = expandUserPath(v, home)
	}
	pluginCache := filepath.Join(cache, "workspace")
	wsCache := pluginCache
	if v := strings.TrimSpace(env["WORKSPACE_CACHE_DIR"]); v != "" {
		wsCache = expandUserPath(v, home)
	}
	legacySupport := filepath.Join(home, "Library", "Application Support", "workspace")
	candidates := []string{
		filepath.Join(pluginCache, "explain-cwd"),
		filepath.Join(wsCache, "explain-cwd"),
		filepath.Join(legacySupport, "explain-cwd"),
	}
	if explicit := strings.TrimSpace(env["WORKSPACE_EXPLAIN_CWD"]); explicit != "" {
		candidates = append(candidates, expandUserPath(explicit, home))
	}
	out := make(map[string]bool, len(candidates))
	for _, cand := range candidates {
		out[normRealpath(cand)] = true
	}
	return out
}

func launchModesFilePath(stateDir string) string {
	return filepath.Join(stateDir, "claude-select-modes.json")
}

func readLaunchLedgerOrdered(path string) ([]string, map[string][]string, []string, map[string]string) {
	projects, sessions := make(map[string][]string), make(map[string]string)
	var projectOrder, sessionOrder []string
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, projects, nil, sessions
	}
	// Only section lookup is unordered (including last-section-wins for duplicate names).
	// Read entries in wire order so eviction keeps the first valid key position.
	var sections map[string]json.RawMessage
	if err := json.Unmarshal(raw, &sections); err != nil {
		return nil, projects, nil, sessions
	}
	for _, section := range []string{"projects", "sessions"} {
		dec := json.NewDecoder(bytes.NewReader(sections[section]))
		if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
			continue
		}
		for dec.More() {
			tok, err := dec.Token()
			if err != nil {
				break
			}
			key, _ := tok.(string)
			var value any
			if err := dec.Decode(&value); err != nil || key == "" {
				continue
			}
			if section == "sessions" {
				if mode, ok := value.(string); ok && recordedClaudeModes[mode] {
					if _, exists := sessions[key]; !exists {
						sessionOrder = append(sessionOrder, key)
					}
					sessions[key] = mode
				}
				continue
			}
			rawModes, _ := value.([]any)
			seen := make(map[string]bool, len(rawModes))
			var modes []string
			for _, item := range rawModes {
				if mode, ok := item.(string); ok && recordedClaudeModes[mode] && !seen[mode] {
					seen[mode] = true
					modes = append(modes, mode)
				}
			}
			if len(modes) > 0 {
				if _, exists := projects[key]; !exists {
					projectOrder = append(projectOrder, key)
				}
				projects[key] = modes
			}
		}
	}
	return projectOrder, projects, sessionOrder, sessions
}

// loadLaunchModes reads recorded Claude launch modes as ({realpath_cwd: {modes...}}, {sid: mode}).
func loadLaunchModes(stateDir string) (map[string]map[string]bool, map[string]string) {
	if stateDir == "" {
		return map[string]map[string]bool{}, map[string]string{}
	}
	_, rawProjects, _, sessions := readLaunchLedgerOrdered(launchModesFilePath(stateDir))
	projects := make(map[string]map[string]bool, len(rawProjects))
	for cwd, modes := range rawProjects {
		rp := normRealpath(cwd)
		set := projects[rp]
		if set == nil {
			set = make(map[string]bool, len(modes))
			projects[rp] = set
		}
		for _, m := range modes {
			set[m] = true
		}
	}
	return projects, sessions
}

func moveKeyToEnd(order []string, key string) []string {
	idx := -1
	for i, existing := range order {
		if existing == key {
			idx = i
			break
		}
	}
	if idx >= 0 {
		order = append(order[:idx], order[idx+1:]...)
	}
	return append(order, key)
}

func marshalOrderedLedger(projOrder []string, projMap map[string][]string, sessOrder []string, sessMap map[string]string) ([]byte, error) {
	var b bytes.Buffer
	b.WriteString("{\n  \"projects\": {")
	for i, k := range projOrder {
		if i == 0 {
			b.WriteByte('\n')
		} else {
			b.WriteString(",\n")
		}
		kb, err := json.Marshal(k)
		if err != nil {
			return nil, err
		}
		vb, err := json.Marshal(projMap[k])
		if err != nil {
			return nil, err
		}
		b.WriteString("    ")
		b.Write(kb)
		b.WriteString(": ")
		b.Write(vb)
	}
	if len(projOrder) > 0 {
		b.WriteString("\n  ")
	}
	b.WriteString("},\n  \"sessions\": {")
	for i, k := range sessOrder {
		if i == 0 {
			b.WriteByte('\n')
		} else {
			b.WriteString(",\n")
		}
		kb, err := json.Marshal(k)
		if err != nil {
			return nil, err
		}
		vb, err := json.Marshal(sessMap[k])
		if err != nil {
			return nil, err
		}
		b.WriteString("    ")
		b.Write(kb)
		b.WriteString(": ")
		b.Write(vb)
	}
	if len(sessOrder) > 0 {
		b.WriteString("\n  ")
	}
	b.WriteString("}\n}\n")
	return b.Bytes(), nil
}

func writeFileAtomic(path string, data []byte) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, ".tmp-claude-select-*")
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
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpPath, path); err != nil {
		return err
	}
	cleanup = false
	return nil
}

// recordLaunchMode atomically records a Claude gateway/direct launch for cwd and optional sid.
func recordLaunchMode(stateDir, mode, cwd, sid string) {
	if stateDir == "" || !recordedClaudeModes[mode] {
		return
	}
	normCWD := ""
	if cwd != "" {
		normCWD = normRealpath(cwd)
	}
	cleanSID := ""
	if sid != "" && sid != continueLast && sid != resumePicker && validSafeSID(sid) {
		cleanSID = sid
	}
	if normCWD == "" && cleanSID == "" {
		return
	}

	target := launchModesFilePath(stateDir)
	projOrder, projMap, sessOrder, sessMap := readLaunchLedgerOrdered(target)
	changed := false

	if normCWD != "" {
		cur := projMap[normCWD]
		hasMode := false
		for _, m := range cur {
			if m == mode {
				hasMode = true
				break
			}
		}
		if !hasMode {
			projMap[normCWD] = append(cur, mode)
			projOrder = moveKeyToEnd(projOrder, normCWD)
			changed = true
		} else {
			projOrder = moveKeyToEnd(projOrder, normCWD)
		}
	}
	if cleanSID != "" {
		if sessMap[cleanSID] != mode {
			sessMap[cleanSID] = mode
			sessOrder = moveKeyToEnd(sessOrder, cleanSID)
			changed = true
		}
	}

	if !changed && isRegularFile(target) {
		return
	}

	if len(projOrder) > ledgerProjectLimit {
		drop := projOrder[:len(projOrder)-ledgerProjectLimit]
		for _, stale := range drop {
			delete(projMap, stale)
		}
		projOrder = projOrder[len(projOrder)-ledgerProjectLimit:]
	}
	if len(sessOrder) > ledgerSessionLimit {
		drop := sessOrder[:len(sessOrder)-ledgerSessionLimit]
		for _, stale := range drop {
			delete(sessMap, stale)
		}
		sessOrder = sessOrder[len(sessOrder)-ledgerSessionLimit:]
	}

	payload, err := marshalOrderedLedger(projOrder, projMap, sessOrder, sessMap)
	if err != nil {
		return
	}
	_ = writeFileAtomic(target, payload)
}

func execSQLiteJSON(ctx context.Context, args ...string) ([]byte, error) {
	cmd := exec.CommandContext(ctx, sqlite3Bin, args...)
	var stdout bytes.Buffer
	cmd.Stdout = &stdout
	if err := cmd.Run(); err != nil {
		return nil, err
	}
	return bytes.TrimSpace(stdout.Bytes()), nil
}

func runSQLiteJSON(dbPath, query string) ([]byte, error) {
	if !isRegularFile(dbPath) {
		return nil, os.ErrNotExist
	}
	ctx, cancel := context.WithTimeout(context.Background(), sqliteTimeout)
	defer cancel()
	// Fast path: read-only open creates no sidecar files and succeeds on rollback DBs and active WAL DBs.
	out, err := execSQLiteJSON(ctx, "-readonly", "-json", "-cmd", ".timeout 500", dbPath, query)
	if err == nil {
		return out, nil
	}
	// Cleanly-closed WAL databases without a -shm file fail -readonly with SQLITE_CANTOPEN (14);
	// open with PRAGMA query_only=ON so SQLite may initialize -shm while rejecting any writes.
	out, err = execSQLiteJSON(ctx, "-json", "-cmd", ".timeout 500", "-cmd", "PRAGMA query_only = ON;", dbPath, query)
	if err == nil {
		return out, nil
	}
	// Read-only filesystem fallback when no uncheckpointed WAL frames exist.
	if walInfo, walErr := os.Stat(dbPath + "-wal"); errors.Is(walErr, os.ErrNotExist) || (walErr == nil && walInfo.Size() == 0) {
		immURI := (&url.URL{Scheme: "file", Path: dbPath, RawQuery: "mode=ro&immutable=1"}).String()
		return execSQLiteJSON(ctx, "-json", "-cmd", ".timeout 500", immURI, query)
	}
	return nil, err
}

func fileURIToPath(uri string) string {
	if uri == "" {
		return ""
	}
	if strings.HasPrefix(uri, "file://") {
		parsed, err := url.Parse(uri)
		if err != nil {
			return ""
		}
		unescaped, err := url.PathUnescape(parsed.Path)
		if err != nil {
			return parsed.Path
		}
		return unescaped
	}
	return uri
}

func parseFlexibleTimestamp(raw any) float64 {
	switch v := raw.(type) {
	case float64:
		return v
	case int64:
		return float64(v)
	case int:
		return float64(v)
	case json.Number:
		if f, err := v.Float64(); err == nil {
			return f
		}
		return 0
	case string:
		s := strings.TrimSpace(v)
		if s == "" || strings.HasPrefix(s, "0001-01-01") {
			return 0
		}
		if f, err := strconv.ParseFloat(s, 64); err == nil {
			return f
		}
		layouts := []string{
			time.RFC3339Nano,
			time.RFC3339,
			"2006-01-02T15:04:05.999999999",
			"2006-01-02T15:04:05",
			"2006-01-02 15:04:05.999999999Z07:00",
			"2006-01-02 15:04:05Z07:00",
			"2006-01-02 15:04:05.999999999",
			"2006-01-02 15:04:05",
		}
		for _, layout := range layouts {
			if t, err := time.Parse(layout, s); err == nil {
				return float64(t.UnixNano()) / 1e9
			}
		}
		return 0
	default:
		return 0
	}
}

func truncateRunes(s string, maxRunes int) string {
	if maxRunes <= 0 {
		return ""
	}
	count := 0
	for i := range s {
		if count == maxRunes {
			return s[:i]
		}
		count++
	}
	return s
}

func formatDirectMeta(ageSec float64, cwd string, isCWDMatch bool, detail string) string {
	parts := []string{formatAge(ageSec) + " ago"}
	if detail != "" {
		parts = append(parts, detail)
	}
	if !isCWDMatch && cwd != "" {
		trimmed := strings.TrimRight(cwd, "/")
		base := filepath.Base(trimmed)
		if trimmed == "" || base == "" || base == "." {
			base = cwd
		}
		parts = append(parts, base)
	}
	return strings.Join(parts, " · ")
}

type agySQLiteRow struct {
	ConversationID   string `json:"conversation_id"`
	Title            string `json:"title"`
	StepCount        any    `json:"step_count"`
	LastModifiedTime any    `json:"last_modified_time"`
	WorkspaceURIs    string `json:"workspace_uris"`
	AppDataDir       string `json:"app_data_dir"`
}

func anyToInt(v any) (int, bool) {
	switch val := v.(type) {
	case float64:
		return int(val), true
	case int:
		return val, true
	case int64:
		return int(val), true
	case json.Number:
		if i, err := val.Int64(); err == nil {
			return int(i), true
		}
		return 0, false
	default:
		return 0, false
	}
}

func listAgySessions(cwd, home string, limit int, now float64) []DirectSessionInfo {
	if limit <= 0 {
		limit = 12
	}
	if home == "" {
		home, _ = os.UserHomeDir()
	}
	if now <= 0 {
		now = float64(time.Now().UnixNano()) / 1e9
	}

	root := filepath.Join(home, ".gemini", "antigravity-cli")
	dbPath := filepath.Join(root, "conversation_summaries.db")
	if !isRegularFile(dbPath) {
		return []DirectSessionInfo{}
	}

	targetReal := normRealpath(cwd)
	lastForCWD := ""
	if targetReal != "" {
		lastFile := filepath.Join(root, "cache", "last_conversations.json")
		if raw, err := os.ReadFile(lastFile); err == nil {
			var mapping map[string]any
			if err := json.Unmarshal(raw, &mapping); err == nil && mapping != nil {
				for k, v := range mapping {
					if val, ok := v.(string); ok && normRealpath(k) == targetReal {
						lastForCWD = val
						break
					}
				}
			}
		}
	}

	fetchLimit := limit * 4
	if fetchLimit < 40 {
		fetchLimit = 40
	}
	query := fmt.Sprintf(
		"SELECT conversation_id, COALESCE(title, '') AS title, step_count, last_modified_time, "+
			"COALESCE(workspace_uris, '') AS workspace_uris, COALESCE(app_data_dir, '') AS app_data_dir "+
			"FROM conversation_summaries "+
			"WHERE parent_conversation_id = '' AND (app_data_dir = '' OR app_data_dir = 'antigravity-cli') "+
			"ORDER BY last_modified_time DESC LIMIT %d;",
		fetchLimit,
	)

	outBytes, err := runSQLiteJSON(dbPath, query)
	if err != nil || len(outBytes) == 0 {
		return []DirectSessionInfo{}
	}
	var rows []agySQLiteRow
	if err := json.Unmarshal(outBytes, &rows); err != nil {
		return []DirectSessionInfo{}
	}

	results := make([]DirectSessionInfo, 0, len(rows))
	for _, row := range rows {
		cid := row.ConversationID
		if !validSafeSID(cid) {
			continue
		}
		var paths []string
		if row.WorkspaceURIs != "" {
			var parsed []string
			if err := json.Unmarshal([]byte(row.WorkspaceURIs), &parsed); err == nil {
				for _, u := range parsed {
					if p := fileURIToPath(u); p != "" {
						paths = append(paths, p)
					}
				}
			}
		}
		sessionCWD := ""
		if len(paths) > 0 {
			sessionCWD = paths[0]
		}
		isMatch := false
		if targetReal != "" {
			if cid == lastForCWD {
				isMatch = true
			} else {
				for _, p := range paths {
					if normRealpath(p) == targetReal {
						isMatch = true
						break
					}
				}
			}
		}
		updated := parseFlexibleTimestamp(row.LastModifiedTime)
		cleanTitle := truncateRunes(sanitizeTitle(row.Title), 80)
		if cleanTitle == "" {
			short := cid
			if len(short) > 8 {
				short = short[:8]
			}
			cleanTitle = "AGY " + short
		}
		stepText := ""
		if steps, ok := anyToInt(row.StepCount); ok && steps > 0 {
			stepText = ui("direct.steps", "steps", strconv.Itoa(steps))
		}
		age := 0.0
		if updated > 0 {
			age = now - updated
		}
		meta := formatDirectMeta(age, sessionCWD, isMatch, stepText)
		results = append(results, DirectSessionInfo{
			Agent:      "agy",
			SID:        cid,
			Title:      cleanTitle,
			CWD:        sessionCWD,
			UpdatedAt:  updated,
			Meta:       meta,
			IsCWDMatch: isMatch,
		})
	}

	sort.SliceStable(results, func(i, j int) bool {
		if results[i].IsCWDMatch != results[j].IsCWDMatch {
			return results[i].IsCWDMatch
		}
		iLast := lastForCWD != "" && results[i].SID == lastForCWD
		jLast := lastForCWD != "" && results[j].SID == lastForCWD
		if iLast != jLast {
			return iLast
		}
		return results[i].UpdatedAt > results[j].UpdatedAt
	})
	if len(results) > limit {
		return results[:limit]
	}
	return results
}

func newestCodexStateDB(codexDir string) string {
	entries, err := os.ReadDir(codexDir)
	if err != nil {
		return ""
	}
	bestNum := -1
	bestPath := ""
	for _, entry := range entries {
		name := entry.Name()
		if !strings.HasPrefix(name, "state_") || !strings.HasSuffix(name, ".sqlite") {
			continue
		}
		numStr := strings.TrimSuffix(strings.TrimPrefix(name, "state_"), ".sqlite")
		if numStr == "" {
			continue
		}
		n, err := strconv.Atoi(numStr)
		if err != nil || n < 0 {
			continue
		}
		cand := filepath.Join(codexDir, name)
		if !isRegularFile(cand) {
			continue
		}
		if n > bestNum {
			bestNum = n
			bestPath = cand
		}
	}
	if bestPath != "" {
		return bestPath
	}
	fallback := filepath.Join(codexDir, "state.sqlite")
	if isRegularFile(fallback) {
		return fallback
	}
	return ""
}

type codexSQLiteRow struct {
	ID        string `json:"id"`
	CWD       string `json:"cwd"`
	Label     string `json:"label"`
	UpdatedAt any    `json:"updated_at"`
}

func listCodexSessions(cwd, home string, limit int, now float64) []DirectSessionInfo {
	if limit <= 0 {
		limit = 12
	}
	if home == "" {
		home, _ = os.UserHomeDir()
	}
	if now <= 0 {
		now = float64(time.Now().UnixNano()) / 1e9
	}

	dbPath := newestCodexStateDB(filepath.Join(home, ".codex"))
	if dbPath == "" {
		return []DirectSessionInfo{}
	}

	targetReal := normRealpath(cwd)
	fetchLimit := limit * 4
	if fetchLimit < 40 {
		fetchLimit = 40
	}
	query := fmt.Sprintf(
		"SELECT id, COALESCE(cwd, '') AS cwd, "+
			"COALESCE(NULLIF(name,''), NULLIF(title,''), preview, '') AS label, updated_at "+
			"FROM threads WHERE archived = 0 ORDER BY updated_at DESC LIMIT %d;",
		fetchLimit,
	)

	outBytes, err := runSQLiteJSON(dbPath, query)
	if err != nil || len(outBytes) == 0 {
		return []DirectSessionInfo{}
	}
	var rows []codexSQLiteRow
	if err := json.Unmarshal(outBytes, &rows); err != nil {
		return []DirectSessionInfo{}
	}

	results := make([]DirectSessionInfo, 0, len(rows))
	for _, row := range rows {
		sid := row.ID
		if !validSafeSID(sid) {
			continue
		}
		isMatch := targetReal != "" && row.CWD != "" && normRealpath(row.CWD) == targetReal
		updated := parseFlexibleTimestamp(row.UpdatedAt)
		cleanTitle := truncateRunes(sanitizeTitle(row.Label), 80)
		if cleanTitle == "" {
			short := sid
			if len(short) > 8 {
				short = short[:8]
			}
			cleanTitle = "Codex " + short
		}
		age := 0.0
		if updated > 0 {
			age = now - updated
		}
		meta := formatDirectMeta(age, row.CWD, isMatch, "")
		results = append(results, DirectSessionInfo{
			Agent:      "codex",
			SID:        sid,
			Title:      cleanTitle,
			CWD:        row.CWD,
			UpdatedAt:  updated,
			Meta:       meta,
			IsCWDMatch: isMatch,
		})
	}

	sort.SliceStable(results, func(i, j int) bool {
		if results[i].IsCWDMatch != results[j].IsCWDMatch {
			return results[i].IsCWDMatch
		}
		return results[i].UpdatedAt > results[j].UpdatedAt
	})
	if len(results) > limit {
		return results[:limit]
	}
	return results
}

func listDirectSessions(cwd, home string, limit int, now float64) []DirectSessionInfo {
	if limit <= 0 {
		limit = 16
	}
	if now <= 0 {
		now = float64(time.Now().UnixNano()) / 1e9
	}

	var (
		agyItems   []DirectSessionInfo
		codexItems []DirectSessionInfo
		wg         sync.WaitGroup
	)
	wg.Add(2)
	go func() {
		defer wg.Done()
		agyItems = listAgySessions(cwd, home, limit, now)
	}()
	go func() {
		defer wg.Done()
		codexItems = listCodexSessions(cwd, home, limit, now)
	}()
	wg.Wait()

	items := make([]DirectSessionInfo, 0, len(agyItems)+len(codexItems))
	items = append(items, agyItems...)
	items = append(items, codexItems...)
	sort.SliceStable(items, func(i, j int) bool {
		if items[i].IsCWDMatch != items[j].IsCWDMatch {
			return items[i].IsCWDMatch
		}
		return items[i].UpdatedAt > items[j].UpdatedAt
	})
	if len(items) > limit {
		return items[:limit]
	}
	return items
}

func directSessionTitle(agent, sid, home string) string {
	if sid == "" || sid == continueLast || sid == resumePicker || !validSafeSID(sid) {
		return ""
	}
	if home == "" {
		home, _ = os.UserHomeDir()
	}
	switch agent {
	case "agy":
		dbPath := filepath.Join(home, ".gemini", "antigravity-cli", "conversation_summaries.db")
		// sid is validated against safeSIDRe ([0-9A-Za-z][0-9A-Za-z._-]{0,127}), containing no quotes.
		query := fmt.Sprintf(
			"SELECT COALESCE(title, '') AS title FROM conversation_summaries WHERE conversation_id = '%s' LIMIT 1;",
			sid,
		)
		outBytes, err := runSQLiteJSON(dbPath, query)
		if err != nil || len(outBytes) == 0 {
			return ""
		}
		var rows []struct {
			Title string `json:"title"`
		}
		if err := json.Unmarshal(outBytes, &rows); err != nil || len(rows) == 0 {
			return ""
		}
		return truncateRunes(sanitizeTitle(rows[0].Title), 80)

	case "codex":
		dbPath := newestCodexStateDB(filepath.Join(home, ".codex"))
		if dbPath == "" {
			return ""
		}
		query := fmt.Sprintf(
			"SELECT COALESCE(NULLIF(name,''), NULLIF(title,''), preview, '') AS label FROM threads WHERE id = '%s' LIMIT 1;",
			sid,
		)
		outBytes, err := runSQLiteJSON(dbPath, query)
		if err != nil || len(outBytes) == 0 {
			return ""
		}
		var rows []struct {
			Label string `json:"label"`
		}
		if err := json.Unmarshal(outBytes, &rows); err != nil || len(rows) == 0 {
			return ""
		}
		return truncateRunes(sanitizeTitle(rows[0].Label), 80)

	default:
		return ""
	}
}

func claudeStoreModes(claudeDir string, sessions []string, recorded map[string]bool) map[string]bool {
	modes := make(map[string]bool, len(recorded)+1)
	for m := range recorded {
		modes[m] = true
	}
	jobsDir := filepath.Join(claudeDir, "jobs")
	hasJob := false
	if isDir(jobsDir) {
		limit := projectCWDCandidates
		if len(sessions) < limit {
			limit = len(sessions)
		}
		for _, p := range sessions[:limit] {
			base := filepath.Base(p)
			if len(base) <= 6 {
				continue
			}
			sid := base[:len(base)-6]
			if len(sid) >= 8 && isRegularFile(filepath.Join(jobsDir, sid[:8], "state.json")) {
				hasJob = true
				break
			}
		}
	}
	if hasJob || len(modes) == 0 {
		modes["claude-gw"] = true
	}
	return modes
}

func mapKeys(m map[string]bool) []string {
	keys := make([]string, 0, len(m))
	for k, v := range m {
		if v {
			keys = append(keys, k)
		}
	}
	return keys
}

func listProjects(claudeDir string, excluded map[string]bool, includeDirect bool, home, stateDir string, now float64) []ProjectInfo {
	if now <= 0 {
		now = float64(time.Now().UnixNano()) / 1e9
	}
	var projectModes map[string]map[string]bool
	if stateDir != "" && (includeDirect || home != "") {
		projectModes, _ = loadLaunchModes(stateDir)
	}

	var (
		agyDirect   []DirectSessionInfo
		codexDirect []DirectSessionInfo
		directWG    sync.WaitGroup
	)
	if includeDirect {
		directWG.Add(2)
		go func() {
			defer directWG.Done()
			agyDirect = listAgySessions("", home, 100, now)
		}()
		go func() {
			defer directWG.Done()
			codexDirect = listCodexSessions("", home, 100, now)
		}()
	}

	type claudeRow struct {
		mtime float64
		cwd   string
		count int
		sid   string
		modes map[string]bool
	}
	var claudeRows []claudeRow

	projectsBase := filepath.Join(claudeDir, "projects")
	if storeEntries, err := os.ReadDir(projectsBase); err == nil {
		for _, entry := range storeEntries {
			store := filepath.Join(projectsBase, entry.Name())
			if !entry.IsDir() && !isDir(store) {
				continue
			}
			files, err := os.ReadDir(store)
			if err != nil {
				continue
			}
			type timedSession struct {
				mtime float64
				path  string
			}
			var sessList []timedSession
			for _, f := range files {
				name := f.Name()
				if strings.HasPrefix(name, ".") || !strings.HasSuffix(name, ".jsonl") {
					continue
				}
				full := filepath.Join(store, name)
				m, ok := fileMtimeSeconds(full)
				if !ok {
					continue
				}
				sessList = append(sessList, timedSession{mtime: m, path: full})
			}
			if len(sessList) == 0 {
				continue
			}
			sort.Slice(sessList, func(i, j int) bool {
				if sessList[i].mtime != sessList[j].mtime {
					return sessList[i].mtime > sessList[j].mtime
				}
				return sessList[i].path > sessList[j].path
			})
			sessionPaths := make([]string, len(sessList))
			for i, s := range sessList {
				sessionPaths[i] = s.path
			}
			mtime := sessList[0].mtime
			cwd := ""
			newest := sessionPaths[0]
			candLimit := projectCWDCandidates
			if len(sessionPaths) < candLimit {
				candLimit = len(sessionPaths)
			}
			for _, cand := range sessionPaths[:candLimit] {
				if c := headCWD(cand); c != "" {
					cwd = c
					newest = cand
					break
				}
			}
			if cwd == "" || !isDir(cwd) {
				continue
			}
			rp := normRealpath(cwd)
			if excluded[rp] {
				continue
			}
			modes := claudeStoreModes(claudeDir, sessionPaths, projectModes[rp])
			base := filepath.Base(newest)
			sid := ""
			if len(base) > 6 {
				sid = base[:len(base)-6]
			}
			claudeRows = append(claudeRows, claudeRow{
				mtime: mtime,
				cwd:   cwd,
				count: len(sessionPaths),
				sid:   sid,
				modes: modes,
			})
		}
	}

	if !includeDirect {
		sort.SliceStable(claudeRows, func(i, j int) bool {
			return claudeRows[i].mtime > claudeRows[j].mtime
		})
		out := make([]ProjectInfo, 0, len(claudeRows))
		for _, r := range claudeRows {
			out = append(out, ProjectInfo{
				CWD:       r.cwd,
				Meta:      ui("menu.project_meta", "age", formatAge(now-r.mtime), "count", strconv.Itoa(r.count)),
				NewestSID: r.sid,
				Clients:   orderClientModes(mapKeys(r.modes)),
			})
		}
		return out
	}

	directWG.Wait()

	type mergedSlot struct {
		cwd   string
		mtime float64
		count int
		sid   string
		modes map[string]bool
	}
	merged := make(map[string]*mergedSlot)

	mergeEntry := func(rp, cwd string, mtime float64, count int, sid string, modes []string) {
		slot := merged[rp]
		if slot == nil {
			mset := make(map[string]bool, len(modes))
			for _, m := range modes {
				mset[m] = true
			}
			merged[rp] = &mergedSlot{
				cwd:   cwd,
				mtime: mtime,
				count: count,
				sid:   sid,
				modes: mset,
			}
			return
		}
		slot.count += count
		for _, m := range modes {
			slot.modes[m] = true
		}
		if mtime > slot.mtime {
			slot.mtime = mtime
			slot.cwd = cwd
			if sid != "" {
				slot.sid = sid
			}
		} else if slot.sid == "" && sid != "" {
			slot.sid = sid
		}
	}

	for _, r := range claudeRows {
		mergeEntry(normRealpath(r.cwd), r.cwd, r.mtime, r.count, r.sid, mapKeys(r.modes))
	}
	for _, list := range [][]DirectSessionInfo{agyDirect, codexDirect} {
		for _, d := range list {
			if d.CWD == "" || !isDir(d.CWD) {
				continue
			}
			rp := normRealpath(d.CWD)
			if excluded[rp] {
				continue
			}
			mergeEntry(rp, d.CWD, d.UpdatedAt, 1, "", []string{d.Agent})
		}
	}

	ordered := make([]*mergedSlot, 0, len(merged))
	for _, slot := range merged {
		ordered = append(ordered, slot)
	}
	sort.SliceStable(ordered, func(i, j int) bool {
		if ordered[i].mtime != ordered[j].mtime {
			return ordered[i].mtime > ordered[j].mtime
		}
		return ordered[i].cwd < ordered[j].cwd
	})

	out := make([]ProjectInfo, 0, len(ordered))
	for _, slot := range ordered {
		out = append(out, ProjectInfo{
			CWD:       slot.cwd,
			Meta:      ui("menu.project_meta", "age", formatAge(now-slot.mtime), "count", strconv.Itoa(slot.count)),
			NewestSID: slot.sid,
			Clients:   orderClientModes(mapKeys(slot.modes)),
		})
	}
	return out
}

func listSessions(
	resolver *TitleResolver,
	directory string,
	openWindows map[string]OpenWindowTag,
	includeDirect bool,
	home, stateDir string,
	now float64,
) []SessionInfo {
	if now <= 0 {
		now = float64(time.Now().UnixNano()) / 1e9
	}
	mangled := mangleProjectPath(directory)
	var sessionModes map[string]string
	if stateDir != "" && (includeDirect || home != "") {
		_, sessionModes = loadLaunchModes(stateDir)
	}

	type transcriptEntry struct {
		mtime float64
		size  int64
		path  string
	}
	var entries []transcriptEntry
	if resolver != nil {
		for _, p := range resolver.projectTranscripts(directory) {
			info, err := os.Stat(p)
			if err != nil {
				continue
			}
			entries = append(entries, transcriptEntry{
				mtime: float64(info.ModTime().UnixNano()) / 1e9,
				size:  info.Size(),
				path:  p,
			})
		}
	}
	sort.Slice(entries, func(i, j int) bool {
		if entries[i].mtime != entries[j].mtime {
			return entries[i].mtime > entries[j].mtime
		}
		return entries[i].path > entries[j].path
	})

	items := make([]SessionInfo, 0, len(entries))
	for _, entry := range entries {
		base := filepath.Base(entry.path)
		if len(base) <= 6 {
			continue
		}
		sid := base[:len(base)-6]
		cwd := headCWD(entry.path)
		if cwd != "" && cwd != directory && mangleProjectPath(cwd) == mangled {
			continue
		}
		rawTitle, _ := resolver.sessionTitle(entry.path, sid)
		title := sanitizeTitle(rawTitle)
		if title == "" {
			title = ui("menu.untitled")
		}
		age := formatAge(now - entry.mtime)
		if tag, ok := openWindows[sid]; ok {
			mode := tag.Mode
			if mode == "" {
				mode = "claude-gw"
			}
			items = append(items, SessionInfo{
				Action:   "WIN",
				SID:      sid,
				Dir:      directory,
				WinIndex: tag.Index,
				Title:    title,
				Meta:     ui("menu.session_open_meta", "age", age, "index", tag.Index),
				IsOpen:   true,
				Provider: "claude",
				Mode:     mode,
			})
		} else {
			mode := sessionModes[sid]
			if mode == "" {
				mode = "claude-gw"
			}
			items = append(items, SessionInfo{
				Action:   "RESUMEID",
				SID:      sid,
				Dir:      directory,
				WinIndex: "",
				Title:    title,
				Meta:     ui("menu.session_meta", "age", age, "kib", strconv.FormatInt(entry.size>>10, 10)),
				IsOpen:   false,
				Provider: "claude",
				Mode:     mode,
			})
		}
	}

	if includeDirect {
		for _, direct := range listDirectSessions(directory, home, 12, now) {
			if !direct.IsCWDMatch {
				continue
			}
			if tag, ok := openWindows[direct.SID]; ok {
				mode := tag.Mode
				if mode == "" {
					mode = direct.Agent
				}
				age := 0.0
				if direct.UpdatedAt > 0 {
					age = now - direct.UpdatedAt
				}
				items = append(items, SessionInfo{
					Action:   "WIN",
					SID:      direct.SID,
					Dir:      directory,
					WinIndex: tag.Index,
					Title:    direct.Title,
					Meta:     ui("menu.session_open_meta", "age", formatAge(age), "index", tag.Index),
					IsOpen:   true,
					Provider: direct.Agent,
					Mode:     mode,
				})
			} else {
				items = append(items, SessionInfo{
					Action:   "DIRECT",
					SID:      direct.SID,
					Dir:      directory,
					WinIndex: "",
					Title:    direct.Title,
					Meta:     direct.Meta,
					IsOpen:   false,
					Provider: direct.Agent,
					Mode:     direct.Agent,
				})
			}
		}
	}

	return items
}

func isDatalessFile(path string) bool {
	info, err := os.Stat(path)
	if err != nil {
		return false
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return false
	}
	return st.Flags&ufDatalessFlag != 0
}

func waitMaterialized(path string, waitSec int) {
	if !isDatalessFile(path) {
		return
	}
	target := normRealpath(path)
	if target == "" {
		target = path
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(waitSec)*time.Second)
	defer cancel()
	_ = exec.CommandContext(ctx, "brctl", "download", target).Run()
	deadline := time.Now().Add(time.Duration(waitSec) * time.Second)
	for isDatalessFile(target) && time.Now().Before(deadline) {
		time.Sleep(time.Second)
	}
}

// readToolRegistry parses `name | label | dir | cmd` lines; malformed lines become warning rows.
func readToolRegistry(path, home string) []ToolInfo {
	if home == "" {
		home, _ = os.UserHomeDir()
	}
	waitMaterialized(path, datalessWaitSec)
	raw, err := os.ReadFile(path)
	if err != nil {
		return []ToolInfo{{
			Name:      "!",
			Label:     ui("registry.unreadable", "path", path, "error", truncateRunes(strings.Join(strings.Fields(err.Error()), " "), 120)),
			IsWarning: true,
		}}
	}

	content := strings.ReplaceAll(string(raw), "\r\n", "\n")
	content = strings.ReplaceAll(content, "\r", "\n")
	lines := strings.Split(content, "\n")
	// Drop trailing empty line caused by a final newline, matching Python's str.splitlines().
	if len(lines) > 0 && lines[len(lines)-1] == "" {
		lines = lines[:len(lines)-1]
	}

	tools := make([]ToolInfo, 0, len(lines))
	seen := make(map[string]int)

	for i, rawLine := range lines {
		lineNum := i + 1
		line := strings.TrimSpace(strings.ReplaceAll(rawLine, "\t", " "))
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		parts := strings.SplitN(line, "|", 4)
		fields := [4]string{}
		for j := 0; j < len(parts) && j < 4; j++ {
			fields[j] = strings.TrimSpace(parts[j])
		}
		name, label, dir, command := fields[0], fields[1], fields[2], fields[3]
		if !toolNameRe.MatchString(name) || name == "menu" {
			tools = append(tools, ToolInfo{
				Name:      "!",
				Label:     ui("registry.bad_name", "line", strconv.Itoa(lineNum), "name", name),
				IsWarning: true,
			})
			continue
		}
		if command == "" {
			tools = append(tools, ToolInfo{
				Name:      "!",
				Label:     ui("registry.no_command", "line", strconv.Itoa(lineNum), "name", name),
				IsWarning: true,
			})
			continue
		}
		if first, dup := seen[name]; dup {
			tools = append(tools, ToolInfo{
				Name: "!",
				Label: ui("registry.duplicate",
					"line", strconv.Itoa(lineNum),
					"name", name,
					"first", strconv.Itoa(first),
				),
				IsWarning: true,
			})
			continue
		}
		seen[name] = lineNum
		if dir == "" {
			dir = "~"
		}
		if strings.HasPrefix(dir, "~") {
			dir = home + dir[1:]
		}
		if label == "" {
			label = name
		}
		tools = append(tools, ToolInfo{
			Name:  name,
			Label: label,
			Dir:   dir,
			Cmd:   command,
		})
	}
	return tools
}

type directPickerChoice struct {
	HitID, ToolName, ModalIcon, ToolLabelKey, ModalLabelKey, ResumeLabelKey, Agent, SID string
	Hotkey                                                                              rune
	UsesResumeSID                                                                       bool
}

var (
	directPickerChoices = []directPickerChoice{
		{"direct-0", "direct-claude", "", "direct.claude_tool", "direct.claude_new", "direct.claude_resume", "claude", "", '1', true},
		{"direct-1", "direct-codex", "⚡ ", "direct.codex_tool", "direct.codex_tool", "", "codex", "", '2', false},
		{"direct-2", "direct-agy", "⚡ ", "direct.agy_tool", "direct.agy_tool", "", "agy", "", '3', false},
		{"direct-3", "direct-agy-continue", "↻ ", "direct.agy_continue_tool", "direct.agy_continue_tool", "", "agy", continueLast, '4', false},
		{"direct-4", "direct-codex-resume", "↻ ", "direct.codex_resume_tool", "direct.codex_resume_tool", "", "codex", resumePicker, '5', false},
	}
	directToolOrder = []int{0, 1, 4, 2, 3}
)

// directToolEntries returns the 5 built-in direct-subscription launchers for the Tools pane.
func directToolEntries() []ToolInfo {
	out := make([]ToolInfo, 0, len(directToolOrder))
	for _, idx := range directToolOrder {
		c := directPickerChoices[idx]
		out = append(out, ToolInfo{Name: c.ToolName, Label: ui(c.ToolLabelKey), DirectAgent: c.Agent, DirectSID: c.SID})
	}
	return out
}

func nearestExistingDir(candidate, home string) string {
	target := ""
	if candidate != "" {
		target = filepath.Clean(candidate)
	}
	for target != "" && !isDir(target) {
		parent := filepath.Dir(target)
		if parent == target {
			target = ""
			break
		}
		target = parent
	}
	if target != "" && isDir(target) {
		return target
	}
	if home != "" && isDir(home) {
		return filepath.Clean(home)
	}
	return "/"
}

func lastBrowseDirPath(stateDir string) string {
	return filepath.Join(stateDir, "claude-select-last-dir")
}

// loadLastBrowseDir reads the persisted folder path, walking up ancestors if deleted and falling back to home.
func loadLastBrowseDir(home, stateDir string) string {
	if home == "" {
		home, _ = os.UserHomeDir()
	}
	if stateDir == "" {
		return nearestExistingDir(home, home)
	}
	raw, err := os.ReadFile(lastBrowseDirPath(stateDir))
	if err != nil {
		return nearestExistingDir(home, home)
	}
	firstLine, _, _ := strings.Cut(string(raw), "\n")
	saved := strings.TrimSpace(firstLine)
	if saved == "" || !filepath.IsAbs(saved) {
		return nearestExistingDir(home, home)
	}
	return nearestExistingDir(saved, home)
}

// saveLastBrowseDir atomically persists the current browsed folder path.
func saveLastBrowseDir(dir, stateDir string) {
	if dir == "" || stateDir == "" || !isDir(dir) {
		return
	}
	_ = writeFileAtomic(lastBrowseDirPath(stateDir), []byte(filepath.Clean(dir)+"\n"))
}

type dirPair struct {
	path string
	name string
}

func listVisibleSubdirs(path string) ([]dirPair, string) {
	entries, err := os.ReadDir(path)
	if err != nil {
		var pathErr *os.PathError
		if errors.As(err, &pathErr) && pathErr.Err != nil {
			return nil, pathErr.Err.Error()
		}
		return nil, err.Error()
	}
	subdirs := make([]dirPair, 0, len(entries))
	for _, entry := range entries {
		name := entry.Name()
		if strings.HasPrefix(name, ".") {
			continue
		}
		full := filepath.Join(path, name)
		if entry.IsDir() || isDir(full) {
			subdirs = append(subdirs, dirPair{path: full, name: name})
		}
	}
	sort.Slice(subdirs, func(i, j int) bool {
		li := strings.ToLower(subdirs[i].name)
		lj := strings.ToLower(subdirs[j].name)
		if li != lj {
			return li < lj
		}
		return subdirs[i].name < subdirs[j].name
	})
	return subdirs, ""
}

func dirHasSubdirs(path string) bool {
	f, err := os.Open(path)
	if err != nil {
		return false
	}
	defer f.Close()
	for {
		entries, err := f.ReadDir(32)
		for _, entry := range entries {
			name := entry.Name()
			if strings.HasPrefix(name, ".") {
				continue
			}
			if entry.IsDir() {
				return true
			}
			if entry.Type()&os.ModeSymlink != 0 && isDir(filepath.Join(path, name)) {
				return true
			}
		}
		if err != nil {
			return false
		}
	}
}

func probeDirsHaveSubdirs(children []dirPair) []bool {
	n := len(children)
	has := make([]bool, n)
	if n == 0 {
		return has
	}
	if n <= 3 {
		for i, c := range children {
			has[i] = dirHasSubdirs(c.path)
		}
		return has
	}
	workers := 8
	if n < workers {
		workers = n
	}
	jobs := make(chan int, n)
	for i := 0; i < n; i++ {
		jobs <- i
	}
	close(jobs)
	var wg sync.WaitGroup
	wg.Add(workers)
	for w := 0; w < workers; w++ {
		go func() {
			defer wg.Done()
			for idx := range jobs {
				has[idx] = dirHasSubdirs(children[idx].path)
			}
		}()
	}
	wg.Wait()
	return has
}

// scanDirectories lists visible subdirectories of bdir with optional inline expanded subtrees and symlink cycle guard.
func scanDirectories(bdir, home string, expanded map[string]bool, maxDepth int) (string, []DirEntryInfo, string) {
	if home == "" {
		home, _ = os.UserHomeDir()
	}
	if maxDepth < 0 {
		maxDepth = 0
	}
	start := bdir
	if start == "" {
		start = home
	}
	target := nearestExistingDir(start, home)
	entries := make([]DirEntryInfo, 0, 16)
	if target != "/" {
		parent := filepath.Dir(target)
		if parent == "" {
			parent = "/"
		}
		entries = append(entries, DirEntryInfo{Path: parent, Name: "..", IsParent: true})
	}

	expandedSet := make(map[string]bool, len(expanded))
	for p, ok := range expanded {
		if ok && p != "" {
			expandedSet[filepath.Clean(p)] = true
		}
	}

	rootChildren, errMsg := listVisibleSubdirs(target)

	var appendTree func(children []dirPair, depth int, seenReal map[string]bool)
	appendTree = func(children []dirPair, depth int, seenReal map[string]bool) {
		var hasChild []bool
		if depth < maxDepth {
			hasChild = probeDirsHaveSubdirs(children)
		}
		for i, child := range children {
			norm := filepath.Clean(child.path)
			canExpand := depth < maxDepth && hasChild[i]
			isExpanded := canExpand && expandedSet[norm]
			entries = append(entries, DirEntryInfo{
				Path:        child.path,
				Name:        child.name,
				Depth:       depth,
				Expanded:    isExpanded,
				HasChildren: canExpand,
			})
			if isExpanded {
				rp, err := filepath.EvalSymlinks(child.path)
				if err != nil {
					continue
				}
				rp = filepath.Clean(rp)
				if seenReal[rp] {
					continue
				}
				nextSeen := make(map[string]bool, len(seenReal)+1)
				for k, v := range seenReal {
					nextSeen[k] = v
				}
				nextSeen[rp] = true
				nested, _ := listVisibleSubdirs(child.path)
				appendTree(nested, depth+1, nextSeen)
			}
		}
	}

	rootSeen := make(map[string]bool, 1)
	if rp, err := filepath.EvalSymlinks(target); err == nil && rp != "" {
		rootSeen[filepath.Clean(rp)] = true
	}
	appendTree(rootChildren, 0, rootSeen)
	return target, entries, errMsg
}

// attachOpenWindows marks projects open in running windows and merges live client modes.
func attachOpenWindows(projects []ProjectInfo, windows []WindowInfo) []ProjectInfo {
	bySID := make(map[string][]WindowInfo)
	byProj := make(map[string][]WindowInfo)
	for _, w := range windows {
		if w.SID != "" {
			bySID[w.SID] = append(bySID[w.SID], w)
		}
		if w.Proj != "" {
			rp := normRealpath(w.Proj)
			byProj[rp] = append(byProj[rp], w)
		}
	}

	updated := make([]ProjectInfo, 0, len(projects))
	for _, p := range projects {
		var matched []WindowInfo
		seenIdx := make(map[string]bool)
		if p.NewestSID != "" {
			for _, w := range bySID[p.NewestSID] {
				if !seenIdx[w.Index] {
					seenIdx[w.Index] = true
					matched = append(matched, w)
				}
			}
		}
		for _, w := range byProj[normRealpath(p.CWD)] {
			if !seenIdx[w.Index] {
				seenIdx[w.Index] = true
				matched = append(matched, w)
			}
		}
		openTags := make([]OpenWindowTag, 0, len(matched))
		allModes := make([]string, 0, len(p.Clients)+len(matched))
		allModes = append(allModes, p.Clients...)
		for _, w := range matched {
			mode := w.clientMode()
			openTags = append(openTags, OpenWindowTag{Index: w.Index, Mode: mode})
			allModes = append(allModes, mode)
		}
		copyProj := p
		if len(openTags) > 0 {
			copyProj.OpenWin = openTags[0].Index
		} else {
			copyProj.OpenWin = ""
		}
		copyProj.Clients = orderClientModes(allModes)
		copyProj.OpenWindows = openTags
		updated = append(updated, copyProj)
	}
	return updated
}

// attachOpenToolWindows marks tools open in running windows by @tool or by untagged non-project window name.
func attachOpenToolWindows(tools []ToolInfo, windows []WindowInfo) []ToolInfo {
	byTool := make(map[string]string)
	byName := make(map[string]string)
	for _, w := range windows {
		if w.Tool != "" {
			if _, exists := byTool[w.Tool]; !exists {
				byTool[w.Tool] = w.Index
			}
		} else if w.Proj == "" && w.Name != "" {
			if _, exists := byName[w.Name]; !exists {
				byName[w.Name] = w.Index
			}
		}
	}

	updated := make([]ToolInfo, 0, len(tools))
	for _, t := range tools {
		if t.IsWarning {
			updated = append(updated, t)
			continue
		}
		openWin := byTool[t.Name]
		if openWin == "" {
			openWin = byName[t.Name]
		}
		copyTool := t
		copyTool.OpenWin = openWin
		updated = append(updated, copyTool)
	}
	return updated
}

// mkdirOne creates one validated directory under parentDir.
func mkdirOne(parentDir, name string) (bool, string) {
	if msg := validateDirname(name); msg != "" {
		return false, msg
	}
	target := filepath.Join(parentDir, name)
	err := os.Mkdir(target, 0o755)
	if err == nil {
		return true, target
	}
	if errors.Is(err, os.ErrExist) {
		return false, ui("backend.dir_exists", "name", name)
	}
	if errors.Is(err, os.ErrPermission) {
		return false, ui("backend.mkdir_denied", "name", name)
	}
	var pathErr *os.PathError
	detail := err.Error()
	if errors.As(err, &pathErr) && pathErr.Err != nil {
		detail = pathErr.Err.Error()
	}
	return false, ui("backend.mkdir_failed", "error", detail)
}

// rmdirOne removes an empty directory only; never recurses.
func rmdirOne(targetDir string) (bool, string) {
	if targetDir == "" || !isDir(targetDir) {
		return false, ui("backend.rmdir_missing")
	}
	err := os.Remove(targetDir)
	if err == nil {
		return true, targetDir
	}
	if errors.Is(err, os.ErrPermission) {
		return false, ui("backend.rmdir_denied")
	}
	if errors.Is(err, syscall.ENOTEMPTY) || errors.Is(err, syscall.EEXIST) {
		return false, ui("backend.rmdir_not_empty")
	}
	var pathErr *os.PathError
	detail := err.Error()
	if errors.As(err, &pathErr) && pathErr.Err != nil {
		detail = pathErr.Err.Error()
	}
	return false, ui("backend.rmdir_failed", "error", detail)
}
