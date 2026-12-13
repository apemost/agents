# Agents

Shared instructions and configuration for coding agents.

## Install

The project requires Python 3.14 or newer. The installer runs its Python scripts with `uv` or a prepared project `.venv`. Syncing skills also requires `npx`.

Run from the repository root.

```bash
./install.sh
```

The skills and plugins step uses `npx skills` for all agents listed in
`skills.yaml`. It also installs the native plugins from `apemost/skills` for
Claude Code, Codex, and OpenCode v2 when their CLIs are available. Claude Code
exposes both personal and plugin skills. Codex uses the plugin copies of
`task-manager` and `use-subagents`. Review and trust the recovery hook in
Codex with `/hooks`.

Skill sync stops before running `npx` if an Antigravity target under
`~/.gemini/config/skills/` is a private directory or links elsewhere. The
installer reports the conflicting path and preserves its contents.

The OpenCode plugin follows the `main` branch. It provides `task-manager`
and `use-subagents` when those skill IDs are missing and adds recovery
guidance to the first model request after compaction. Antigravity CLI and
Kimi Code CLI use the shared task recovery instruction in `AGENTS.md`.

When migrating an existing installation, remove the old `SessionStart`
entries for `session-start-task-manager.py`. Keep any user or third-party
hooks.
