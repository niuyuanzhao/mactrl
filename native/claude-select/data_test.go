// Unit tests for titles.go and data.go.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

func execSQLite(t *testing.T, dbPath, sql string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(dbPath), 0o755); err != nil {
		t.Fatalf("mkdir for db: %v", err)
	}
	cmd := exec.Command("/usr/bin/sqlite3", dbPath, sql)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("sqlite3 %s failed: %v\n%s", dbPath, err, string(out))
	}
}

func TestDisplayWidthSplitHalvesAndWindowLabel(t *testing.T) {
	cjk := string([]rune{0x4E2D, 0x6587})
	if got := displayWidth("abc"); got != 3 {
		t.Fatalf("displayWidth(abc) = %d, want 3", got)
	}
	if got := displayWidth(cjk); got != 4 {
		t.Fatalf("displayWidth(cjk) = %d, want 4", got)
	}
	if got := displayWidth("á"); got != 1 {
		t.Fatalf("displayWidth(combining) = %d, want 1", got)
	}
	if got := displayWidth("\x07\x1bhi"); got != 2 {
		t.Fatalf("displayWidth(ctrl) = %d, want 2", got)
	}
	if got := displayWidth("\U0001f514"); got != 2 {
		t.Fatalf("displayWidth(bell emoji) = %d, want 2", got)
	}
	if got := displayWidth("⚡️"); got != 2 {
		t.Fatalf("displayWidth(lightning+VS16) = %d, want 2", got)
	}

	head, rest := takeColumns(cjk+"x", 3)
	if head != string(rune(0x4E2D)) || rest != string(rune(0x6587))+"x" {
		t.Fatalf("takeColumns = (%q, %q), want (\\u4e2d, \\u6587x)", head, rest)
	}

	a0, a1, i0, i1, k := splitHalves("project-alpha")
	if k != 7 {
		t.Fatalf("splitHalves(project-alpha) k = %d, want 7", k)
	}
	if a0 != "project" || a1 != "-alpha " {
		t.Fatalf("active halves = (%q, %q)", a0, a1)
	}
	if i0 != "proj" || i1 != "ect-" {
		t.Fatalf("inactive halves = (%q, %q)", i0, i1)
	}

	// CJK 6 chars = 12 cols -> fits in two rows of k=6 (3 chars each).
	cjk6 := string([]rune{0x4E00, 0x4E8C, 0x4E09, 0x56DB, 0x4E94, 0x516D})
	a0, a1, i0, i1, k = splitHalves(cjk6)
	if k != 6 {
		t.Fatalf("splitHalves(cjk6) k = %d, want 6", k)
	}
	if displayWidth(a0) != 6 || displayWidth(a1) != 6 || displayWidth(i0) != 4 || displayWidth(i1) != 4 {
		t.Fatalf("unexpected display widths: %d %d %d %d", displayWidth(a0), displayWidth(a1), displayWidth(i0), displayWidth(i1))
	}

	if got := sanitizeTitle("\tfoo\nbar\x7fbaz "); got != "foo bar baz" {
		t.Fatalf("sanitizeTitle = %q, want %q", got, "foo bar baz")
	}

	lbl := windowLabel("issue #42\t" + strings.Repeat("x", 40))
	if strings.Contains(lbl, "#") {
		t.Fatalf("windowLabel should escape # to fullwidth: %q", lbl)
	}
	if !strings.Contains(lbl, string(rune(0xFF03))) {
		t.Fatalf("windowLabel missing fullwidth hash: %q", lbl)
	}
	if displayWidth(lbl) > 2*tabMaxCols {
		t.Fatalf("windowLabel width %d exceeds %d", displayWidth(lbl), 2*tabMaxCols)
	}
}

func TestTailTitlePairPrecedenceAndMultiBlock(t *testing.T) {
	dir := t.TempDir()

	// 1. customTitle wins over newer aiTitle.
	p1 := filepath.Join(dir, "custom-wins.jsonl")
	content1 := strings.Join([]string{
		`{"aiTitle":"Old AI"}`,
		`{"customTitle":"  My Custom  "}`,
		`{"aiTitle":"Newer AI"}`,
	}, "\n") + "\n"
	if err := os.WriteFile(p1, []byte(content1), 0o644); err != nil {
		t.Fatal(err)
	}
	title, isCustom := tailTitlePair(p1)
	if title != "My Custom" || !isCustom {
		t.Fatalf("p1 = (%q, %v), want (My Custom, true)", title, isCustom)
	}

	// 2. Cleared customTitle ("") falls back to newest aiTitle.
	p2 := filepath.Join(dir, "cleared-custom.jsonl")
	content2 := strings.Join([]string{
		`{"customTitle":"Earlier Custom"}`,
		`{"aiTitle":"Fallback AI"}`,
		`{"customTitle":"","aiTitle":"  "}`,
	}, "\n") + "\n"
	if err := os.WriteFile(p2, []byte(content2), 0o644); err != nil {
		t.Fatal(err)
	}
	title, isCustom = tailTitlePair(p2)
	if title != "Fallback AI" || isCustom {
		t.Fatalf("p2 = (%q, %v), want (Fallback AI, false)", title, isCustom)
	}

	// 3. Multi-block tail read (>256 KiB filler after customTitle).
	p3 := filepath.Join(dir, "multiblock.jsonl")
	fillerLine := `{"type":"event","payload":"` + strings.Repeat("a", 4096) + `"}`
	var b strings.Builder
	b.WriteString(`{"customTitle":"Deep Custom"}` + "\n")
	for i := 0; i < 80; i++ {
		b.WriteString(fillerLine)
		b.WriteByte('\n')
	}
	if err := os.WriteFile(p3, []byte(b.String()), 0o644); err != nil {
		t.Fatal(err)
	}
	title, isCustom = tailTitlePair(p3)
	if title != "Deep Custom" || !isCustom {
		t.Fatalf("p3 multiblock = (%q, %v), want (Deep Custom, true)", title, isCustom)
	}

	// 4. Empty or missing file returns ("", false).
	if title, isCustom = tailTitlePair(filepath.Join(dir, "missing.jsonl")); title != "" || isCustom {
		t.Fatalf("missing = (%q, %v)", title, isCustom)
	}
}

func TestHeadCWDIncludingLongLine(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "long.jsonl")
	longPrefix := `{"blob":"` + strings.Repeat("z", 128*1024) + `"}`
	content := longPrefix + "\n" + `{"cwd":"/tmp/demo-project","type":"init"}` + "\n"
	if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := headCWD(p); got != "/tmp/demo-project" {
		t.Fatalf("headCWD = %q, want /tmp/demo-project", got)
	}

	// Past cwdMaxLines is ignored.
	pFar := filepath.Join(dir, "far.jsonl")
	var far strings.Builder
	for i := 0; i < cwdMaxLines+5; i++ {
		far.WriteString(`{"msg":"x"}` + "\n")
	}
	far.WriteString(`{"cwd":"/tmp/too-far"}` + "\n")
	if err := os.WriteFile(pFar, []byte(far.String()), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := headCWD(pFar); got != "" {
		t.Fatalf("headCWD past limit = %q, want empty", got)
	}
}

func TestTitleResolverPrecedenceAndInterruptedSkip(t *testing.T) {
	root := t.TempDir()
	claudeDir := filepath.Join(root, "claude")
	projDir := filepath.Join(root, "proj")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatal(err)
	}
	storeDir := filepath.Join(claudeDir, "projects", mangleProjectPath(projDir))
	if err := os.MkdirAll(storeDir, 0o755); err != nil {
		t.Fatal(err)
	}

	sidCustom := "11111111-1111-1111-1111-111111111111"
	sidJob := "22222222-2222-2222-2222-222222222222"
	sidInterrupted := "33333333-3333-3333-3333-333333333333"
	sidFallback := "44444444-4444-4444-4444-444444444444"

	writeTranscript := func(sid, body string) string {
		p := filepath.Join(storeDir, sid+".jsonl")
		if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
		return p
	}
	writeJob := func(sid, name string) {
		jdir := filepath.Join(claudeDir, "jobs", sid[:8])
		if err := os.MkdirAll(jdir, 0o755); err != nil {
			t.Fatal(err)
		}
		raw, _ := json.Marshal(map[string]string{"sessionId": sid, "name": name})
		if err := os.WriteFile(filepath.Join(jdir, "state.json"), raw, 0o644); err != nil {
			t.Fatal(err)
		}
	}

	writeTranscript(sidCustom, `{"aiTitle":"AI One"}`+"\n"+`{"customTitle":"Custom One"}`+"\n")
	writeJob(sidCustom, "Job One")

	writeTranscript(sidJob, `{"aiTitle":"AI Two"}`+"\n")
	writeJob(sidJob, "Job Two")

	writeTranscript(sidInterrupted, `{"aiTitle":"AI Three"}`+"\n")
	writeJob(sidInterrupted, interruptedJobName)

	writeTranscript(sidFallback, `{"cwd":"`+projDir+`"}`+"\n")

	r := newTitleResolver(claudeDir)

	if got := r.resolve(sidCustom, "fb"); got != "Custom One" {
		t.Fatalf("custom precedence = %q, want Custom One", got)
	}
	if got := r.resolve(sidJob, "fb"); got != "Job Two" {
		t.Fatalf("job precedence = %q, want Job Two", got)
	}
	if got := r.resolve(sidInterrupted, "fb"); got != "AI Three" {
		t.Fatalf("interrupted skip = %q, want AI Three", got)
	}
	if got := r.resolve(sidFallback, "fallback-name"); got != "fallback-name" {
		t.Fatalf("fallback = %q, want fallback-name", got)
	}

	if _, token, ok := r.gate(sidJob); !ok || !strings.Contains(token, ":") {
		t.Fatalf("gate(sidJob) = (_, %q, %v), want ok with job mtime token", token, ok)
	}
	if got := r.projectTranscripts(projDir); len(got) != 4 {
		t.Fatalf("projectTranscripts len = %d, want 4", len(got))
	}
}

func TestReadToolRegistry(t *testing.T) {
	home := t.TempDir()
	regPath := filepath.Join(home, "tools.txt")
	content := strings.Join([]string{
		"# comment line",
		"",
		"htop | System Monitor | ~/work | htop",
		"menu | Forbidden | ~ | echo no",
		"bad name! | Bad | ~ | echo bad",
		"nocmd | Missing Command | ~ |",
		"htop | Duplicate | ~ | htop -u",
		"plain | | | top",
	}, "\n") + "\n"
	if err := os.WriteFile(regPath, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}

	tools := readToolRegistry(regPath, home)
	if len(tools) != 6 {
		t.Fatalf("len(tools) = %d, want 6 (%+v)", len(tools), tools)
	}
	if tools[0].IsWarning || tools[0].Name != "htop" || tools[0].Label != "System Monitor" || tools[0].Dir != filepath.Join(home, "work") || tools[0].Cmd != "htop" {
		t.Fatalf("tools[0] unexpected: %+v", tools[0])
	}
	if !tools[1].IsWarning || tools[1].Name != "!" || !strings.Contains(tools[1].Label, "menu") {
		t.Fatalf("tools[1] menu warning unexpected: %+v", tools[1])
	}
	if !tools[2].IsWarning || !strings.Contains(tools[2].Label, "bad name!") {
		t.Fatalf("tools[2] bad_name warning unexpected: %+v", tools[2])
	}
	if !tools[3].IsWarning || !strings.Contains(tools[3].Label, "nocmd") {
		t.Fatalf("tools[3] no_command warning unexpected: %+v", tools[3])
	}
	if !tools[4].IsWarning || !strings.Contains(tools[4].Label, "htop") || !strings.Contains(tools[4].Label, "3") {
		t.Fatalf("tools[4] duplicate warning unexpected: %+v", tools[4])
	}
	if tools[5].IsWarning || tools[5].Name != "plain" || tools[5].Label != "plain" || tools[5].Dir != home || tools[5].Cmd != "top" {
		t.Fatalf("tools[5] defaults unexpected: %+v", tools[5])
	}

	missingTools := readToolRegistry(filepath.Join(home, "does-not-exist.txt"), home)
	if len(missingTools) != 1 || !missingTools[0].IsWarning || missingTools[0].Name != "!" {
		t.Fatalf("missing registry = %+v", missingTools)
	}

	directs := directToolEntries()
	if len(directs) != 5 {
		t.Fatalf("directToolEntries len = %d, want 5", len(directs))
	}
}

func TestExcludedProjectCWDsCoversMactrlCacheAndLegacyWorkspace(t *testing.T) {
	root := t.TempDir()
	home := filepath.Join(root, "home")
	customCache := filepath.Join(root, "mactrl-cache")
	excluded := excludedProjectCWDs(map[string]string{"HOME": home, "MACTRL_CACHE_DIR": customCache}, "")
	for _, want := range []string{
		filepath.Join(customCache, "workspace", "explain-cwd"),
		filepath.Join(home, "Library", "Application Support", "workspace", "explain-cwd"),
	} {
		if !excluded[normRealpath(want)] {
			t.Fatalf("custom cache: %s not excluded in %v", want, excluded)
		}
	}
	defaults := excludedProjectCWDs(map[string]string{"HOME": home}, "")
	want := filepath.Join(home, "Library", "Caches", "mactrl", "workspace", "explain-cwd")
	if !defaults[normRealpath(want)] {
		t.Fatalf("default cache: %s not excluded in %v", want, defaults)
	}
	if defaults[normRealpath(filepath.Join(customCache, "workspace", "explain-cwd"))] {
		t.Fatalf("default env must not exclude the custom cache path: %v", defaults)
	}
}

func TestScanDirectoriesTreeAndSymlinkCycle(t *testing.T) {
	root := t.TempDir()
	alpha := filepath.Join(root, "Alpha")
	beta := filepath.Join(root, "beta")
	nested := filepath.Join(alpha, "child")
	hidden := filepath.Join(root, ".hidden")
	for _, d := range []string{alpha, beta, nested, hidden} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	// Create a symlink cycle inside Alpha pointing back to root.
	cycleLink := filepath.Join(alpha, "loop")
	if err := os.Symlink(root, cycleLink); err != nil {
		t.Fatal(err)
	}

	expanded := map[string]bool{
		alpha:     true,
		cycleLink: true,
	}
	resolved, entries, errMsg := scanDirectories(root, root, expanded, 4)
	if errMsg != "" {
		t.Fatalf("scanDirectories error: %s", errMsg)
	}
	if resolved != filepath.Clean(root) {
		t.Fatalf("resolved = %q, want %q", resolved, root)
	}
	if len(entries) == 0 || !entries[0].IsParent || entries[0].Name != ".." {
		t.Fatalf("first entry should be parent: %+v", entries)
	}
	foundChild := false
	foundLoop := false
	loopDepth2 := false
	for _, e := range entries {
		if e.Name == ".hidden" {
			t.Fatalf("hidden dir should not be listed")
		}
		if e.Name == "child" && e.Depth == 1 {
			foundChild = true
		}
		if e.Name == "loop" && e.Depth == 1 {
			foundLoop = true
		}
		if e.Depth >= 2 {
			loopDepth2 = true
		}
	}
	if !foundChild || !foundLoop {
		t.Fatalf("expected child and loop at depth 1; entries = %+v", entries)
	}
	if loopDepth2 {
		t.Fatalf("symlink cycle was not guarded; entries = %+v", entries)
	}
}

func TestDirectSQLiteAndProjectsAndSessions(t *testing.T) {
	home := t.TempDir()
	stateDir := filepath.Join(home, "state")
	claudeDir := filepath.Join(home, ".claude")
	projA := filepath.Join(home, "projA")
	projB := filepath.Join(home, "projB")
	projExcluded := filepath.Join(home, "explain-cwd")
	for _, d := range []string{projA, projB, projExcluded} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	now := float64(1700000000)

	// Seed Claude transcript in projA.
	sidA := "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
	storeA := filepath.Join(claudeDir, "projects", mangleProjectPath(projA))
	if err := os.MkdirAll(storeA, 0o755); err != nil {
		t.Fatal(err)
	}
	txA := filepath.Join(storeA, sidA+".jsonl")
	if err := os.WriteFile(txA, []byte(`{"cwd":"`+projA+`","customTitle":"Claude Alpha"}`+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	mt := time.Unix(int64(now-120), 0)
	_ = os.Chtimes(txA, mt, mt)

	// Record direct launch mode for projA + sidA.
	recordLaunchMode(stateDir, "claude-direct", projA, sidA)
	projModes, sessModes := loadLaunchModes(stateDir)
	if !projModes[normRealpath(projA)]["claude-direct"] || sessModes[sidA] != "claude-direct" {
		t.Fatalf("launch modes mismatch: %+v %+v", projModes, sessModes)
	}

	// Seed AGY SQLite DB + last_conversations.json.
	agyRoot := filepath.Join(home, ".gemini", "antigravity-cli")
	agyDB := filepath.Join(agyRoot, "conversation_summaries.db")
	uriA := `["file://` + projA + `"]`
	uriB := `["file://` + projB + `"]`
	execSQLite(t, agyDB, `
		CREATE TABLE conversation_summaries (
			conversation_id TEXT,
			parent_conversation_id TEXT,
			title TEXT,
			step_count INTEGER,
			last_modified_time TEXT,
			workspace_uris TEXT,
			app_data_dir TEXT
		);
		INSERT INTO conversation_summaries VALUES
			('agy-sess-1', '', 'AGY One', 5, '2023-11-14T22:10:00Z', '`+uriA+`', 'antigravity-cli'),
			('agy-sess-2', '', 'AGY Two', 2, '2023-11-14T22:11:00Z', '`+uriB+`', ''),
			('agy-child', 'agy-sess-1', 'Child Ignored', 1, '2023-11-14T22:12:00Z', '`+uriA+`', 'antigravity-cli');
	`)
	if err := os.MkdirAll(filepath.Join(agyRoot, "cache"), 0o755); err != nil {
		t.Fatal(err)
	}
	lastJSON, _ := json.Marshal(map[string]string{projA: "agy-sess-1"})
	if err := os.WriteFile(filepath.Join(agyRoot, "cache", "last_conversations.json"), lastJSON, 0o644); err != nil {
		t.Fatal(err)
	}

	// Seed Codex SQLite DBs: state_1.sqlite (old) and state_5.sqlite (newest).
	codexDir := filepath.Join(home, ".codex")
	execSQLite(t, filepath.Join(codexDir, "state_1.sqlite"), `
		CREATE TABLE threads (id TEXT, cwd TEXT, name TEXT, title TEXT, preview TEXT, updated_at INTEGER, archived INTEGER);
		INSERT INTO threads VALUES ('codex-old', '`+projA+`', 'Old DB', '', '', 1699999000, 0);
	`)
	execSQLite(t, filepath.Join(codexDir, "state_5.sqlite"), `
		CREATE TABLE threads (id TEXT, cwd TEXT, name TEXT, title TEXT, preview TEXT, updated_at INTEGER, archived INTEGER);
		INSERT INTO threads VALUES
			('codex-sess-1', '`+projA+`', 'Codex Alpha', '', '', 1699999950, 0),
			('codex-archived', '`+projA+`', 'Archived', '', '', 1699999990, 1);
	`)

	agySessions := listAgySessions(projA, home, 10, now)
	if len(agySessions) != 2 || agySessions[0].SID != "agy-sess-1" || !agySessions[0].IsCWDMatch {
		t.Fatalf("listAgySessions = %+v", agySessions)
	}

	codexSessions := listCodexSessions(projA, home, 10, now)
	if len(codexSessions) != 1 || codexSessions[0].SID != "codex-sess-1" || !codexSessions[0].IsCWDMatch {
		t.Fatalf("listCodexSessions = %+v", codexSessions)
	}

	directAll := listDirectSessions(projA, home, 10, now)
	if len(directAll) != 3 || !directAll[0].IsCWDMatch || !directAll[1].IsCWDMatch || directAll[2].IsCWDMatch {
		t.Fatalf("listDirectSessions ordering unexpected: %+v", directAll)
	}

	if got := directSessionTitle("agy", "agy-sess-1", home); got != "AGY One" {
		t.Fatalf("directSessionTitle(agy) = %q, want AGY One", got)
	}
	if got := directSessionTitle("codex", "codex-sess-1", home); got != "Codex Alpha" {
		t.Fatalf("directSessionTitle(codex) = %q, want Codex Alpha", got)
	}
	if got := directSessionTitle("agy", "bad'sid", home); got != "" {
		t.Fatalf("unsafe sid should be rejected, got %q", got)
	}

	excluded := excludedProjectCWDs(map[string]string{
		"HOME":                  home,
		"WORKSPACE_EXPLAIN_CWD": projExcluded,
	}, home)
	if !excluded[normRealpath(projExcluded)] {
		t.Fatalf("excludedProjectCWDs missing explicit explain cwd")
	}

	projects := listProjects(claudeDir, excluded, true, home, stateDir, now)
	if len(projects) != 2 {
		t.Fatalf("listProjects len = %d, want 2 (%+v)", len(projects), projects)
	}
	// projA merges claude-direct, codex, agy.
	var foundProjA *ProjectInfo
	for i := range projects {
		if normRealpath(projects[i].CWD) == normRealpath(projA) {
			foundProjA = &projects[i]
		}
	}
	if foundProjA == nil {
		t.Fatalf("projA missing in listProjects: %+v", projects)
	}
	joinedClients := strings.Join(foundProjA.Clients, ",")
	if joinedClients != "claude-direct,codex,agy" {
		t.Fatalf("projA clients = %q, want claude-direct,codex,agy", joinedClients)
	}

	resolver := newTitleResolver(claudeDir)
	openWins := map[string]OpenWindowTag{
		"agy-sess-1": {Index: "3", Mode: "agy"},
	}
	sessions := listSessions(resolver, projA, openWins, true, home, stateDir, now)
	if len(sessions) != 3 {
		t.Fatalf("listSessions len = %d, want 3 (%+v)", len(sessions), sessions)
	}
	if sessions[0].Action != "RESUMEID" || sessions[0].Mode != "claude-direct" || sessions[0].Title != "Claude Alpha" {
		t.Fatalf("claude session unexpected: %+v", sessions[0])
	}
	seenOpenAgy := false
	seenDirectCodex := false
	for _, s := range sessions[1:] {
		if s.SID == "agy-sess-1" && s.Action == "WIN" && s.IsOpen && s.WinIndex == "3" {
			seenOpenAgy = true
		}
		if s.SID == "codex-sess-1" && s.Action == "DIRECT" && !s.IsOpen && s.Provider == "codex" {
			seenDirectCodex = true
		}
	}
	if !seenOpenAgy || !seenDirectCodex {
		t.Fatalf("direct sessions in listSessions unexpected: %+v", sessions)
	}
}

func TestDirectSQLiteWALCleanCloseAndReadOnlyDir(t *testing.T) {
	home := t.TempDir()
	proj := filepath.Join(home, "projWAL")
	if err := os.MkdirAll(proj, 0o755); err != nil {
		t.Fatal(err)
	}
	now := float64(1700000000)

	// Seed WAL-mode AGY and Codex DBs and close cleanly so no -shm/-wal files remain.
	agyDB := filepath.Join(home, ".gemini", "antigravity-cli", "conversation_summaries.db")
	execSQLite(t, agyDB, `
		PRAGMA journal_mode = WAL;
		CREATE TABLE conversation_summaries (
			conversation_id TEXT, parent_conversation_id TEXT, title TEXT,
			step_count INTEGER, last_modified_time TEXT, workspace_uris TEXT, app_data_dir TEXT
		);
		INSERT INTO conversation_summaries VALUES
			('agy-wal-1', '', 'AGY WAL Session', 12, '2023-11-14T22:10:00Z', '["file://`+proj+`"]', 'antigravity-cli');
	`)
	codexDB := filepath.Join(home, ".codex", "state_5.sqlite")
	execSQLite(t, codexDB, `
		PRAGMA journal_mode = WAL;
		CREATE TABLE threads (id TEXT, cwd TEXT, name TEXT, title TEXT, preview TEXT, updated_at INTEGER, archived INTEGER);
		INSERT INTO threads VALUES ('codex-wal-1', '`+proj+`', 'Codex WAL Session', '', '', 1699999950, 0);
	`)
	for _, sidecar := range []string{agyDB + "-shm", agyDB + "-wal", codexDB + "-shm", codexDB + "-wal"} {
		_ = os.Remove(sidecar)
	}

	agy := listAgySessions(proj, home, 10, now)
	if len(agy) != 1 || agy[0].SID != "agy-wal-1" || !agy[0].IsCWDMatch {
		t.Fatalf("WAL clean-close listAgySessions = %+v", agy)
	}
	codex := listCodexSessions(proj, home, 10, now)
	if len(codex) != 1 || codex[0].SID != "codex-wal-1" || !codex[0].IsCWDMatch {
		t.Fatalf("WAL clean-close listCodexSessions = %+v", codex)
	}
	if got := directSessionTitle("agy", "agy-wal-1", home); got != "AGY WAL Session" {
		t.Fatalf("WAL directSessionTitle(agy) = %q", got)
	}

	// Verify read-only directory fallback (no -shm/-wal and unwritable parent dir).
	roDir := filepath.Join(home, "ro-wal")
	roDB := filepath.Join(roDir, "state_5.sqlite")
	execSQLite(t, roDB, `
		PRAGMA journal_mode = WAL;
		CREATE TABLE t(val TEXT);
		INSERT INTO t VALUES ('ok');
	`)
	_ = os.Remove(roDB + "-shm")
	_ = os.Remove(roDB + "-wal")
	if err := os.Chmod(roDB, 0o444); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(roDir, 0o555); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_ = os.Chmod(roDir, 0o755)
		_ = os.Chmod(roDB, 0o644)
	})
	raw, err := runSQLiteJSON(roDB, "SELECT val FROM t;")
	if err != nil || !strings.Contains(string(raw), `"ok"`) {
		t.Fatalf("read-only dir WAL runSQLiteJSON = (%q, %v)", string(raw), err)
	}
}

func TestBrowseDirMkdirRmdirAndAttachOpenWindows(t *testing.T) {
	home := t.TempDir()
	stateDir := filepath.Join(home, "state")
	sub := filepath.Join(home, "sub")
	if err := os.MkdirAll(sub, 0o755); err != nil {
		t.Fatal(err)
	}

	saveLastBrowseDir(sub, stateDir)
	if got := loadLastBrowseDir(home, stateDir); got != filepath.Clean(sub) {
		t.Fatalf("loadLastBrowseDir = %q, want %q", got, sub)
	}
	if err := os.Remove(sub); err != nil {
		t.Fatal(err)
	}
	// Walks up to existing ancestor (home) after deletion.
	if got := loadLastBrowseDir(home, stateDir); got != filepath.Clean(home) {
		t.Fatalf("loadLastBrowseDir after removal = %q, want %q", got, home)
	}

	// mkdirOne / rmdirOne
	if ok, msg := mkdirOne(home, "bad/name"); ok || msg == "" {
		t.Fatalf("expected invalid dirname error, got ok=%v msg=%q", ok, msg)
	}
	ok, created := mkdirOne(home, "fresh")
	if !ok || created != filepath.Join(home, "fresh") {
		t.Fatalf("mkdirOne = (%v, %q)", ok, created)
	}
	if ok, _ := mkdirOne(home, "fresh"); ok {
		t.Fatalf("duplicate mkdirOne should fail")
	}
	// Non-empty rmdirOne must refuse.
	if err := os.WriteFile(filepath.Join(created, "f.txt"), []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	if ok, msg := rmdirOne(created); ok || msg != ui("backend.rmdir_not_empty") {
		t.Fatalf("non-empty rmdirOne = (%v, %q)", ok, msg)
	}
	if err := os.Remove(filepath.Join(created, "f.txt")); err != nil {
		t.Fatal(err)
	}
	if ok, _ := rmdirOne(created); !ok {
		t.Fatalf("empty rmdirOne should succeed")
	}
	if ok, msg := rmdirOne(created); ok || msg != ui("backend.rmdir_missing") {
		t.Fatalf("missing rmdirOne = (%v, %q)", ok, msg)
	}

	// attachOpenWindows / attachOpenToolWindows
	proj := ProjectInfo{CWD: home, NewestSID: "sid-1", Clients: []string{"claude-gw"}}
	windows := []WindowInfo{
		{Index: "1", Proj: home, SID: "sid-1"},
		{Index: "2", Proj: home, Tool: "direct-codex"},
		{Index: "3", Tool: "htop", Name: "htop"},
		{Index: "4", Name: "scratch"},
	}
	attachedProjs := attachOpenWindows([]ProjectInfo{proj}, windows)
	if len(attachedProjs) != 1 || attachedProjs[0].OpenWin != "1" || len(attachedProjs[0].OpenWindows) != 2 {
		t.Fatalf("attachOpenWindows = %+v", attachedProjs)
	}
	if strings.Join(attachedProjs[0].Clients, ",") != "claude-gw,codex" {
		t.Fatalf("attached clients = %v", attachedProjs[0].Clients)
	}

	tools := []ToolInfo{
		{Name: "htop", Label: "htop"},
		{Name: "scratch", Label: "scratch"},
		{Name: "!", Label: "warn", IsWarning: true},
	}
	attachedTools := attachOpenToolWindows(tools, windows)
	if attachedTools[0].OpenWin != "3" || attachedTools[1].OpenWin != "4" || attachedTools[2].OpenWin != "" {
		t.Fatalf("attachOpenToolWindows = %+v", attachedTools)
	}
}

func TestReadLaunchLedgerOrdered(t *testing.T) {
	for _, tc := range []struct {
		name, raw    string
		projects     []string
		projectModes map[string][]string
		sessions     []string
		sessionModes map[string]string
	}{
		{
			name:     "first valid key position, last valid value",
			raw:      `{"projects":{"z":["claude-gw",false,"claude-gw","invalid"],"a":["claude-direct","claude-gw","claude-direct"],"z":["claude-direct"],"z":0,"": ["claude-gw"]},"sessions":{"z":"claude-gw","a":"claude-direct","z":"claude-direct","z":null,"bad":[]}}`,
			projects: []string{"z", "a"}, projectModes: map[string][]string{"z": {"claude-direct"}, "a": {"claude-direct", "claude-gw"}},
			sessions: []string{"z", "a"}, sessionModes: map[string]string{"z": "claude-direct", "a": "claude-direct"},
		},
		{
			name:         "last top-level section wins even if not an object",
			raw:          `{"projects":{"not-retained":["claude-gw"]},"projects":[],"sessions":{"s":"claude-direct"}}`,
			projectModes: map[string][]string{}, sessions: []string{"s"}, sessionModes: map[string]string{"s": "claude-direct"},
		},
		{
			name:     "unknown fields and malformed section are independent",
			raw:      `{"ignored":{"anything":true},"sessions":false,"projects":{"x":["claude-gw"]}}`,
			projects: []string{"x"}, projectModes: map[string][]string{"x": {"claude-gw"}}, sessionModes: map[string]string{},
		},
		{
			name:         "invalid JSON discards partial results",
			raw:          `{"projects":{"x":["claude-gw"]},"sessions":`,
			projectModes: map[string][]string{}, sessionModes: map[string]string{},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := launchModesFilePath(t.TempDir())
			if err := os.WriteFile(path, []byte(tc.raw), 0o600); err != nil {
				t.Fatal(err)
			}
			projects, projectModes, sessions, sessionModes := readLaunchLedgerOrdered(path)
			if !reflect.DeepEqual(projects, tc.projects) || !reflect.DeepEqual(projectModes, tc.projectModes) ||
				!reflect.DeepEqual(sessions, tc.sessions) || !reflect.DeepEqual(sessionModes, tc.sessionModes) {
				t.Fatalf("projects = %v %v; sessions = %v %v", projects, projectModes, sessions, sessionModes)
			}
		})
	}
}

func TestRecordLaunchModeEvictsOldestJSONKeys(t *testing.T) {
	stateDir := t.TempDir()
	projects, sessions := make(map[string][]string), make(map[string]string)
	var projectOrder, sessionOrder []string
	for i := ledgerProjectLimit; i > 0; i-- {
		key := fmt.Sprintf("project-%03d", i)
		projectOrder = append(projectOrder, key)
		projects[key] = []string{"claude-gw"}
	}
	for i := ledgerSessionLimit; i > 0; i-- {
		key := fmt.Sprintf("sid-%03d", i)
		sessionOrder = append(sessionOrder, key)
		sessions[key] = "claude-gw"
	}
	raw, err := marshalOrderedLedger(projectOrder, projects, sessionOrder, sessions)
	if err != nil {
		t.Fatal(err)
	}
	path := launchModesFilePath(stateDir)
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	cwd := normRealpath(stateDir)
	recordLaunchMode(stateDir, "claude-direct", cwd, "sid-new")
	actualProjects, projectModes, actualSessions, sessionModes := readLaunchLedgerOrdered(path)
	if want := append(projectOrder[1:], cwd); !reflect.DeepEqual(actualProjects, want) ||
		len(projectModes) != ledgerProjectLimit || projectModes[projectOrder[0]] != nil {
		t.Fatal("project eviction did not preserve JSON key order")
	}
	if want := append(sessionOrder[1:], "sid-new"); !reflect.DeepEqual(actualSessions, want) ||
		len(sessionModes) != ledgerSessionLimit || sessionModes[sessionOrder[0]] != "" {
		t.Fatal("session eviction did not preserve JSON key order")
	}
}
