# MaCtrl (`mactrl`)

Declarative macOS workstation CLI (`mpcli`) and host lifecycle manager (`mphost` + C `tcc-anchor`).
Reconciles leaf-only Homebrew declarations, multi-package-manager plugins (`brew`, `uv`, `npm`,
`cargo`), shell/toolchain environments, fonts, apps, LaunchAgents, and a stable macOS TCC anchor bundle.

## Installation

Install the macOS bootstrapper & TCC anchor via Homebrew (Layer 1):

```bash
brew tap niuyuanzhao/mactrl && brew install mactrl

# Initialize a starter declarative profile, add plugins, and run full sync:
mactrl init
mactrl plugin add github:niuyuanzhao/mactrl-docker@main
mactrl sync
```

`mactrl` provisions and maintains the single rolling `uv` Python environment (`mactrl sync-python`,
Layer 2) where all standalone MaCtrl Python tools live.

## Leaf-Only Homebrew & Single-Source Plugins

- `mactrl install|uninstall|tap|untap` records **only** the explicitly requested leaf targets in
  `homebrew.toml` (never dumps transitive dependencies) and self-pins `mactrl` so cleanup can never
  uninstall the bootstrapper.
- `mactrl brew-prune-leaves [--apply]` audits or prunes transitive formulae from legacy declarations.
- Add plugins with a single `source:` line (`path:<dir>`, `github:<owner>/<repo>[@<ref>]`, or
  `pypi:<spec>`) via `mactrl plugin add|remove|enable|disable|update|list`. MaCtrl automatically
  merges (deduplicated in memory, without mutating user declaration files) each active plugin's
  `requires:` across Homebrew, Python (`uv`), `npm`, and `cargo`, plus its phases, commands, and
  inventory providers. Unloading a plugin lets unused exclusive dependencies be reclaimed on the
  next `mactrl sync`.

## Native TCC Anchor Build

```bash
BUILD_DIR=/tmp/tcc-anchor-build make -C native/tcc-anchor
```

## Testing

```bash
pytest
```
