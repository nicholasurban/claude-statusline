#!/usr/bin/env python3
"""Portable Claude Code status line.

Reads the Claude Code status-line JSON payload from stdin and prints up to four
width-fitted lines with no layout modes: each line drops lowest-priority
segments until it fits the terminal width.

Line 1: model + effort (+ fast) | folder | git status | elastic context meter
Line 2: [optional label] | session cost | rolling 7-day cost
Line 3: 5h and 7d plan usage with reset countdowns | Claude Code version
Line 4: thread title | copyable session id

Python 3.8+ standard library only. Never raises: any error exits 0 silently so
a broken status line can never disrupt the terminal pane.
"""
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

RESET = "\033[0m"
GRAY = "\033[38;5;245m"
BAR_EMPTY = "\033[38;5;238m"

# Plan usage escalates as the window fills: green -> yellow -> bold orange ->
# bold red -> white on red. Reset countdowns escalate as reset approaches.
USAGE_STEPS = (
    (95, "\033[1;97;41m"),
    (85, "\033[1;38;5;196m"),
    (70, "\033[1;38;5;208m"),
    (50, "\033[38;5;220m"),
    (0, "\033[38;5;71m"),
)
WINDOW_SECONDS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}
RESET_STEPS = (
    (0.05, "\033[1;30;42m"),
    (0.20, "\033[1;38;5;51m"),
    (0.50, "\033[38;5;80m"),
)

# Model -> accent colour
ACCENTS = (
    ("opus-5", "\033[38;5;141m"),
    ("opus-4-7", "\033[38;5;141m"),
    ("opus-4-6", "\033[38;5;173m"),
    ("fable", "\033[38;5;213m"),
    ("opus", "\033[38;5;132m"),
    ("sonnet", "\033[38;5;74m"),
    ("haiku", "\033[38;5;71m"),
)
DEFAULT_ACCENT = "\033[38;5;74m"

ANSI_RE = re.compile(r"\033\[[0-9;]*m")
VS16 = "\ufe0f"
TRANSCRIPT_READ_BYTES = 256 * 1024


# ---------------------------------------------------------------- width utils
def cell_width(text):
    """Display width in terminal cells, ignoring ANSI colour codes.

    Emoji and CJK occupy two cells. A variation-selector-16 upgrades the
    preceding character into emoji (2-cell) presentation.
    """
    text = ANSI_RE.sub("", text)
    width = 0
    for ch in text:
        if ch == VS16:
            width += 1
            continue
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def clip(text, limit):
    """Truncate to `limit` cells, appending an ellipsis when shortened."""
    if limit <= 0:
        return ""
    if cell_width(text) <= limit:
        return text
    if limit == 1:
        return "\u2026"
    out = []
    width = 0
    plain = ANSI_RE.sub("", text)
    for ch in plain:
        if ch == VS16:
            if out and width + 1 <= limit - 1:
                out.append(ch)
                width += 1
            continue
        if unicodedata.combining(ch):
            if out:
                out.append(ch)
            continue
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if width + w > limit - 1:
            break
        out.append(ch)
        width += w
    return "".join(out) + "\u2026"


def fit(segments, budget, sep=" | ", flex=None, flex_min=14):
    """Fit ordered segments into `budget` cells.

    Each segment is (priority, text). Higher priority numbers are dropped first;
    priority 0 is never dropped.

    `flex` names a segment (by index in the original list) that should be
    shrunk down to `flex_min` cells before any drops begin.
    """
    segments = list(segments)
    if flex is not None and 0 <= flex < len(segments) and segments[flex][1]:
        overflow = cell_width(sep.join(t for _, t in segments if t)) - budget
        if overflow > 0:
            prio, text = segments[flex]
            target = max(flex_min, cell_width(text) - overflow)
            if target < cell_width(text):
                segments[flex] = (prio, clip(text, target))

    segs = [(p, t) for p, t in segments if t]
    while segs:
        line = sep.join(t for _, t in segs)
        if cell_width(line) <= budget:
            return line
        worst = max(p for p, _ in segs)
        if worst == 0:
            break
        for i in range(len(segs) - 1, -1, -1):
            if segs[i][0] == worst:
                del segs[i]
                break
    if not segs:
        return ""
    line = sep.join(t for _, t in segs)
    if cell_width(line) <= budget:
        return line
    idx = max(range(len(segs)), key=lambda i: cell_width(segs[i][1]))
    fixed = sum(cell_width(t) for i, (_, t) in enumerate(segs) if i != idx)
    fixed += cell_width(sep) * (len(segs) - 1)
    segs[idx] = (segs[idx][0], clip(segs[idx][1], budget - fixed))
    return sep.join(t for _, t in segs)


# -------------------------------------------------------------------- helpers
def jget(obj, path, default=None):
    cur = obj
    for key in path.split("."):
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur if cur is not None else default


def term_columns():
    """Best-effort terminal width in columns."""
    for source in (os.environ.get("COLUMNS"), os.environ.get("CLAUDE_STATUSLINE_COLS")):
        try:
            cols = int(source)
            if cols >= 20:
                return cols
        except (TypeError, ValueError):
            pass
    for fd in (1, 0, 2):
        try:
            cols = os.get_terminal_size(fd).columns
            if cols >= 20:
                return cols
        except OSError:
            pass
    return 80


def _cost_dir():
    override = os.environ.get("CLAUDE_STATUSLINE_COST_DIR")
    if override:
        return Path(override)
    return Path.home() / ".claude" / "statusline-costs"


def _cache_dir():
    override = os.environ.get("CLAUDE_STATUSLINE_CACHE_DIR")
    if override:
        return Path(override)
    return Path.home() / ".cache" / "claude-statusline"


# ------------------------------------------------------------------ git facts
def _git_facts_uncached(cwd):
    """Return (branch, dirty_count, sync_label); empty branch when not a repo."""
    if not cwd or not os.path.isdir(cwd):
        return "", 0, ""

    def git(*args):
        try:
            res = subprocess.run(
                ("git", "-C", cwd, "--no-optional-locks") + args,
                capture_output=True,
                text=True,
                timeout=3,
            )
            return res.stdout.strip() if res.returncode == 0 else ""
        except Exception:
            return ""

    branch = git("branch", "--show-current")
    if not branch:
        return "", 0, ""
    status_out = git("status", "--porcelain", "-uall")
    dirty = len([ln for ln in status_out.splitlines() if ln])

    if not git("rev-parse", "--abbrev-ref", "@{upstream}"):
        return branch, dirty, "-"

    ago = ""
    git_dir = git("rev-parse", "--git-dir")
    if git_dir:
        fetch_head = Path(git_dir) / "FETCH_HEAD"
        if not fetch_head.is_absolute():
            fetch_head = Path(cwd) / fetch_head
        try:
            delta = time.time() - fetch_head.stat().st_mtime
            if delta < 60:
                ago = "<1m"
            elif delta < 3600:
                ago = f"{int(delta // 60)}m"
            elif delta < 86400:
                ago = f"{int(delta // 3600)}h"
            else:
                ago = f"{int(delta // 86400)}d"
        except OSError:
            pass

    counts = git("rev-list", "--left-right", "--count", "HEAD...@{upstream}").split()
    if len(counts) == 2:
        ahead, behind = counts
        if ahead == "0" and behind == "0":
            sync = f"\u2713{ago}"
        elif behind == "0":
            sync = f"\u2191{ahead}"
        elif ahead == "0":
            sync = f"\u2193{behind}"
        else:
            sync = f"\u2191{ahead}\u2193{behind}"
    else:
        sync = "-"
    return branch, dirty, sync


def _git_cache_key(cwd):
    """Separate real working directories and replaced/retargeted worktrees."""
    real = Path(cwd).resolve()
    identity = [str(real)]
    for parent in (real, *real.parents):
        marker = parent / ".git"
        try:
            st = marker.stat()
            identity.extend((str(marker), st.st_dev, st.st_ino))
            if marker.is_file():
                identity.append(marker.read_text(encoding="utf-8", errors="replace")[:4096])
            break
        except OSError:
            continue
    identity.extend(
        os.environ.get(name, "")
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    )
    return hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()


def git_facts(cwd):
    """Cache Git status for ~15s across renders; fall back to direct git on error."""
    if not cwd or not os.path.isdir(cwd):
        return "", 0, ""
    try:
        ttl = float(os.environ.get("CLAUDE_STATUSLINE_GIT_TTL", "15"))
        if not 0 < ttl <= 300:
            return _git_facts_uncached(cwd)
        directory = _cache_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = _git_cache_key(cwd)
        cache = directory / (key + ".json")

        def read_cache(max_age):
            try:
                data = json.loads(cache.read_text(encoding="utf-8"))
                age = time.time() - data["at"]
                facts = data["facts"]
                if (
                    data["key"] == key
                    and 0 <= age < max_age
                    and isinstance(facts, list)
                    and len(facts) == 3
                    and isinstance(facts[0], str)
                    and type(facts[1]) is int
                    and facts[1] >= 0
                    and isinstance(facts[2], str)
                ):
                    return tuple(facts)
            except (OSError, ValueError, TypeError, KeyError):
                pass
            return None

        facts = read_cache(ttl)
        if facts is not None:
            return facts

        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(directory / (key + ".lock"), flags, 0o600), "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return read_cache(ttl * 2) or ("", 0, "")
            facts = read_cache(ttl)
            if facts is not None:
                return facts
            facts = _git_facts_uncached(cwd)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=directory,
                    prefix=key + ".",
                    delete=False,
                ) as stream:
                    temporary = stream.name
                    json.dump({"key": key, "at": time.time(), "facts": facts}, stream)
                os.replace(temporary, cache)
            except OSError:
                pass
            finally:
                if temporary and os.path.exists(temporary):
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass
            return facts
    except (OSError, ValueError, TypeError):
        return _git_facts_uncached(cwd)


# --------------------------------------------------------------- cost history
def _safe_session_filename(session_id):
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", session_id).strip("._")
    if not cleaned:
        cleaned = hashlib.sha256(session_id.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{cleaned}.json"


def record_cost(session_id, cost, now=None):
    """Record one small JSON file per session under ~/.claude/statusline-costs/."""
    if not session_id:
        return
    try:
        cost_val = float(cost or 0)
    except (TypeError, ValueError):
        cost_val = 0.0
    now_ts = time.time() if now is None else now
    try:
        directory = _cost_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / _safe_session_filename(session_id)
        try:
            st = path.stat()
            if now_ts - st.st_mtime < 15:
                existing = json.loads(path.read_text(encoding="utf-8"))
                if existing.get("cost") == cost_val:
                    return
        except (OSError, ValueError, TypeError):
            pass

        rec = {
            "session_id": session_id,
            "cost": cost_val,
            "ts": int(now_ts),
        }
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=directory,
                prefix=".cost.",
                delete=False,
            ) as stream:
                temporary = stream.name
                json.dump(rec, stream)
            os.replace(temporary, path)
        finally:
            if temporary and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
    except Exception:
        pass


def week_cost(session_id, session_cost, now=None):
    """Sum session costs from the last 7 days and prune files older than 30 days."""
    try:
        now_ts = time.time() if now is None else now
        week_cutoff = now_ts - 7 * 86400
        prune_cutoff = now_ts - 30 * 86400
        directory = _cost_dir()
        total = 0.0
        seen = set()
        if directory.is_dir():
            for path in directory.glob("*.json"):
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                if mtime < prune_cutoff:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    continue
                if mtime < week_cutoff:
                    continue
                try:
                    rec = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                sid = rec.get("session_id")
                if not sid or sid in seen:
                    continue
                seen.add(sid)
                try:
                    total += float(rec.get("cost", 0) or 0)
                except (TypeError, ValueError):
                    pass

        try:
            cur_cost = float(session_cost or 0)
        except (TypeError, ValueError):
            cur_cost = 0.0
        if session_id not in seen:
            total += cur_cost
        return total if total > 0 else None
    except Exception:
        return None


# ----------------------------------------------------------- context & usage
def compact_window():
    """Auto-compaction threshold in tokens, or 0 when not configured.

    Checks CLAUDE_CODE_AUTO_COMPACT_WINDOW in the environment first, then the
    `env` block of `$CLAUDE_CONFIG_DIR/settings.json` or `~/.claude/settings.json`.
    """
    raw = os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "")
    if not raw:
        cfg_env = os.environ.get("CLAUDE_CONFIG_DIR")
        cfg = Path(cfg_env) if cfg_env else (Path.home() / ".claude")
        try:
            settings = json.loads((cfg / "settings.json").read_text(encoding="utf-8"))
            env_block = settings.get("env") if isinstance(settings, dict) else {}
            if isinstance(env_block, dict):
                raw = str(env_block.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", ""))
        except Exception:
            raw = ""
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def context_stats(payload):
    """Return (pct, prefix, label) for the context window."""
    raw_max = jget(payload, "context_window.context_window_size", 200_000) or 200_000
    try:
        max_ctx = max(1, int(raw_max))
    except (TypeError, ValueError):
        max_ctx = 200_000
    compact = compact_window()
    if compact:
        max_ctx = min(max_ctx, compact)
    usage = jget(payload, "context_window.current_usage", {}) or {}
    if not isinstance(usage, dict):
        usage = {}
    used = 0
    for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        val = usage.get(key, 0) or 0
        try:
            used += int(val)
        except (TypeError, ValueError):
            pass
    prefix = ""
    if used <= 0:
        used, prefix = 20_000, "~"
    pct = min(100, used * 100 // max_ctx)
    max_k = max_ctx // 1000
    label = f"{max_k // 1000}M" if max_k >= 1000 else f"{max_k}k"
    return pct, prefix, label


def render_bar(pct, cells, accent):
    """Draw the elastic 0-10 cell context meter."""
    if cells <= 0:
        return ""
    out = []
    for i in range(cells):
        progress = pct - (i * 100 // cells)
        if progress >= 8:
            out.append(f"{accent}\u2588{RESET}")
        elif progress >= 3:
            out.append(f"{accent}\u2584{RESET}")
        else:
            out.append(f"{BAR_EMPTY}\u2591{RESET}")
    return "".join(out)


def usage_colour(pct):
    for floor, colour in USAGE_STEPS:
        if pct >= floor:
            return colour
    return USAGE_STEPS[-1][1]


def countdown(seconds):
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m"


def usage_segment(payload, window, label, now=None):
    """Format `5h 42% ↻1h20m` with urgency colours."""
    value = jget(payload, f"rate_limits.{window}.used_percentage")
    if not isinstance(value, (int, float)):
        return ""
    pct = int(value)
    seg = f"{label} {usage_colour(pct)}{pct}%{RESET}{GRAY}"
    resets_at = jget(payload, f"rate_limits.{window}.resets_at")
    if isinstance(resets_at, (int, float)) and resets_at > 0:
        remaining = resets_at - (time.time() if now is None else now)
        if remaining <= 0:
            return seg
        share = remaining / WINDOW_SECONDS[window]
        colour = next((c for limit, c in RESET_STEPS if share <= limit), GRAY)
        seg += f" {colour}\u21bb{countdown(remaining)}{RESET}{GRAY}"
    return seg


# -------------------------------------------------------------- thread title
def _clean_title(text):
    if not isinstance(text, str):
        return ""
    return " ".join(text.split()).strip()


def transcript_title(transcript_path):
    """Extract the latest /rename or ai-title from a Claude Code JSONL transcript."""
    if not transcript_path or not isinstance(transcript_path, str):
        return ""
    try:
        path = Path(transcript_path)
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > TRANSCRIPT_READ_BYTES:
                fh.seek(size - TRANSCRIPT_READ_BYTES)
                fh.readline()  # discard partial line
            data = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""

    explicit = ""
    auto = ""
    for line in data.splitlines():
        if '"custom-title"' not in line and '"agent-name"' not in line and '"ai-title"' not in line:
            continue
        try:
            rec = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(rec, dict):
            continue
        kind = rec.get("type")
        if kind == "custom-title":
            val = _clean_title(rec.get("customTitle"))
            if val:
                explicit = val
        elif kind == "agent-name":
            val = _clean_title(rec.get("agentName"))
            if val:
                explicit = val
        elif kind == "ai-title":
            val = _clean_title(rec.get("aiTitle"))
            if val:
                auto = val
    return explicit or auto


def thread_topic(payload):
    """Resolve thread title from payload session_name or transcript fallback."""
    name = _clean_title(payload.get("session_name"))
    if name:
        return name
    return transcript_title(payload.get("transcript_path", ""))


# ---------------------------------------------------------------------- main
def render(payload, cols=None, now=None):
    """Render status lines for `payload` and return a list of formatted lines."""
    if not isinstance(payload, dict):
        return []

    width = term_columns() if cols is None else cols
    budget = max(24, width - 4)

    model_id = str(jget(payload, "model.id", "") or "")
    accent = DEFAULT_ACCENT
    for token, colour in ACCENTS:
        if token in model_id:
            accent = colour
            break

    raw_model = str(jget(payload, "model.display_name", "?") or "?")
    model = re.sub(r"\s*\([^)]*\)", "", raw_model).strip() or "?"
    effort = str(jget(payload, "effort.level", "") or "").lower().strip()
    if payload.get("fast_mode"):
        effort = f"{effort} fast".strip()
    if effort:
        model = f"{model} {effort}"

    cwd = str(payload.get("cwd") or jget(payload, "workspace.current_dir", "") or "")
    directory = os.path.basename(cwd.rstrip("/")) or "?"
    branch, dirty, sync = git_facts(cwd)

    lines = []

    # ---- line 1: model | folder | git | context meter
    pct, prefix, ctx_label = context_stats(payload)
    ctx_text = f"{prefix}{pct}%/{ctx_label}"
    git_full = ""
    if branch:
        git_full = f"\U0001F500{branch}" + (f" ({dirty}\u26A0 {sync})" if dirty else f" ({sync})")
    git_slim = f"\U0001F500{branch}" if branch else ""

    def line1_for(git_seg):
        return fit(
            [
                (0, f"{accent}{model}{GRAY}"),
                (0, f"\U0001F4C1{directory}"),
                (2, git_seg),
                (0, ctx_text),
            ],
            budget,
        )

    line1 = line1_for(git_full)
    if git_full and git_full not in line1 and git_slim:
        candidate = line1_for(git_slim)
        if git_slim in candidate:
            line1 = candidate

    spare = budget - cell_width(line1) - 1
    bar = render_bar(pct, max(0, min(10, spare)), accent)
    if bar:
        line1 = line1.replace(ctx_text, f"{bar} {GRAY}{ctx_text}", 1)
    lines.append(f"{GRAY}{line1}{RESET}")

    # ---- line 2: [optional label] | session cost | rolling 7-day cost
    try:
        sess_cost = float(jget(payload, "cost.total_cost_usd", 0) or 0)
    except (TypeError, ValueError):
        sess_cost = 0.0
    session_id = str(payload.get("session_id") or "")
    record_cost(session_id, sess_cost, now=now)
    wk = week_cost(session_id, sess_cost, now=now)
    label = os.environ.get("CLAUDE_STATUSLINE_LABEL", "").strip()
    line2 = fit(
        [
            (1, label),
            (0, f"{accent}${sess_cost:.2f}{GRAY}"),
            (2, f"7d ${wk:.2f}" if wk else ""),
        ],
        budget,
    )
    lines.append(f"{GRAY}{line2}{RESET}")

    # ---- line 3: plan usage | Claude Code version
    usage = " \u00b7 ".join(
        seg
        for seg in (
            usage_segment(payload, "five_hour", "5h", now=now),
            usage_segment(payload, "seven_day", "7d", now=now),
        )
        if seg
    )
    running = str(payload.get("version") or "").strip()
    version_seg = f"v{running}" if running else ""
    line3 = fit(
        [
            (0, f"\U0001F4CA{usage}" if usage else ""),
            (0, version_seg),
        ],
        budget,
    )
    if line3:
        lines.append(f"{GRAY}{line3}{RESET}")

    # ---- line 4: thread title | copyable session id
    topic = thread_topic(payload)
    line4 = fit(
        [
            (3, f"\U0001F9F5{topic}" if topic else ""),
            (0, session_id),
        ],
        budget,
        flex=0,
    )
    if line4:
        lines.append(f"{GRAY}{line4}{RESET}")

    return lines


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return
    for line in render(payload):
        print(line)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
