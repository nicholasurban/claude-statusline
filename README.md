# claude-statusline

A standalone, zero-dependency Claude Code status line in Python 3.8+ (standard library only).

Every terminal width uses the same four lines. Instead of switching layout modes at an arbitrary column threshold, each line drops its lowest-priority segments and shrinks the context meter smoothly until it fits.

## What it shows

```text
Opus 4.7 high | my-project | 🔀main (2⚠ ↑1) | ████▄░░░░░ 45%/200k
$1.24 | 7d $18.40
📊5h 42% ↻2h15m · 7d 61% ↻3d12h | v2.1.120
🧵Refactor auth middleware | 550e8400-e29b-41d4-a716-446655440000
```

1. **Line 1:** Model display name (parenthetical suffix stripped) + effort level (+ `fast` when fast mode is on), folder name, git branch with dirty count and ahead/behind sync status (degrades to branch-only, then drops when narrow), and an elastic 0-10 cell context meter + percentage (measured against `CLAUDE_CODE_AUTO_COMPACT_WINDOW` when smaller than the model window).
2. **Line 2:** Optional custom label (`CLAUDE_STATUSLINE_LABEL`), current session cost, and rolling 7-day cost (tracked per session under `~/.claude/statusline-costs/`, with files older than 30 days pruned automatically).
3. **Line 3:** 5-hour and 7-day plan usage from Claude Code's `rate_limits` payload with reset countdowns and green/yellow/orange/red colour escalation, plus the Claude Code version. When `rate_limits` is absent, only the version is shown.
4. **Line 4:** Thread title (from `/rename` or the transcript's `ai-title`) and the full session ID (never dropped, so it can always be copied for `claude --resume`).

Git status is cached for 15 seconds under `~/.cache/claude-statusline/` using atomic writes and `git --no-optional-locks`. Any error exits 0 silently so a status line failure never disrupts your pane.

## Install

Requirements: `python3` (3.8+) and `git` on macOS or Linux.

```bash
git clone <repo-url> claude-statusline
cd claude-statusline
./install.sh
```

`install.sh` backs up your existing `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json` to `settings.json.bak-<timestamp>`, preserves all other settings, and points `statusLine` at `python3 <clone-path>/statusline.py`. Re-running `./install.sh` is idempotent.

## Update

```bash
cd claude-statusline
git pull
```

Nothing else is needed because `settings.json` points directly at your clone.

## Uninstall

```bash
cd claude-statusline
./install.sh --uninstall
```

This removes `statusLine` from `settings.json` only if it points at this clone (after creating a timestamped backup).

## Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Config directory used by `install.sh` and for reading `settings.json` `env.CLAUDE_CODE_AUTO_COMPACT_WINDOW`. |
| `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | (from `settings.json` or model window) | Token threshold used as the context percentage denominator when smaller than the model window. |
| `CLAUDE_STATUSLINE_LABEL` | *(unset)* | Optional short label prepended to line 2 (for example, a profile or environment name). |
| `COLUMNS` / `CLAUDE_STATUSLINE_COLS` | detected TTY width (or `80`) | Override terminal column width. |
| `CLAUDE_STATUSLINE_GIT_TTL` | `15` | Git status cache TTL in seconds (`1` to `300`; `0` disables caching). |
| `CLAUDE_STATUSLINE_CACHE_DIR` | `~/.cache/claude-statusline` | Directory for cached git status files. |
| `CLAUDE_STATUSLINE_COST_DIR` | `~/.claude/statusline-costs` | Directory for per-session cost JSON files. |

## Tests

```bash
python3 -m unittest discover -s tests
```

## License

MIT. See [LICENSE](LICENSE).
