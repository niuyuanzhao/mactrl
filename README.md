# macOS Workstation Platform

Modular, declarative macOS workstation platform composed of reusable core state
machines, a browser workspace server, a declarative machine CLI (`macctl`),
minimal native supervisors/proxies, an optional container & LLM gateway plane,
a build-free ES-module browser frontend, a native Swift iOS voice shell, and
strictly opt-in feature bundles and integrations.

## Repository Layout

### Core (`CORE` — always installed)

- `packages/core/` (`mpcore`) — Shared generic primitives: path containment,
  passive file metadata (`SF_DATALESS`), locked atomic and single-file
  bind-mount writers, typed config snapshots/transactions, redacted credential
  brokering, SQLite WAL + CAS tables, gapless SSE/Watch hubs, content-addressed
  caches, single-flight probes, exclusive leases, argv-only process groups,
  declarative reconciliation, `launchd` and `tmux` adapters, HTTP/WS/egress
  security guards, attempt/cooldown ledgers, and partitioned evidence stores.
- `packages/cli/` (`macctl`) — Declarative `plan / check / apply / status / doctor`
  CLI over typed machine profiles (`check` is strictly read-only).
- `packages/workspace/` (`mpworkspace`) — Core browser workspace backend:
  Fetch-Metadata/Origin ingress guard, 6-point browser login form contract,
  passive file metadata & safe asset delivery, server-side reading/open-file
  CAS + SSE watch, single-writer PTY leases with passive anti-hijack, and an
  explicit `OptionalBundle` composition root.
- `packages/web/` — Build-free native ES-module browser frontend (`shared/`,
  `terminal/`, `files/`, `preview/`, `reading/`, opt-in `translate/`,
  `control-panel/`, `voice/`, classic `framehelper.js`,
  `entries/worker-entry.js`, and audited `vendor/manifest.json`).
- `native/tcc-anchor/` — Minimal signed POSIX C process supervisor preserving a
  stable responsible PID for macOS TCC across child upgrades.
- `native/claude-select/` — Zero-dependency pure-Go (`CGO_ENABLED=0`) native CLI,
  floating tmux workbench TUI, and background title watcher for `claude-select`.

### Optional Core (`OPT-CORE` — container & LLM gateway plane)

- `packages/containers/` (`mpcontainers`) — Opt-in Docker Compose v2, resolved
  build-input fingerprinting, and OrbStack readiness adapter.
- `packages/gateway/` (`mpgateway`) — Single attempt/failover executor,
  channel-scoped cooldowns, provider adapters, partitioned thinking/Unicode
  provenance integrity, bounded off-loop telemetry, and release drain control.
- `packages/gateway-harness/` (`mpgateway_harness`) — Optional declarative tool
  algebra, stream commit gate, drift witness, and continuation folding.
- `packages/gateway-offload/` (`mpgateway_offload`) — Optional parent-capped
  subagent routing, fail-closed auto-mode/offload verdicts, and recitation guard.
- `native/frontdoor/` — Independent Go stdlib reverse-proxy frontdoor with FIFO
  bounded admission, zero-buffering SSE (`FlushInterval: -1`), and generation-
  fenced worker drain/rollback IPC.

### Optional Bundles & Integrations (`OPT` — disabled means zero)

- `packages/transcripts/` (`mptranscripts`) — Bounded reverse-tail JSONL
  scanner, FTS5 transcript index, preview matcher, and `TranscriptPort`.
- `packages/knowledge/` (`mpknowledge`) — Obsidian vault FTS5 sync, explicit
  read/write isolation, exclusion-before-ranking, and remote Graphiti adapter.
- `packages/explainer/` (`mpexplainer`) — User-visible explainer jobs with
  immutable retry attempts, witnessed concept handoff, and axiom-verified Lean 4
  checking.
- `packages/documents/` (`mpdocuments`) — Non-regressing `(v, s2v)` translation
  cache, conversion profiles, TeX incremental build lock, and content-keyed
  figure caches.
- `packages/voice/` (`mpvoice`) — Fail-closed human draft approval hub, live
  `/ws/voice` 24 kHz mono PCM16 WebSocket server, realtime/fallback backends,
  and rolling usage meter.
- `packages/notifications/` (`mpnotifications`) — Deduplicated notification
  router with definitive `410 Gone` subscription retirement.
- `packages/ios/` — Native Swift 6 (`VoiceCore`, `VoiceAudio`,
  `VoiceDiagnostics`, `VoiceUI`) background audio shell speaking `/ws/voice`.
- `packages/integrations/{claude,canvas,colab,search-rag,vpnbox,tailscale-lanproxy,rime-rerank,macos-pdf-tools}/` — Opt-in
  integrations for Claude settings/MCP/`claude-select`, managed Canvas LMS,
  numbered Colab slots, parallel Search-RAG with off-loop cache I/O, and split
  desktop/network adapters (Rime, Inkscape/Okular PDF tools, VPNBox, Tailscale/LANProxy).
- `examples/` — Generic declarative profile examples (zero personal data or
  credentials).

## Design Principles

- **Zero personal data or secrets in git.** All personal declarations live in a
  separate private config repository; secret material lives strictly in OS
  Keychain or `0600` local files outside git and iCloud.
- **Standard local OS directories.** Code installs under Homebrew prefix;
  mutable databases live in `~/Library/Application Support/`; caches live in
  `~/Library/Caches/`. Zero `.nosync` or iCloud infrastructure dependencies.
- **Opt-in optional modules.** Disabled modules register zero routes, start zero
  background tasks, pull zero images, and download zero assets.
- **100% isolated tests.** Run the full multi-language test suite without
  touching live services, live `tmux`, or real cloud accounts:
  ```sh
  ./scripts/run-tests.sh
  ```
