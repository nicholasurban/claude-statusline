import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STATUSLINE_SCRIPT = REPO_ROOT / "statusline.py"
INSTALL_SCRIPT = REPO_ROOT / "install.sh"

sys.path.insert(0, str(REPO_ROOT))
import statusline  # noqa: E402


def strip_ansi(text):
    return statusline.ANSI_RE.sub("", text)


def sample_payload(cwd="/tmp/sample-project", now=1_700_000_000):
    return {
        "session_id": "550e8400-e29b-41d4-a716-446655440000",
        "session_name": "Refactor auth middleware",
        "version": "2.1.120",
        "cwd": cwd,
        "model": {
            "id": "claude-opus-4-7",
            "display_name": "Opus 4.7 (1M context)",
        },
        "effort": {"level": "high"},
        "fast_mode": False,
        "context_window": {
            "context_window_size": 1_000_000,
            "current_usage": {
                "input_tokens": 50_000,
                "cache_read_input_tokens": 30_000,
                "cache_creation_input_tokens": 10_000,
            },
        },
        "cost": {"total_cost_usd": 1.25},
        "rate_limits": {
            "five_hour": {
                "used_percentage": 42,
                "resets_at": now + 3600 + 20 * 60,
            },
            "seven_day": {
                "used_percentage": 75,
                "resets_at": now + 2 * 86400 + 5 * 3600,
            },
        },
    }


class TestStatusline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.cost_dir = self.tmp_path / "costs"
        self.cache_dir = self.tmp_path / "cache"
        self.config_dir = self.tmp_path / "claude-config"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.project_dir = self.tmp_path / "demo-repo"
        self.project_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _base_env(self, extra=None):
        env = os.environ.copy()
        env["HOME"] = str(self.tmp_path)
        env["CLAUDE_CONFIG_DIR"] = str(self.config_dir)
        env["CLAUDE_STATUSLINE_COST_DIR"] = str(self.cost_dir)
        env["CLAUDE_STATUSLINE_CACHE_DIR"] = str(self.cache_dir)
        env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
        env.pop("CLAUDE_STATUSLINE_LABEL", None)
        env.pop("COLUMNS", None)
        env.pop("CLAUDE_STATUSLINE_COLS", None)
        if extra:
            env.update(extra)
        return env

    def _run_cli(self, stdin_text, extra_env=None):
        return subprocess.run(
            [sys.executable, str(STATUSLINE_SCRIPT)],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=self._base_env(extra_env),
            timeout=10,
        )

    def test_sample_payload_renders_four_lines(self):
        now = int(time.time())
        payload = sample_payload(cwd=str(self.project_dir), now=now)
        res = self._run_cli(json.dumps(payload), extra_env={"COLUMNS": "160"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stderr, "")
        lines = res.stdout.splitlines()
        self.assertEqual(len(lines), 4)

        plain = [strip_ansi(ln) for ln in lines]
        self.assertIn("Opus 4.7 high", plain[0])
        self.assertNotIn("(1M context)", plain[0])
        self.assertIn("demo-repo", plain[0])
        self.assertIn("9%/1M", plain[0])

        self.assertIn("$1.25", plain[1])
        self.assertIn("7d $1.25", plain[1])

        self.assertIn("5h 42%", plain[2])
        self.assertIn("7d 75%", plain[2])
        self.assertIn("v2.1.120", plain[2])

        self.assertIn("Refactor auth middleware", plain[3])
        self.assertIn("550e8400-e29b-41d4-a716-446655440000", plain[3])

    def test_width_40_and_160_both_fit(self):
        now = int(time.time())
        payload = sample_payload(cwd=str(self.project_dir), now=now)
        payload["session_name"] = "A very long thread title that should gracefully shrink or drop"

        for width in (40, 160):
            res = self._run_cli(json.dumps(payload), extra_env={"COLUMNS": str(width)})
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = res.stdout.splitlines()
            self.assertEqual(len(lines), 4)
            for ln in lines:
                cells = statusline.cell_width(strip_ansi(ln))
                self.assertLessEqual(
                    cells,
                    width,
                    f"Line exceeded width {width} ({cells} cells): {strip_ansi(ln)!r}",
                )
            # Full session id is never dropped at width 40 or 160.
            self.assertIn(payload["session_id"], strip_ansi(lines[3]))

    def test_missing_fields_empty_stdin_and_invalid_json_exit_zero(self):
        for raw in ("", "   \n", "{not valid json", "null", "[]", "{}"):
            res = self._run_cli(raw, extra_env={"COLUMNS": "100"})
            self.assertEqual(res.returncode, 0, f"Failed for input {raw!r}: {res.stderr}")
            self.assertEqual(res.stderr, "", f"Unexpected stderr for {raw!r}: {res.stderr}")

    def test_no_rate_limits_shows_only_version_on_line_3(self):
        payload = sample_payload(cwd=str(self.project_dir))
        payload.pop("rate_limits", None)
        res = self._run_cli(json.dumps(payload), extra_env={"COLUMNS": "120"})
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = [strip_ansi(ln) for ln in res.stdout.splitlines()]
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[2].strip(), "v2.1.120")

    def test_compact_window_percent_math_env_and_settings(self):
        payload = sample_payload(cwd=str(self.project_dir))
        # Total used tokens in sample_payload = 50k + 30k + 10k = 90_000.
        # Model window is 1_000_000. With compact window = 200_000 => 45%/200k.
        res_env = self._run_cli(
            json.dumps(payload),
            extra_env={"COLUMNS": "120", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000"},
        )
        self.assertEqual(res_env.returncode, 0)
        line1_env = strip_ansi(res_env.stdout.splitlines()[0])
        self.assertIn("45%/200k", line1_env)

        # Fallback to $CLAUDE_CONFIG_DIR/settings.json env block: 180_000 => 50%/180k.
        (self.config_dir / "settings.json").write_text(
            json.dumps({"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "180000"}}),
            encoding="utf-8",
        )
        res_cfg = self._run_cli(json.dumps(payload), extra_env={"COLUMNS": "120"})
        self.assertEqual(res_cfg.returncode, 0)
        line1_cfg = strip_ansi(res_cfg.stdout.splitlines()[0])
        self.assertIn("50%/180k", line1_cfg)

        # Compact window larger than model window should not enlarge denominator.
        payload["context_window"]["context_window_size"] = 100_000
        res_cap = self._run_cli(
            json.dumps(payload),
            extra_env={"COLUMNS": "120", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "500000"},
        )
        self.assertEqual(res_cap.returncode, 0)
        line1_cap = strip_ansi(res_cap.stdout.splitlines()[0])
        self.assertIn("90%/100k", line1_cap)

    def test_optional_label_and_fast_mode_and_transcript_title(self):
        transcript = self.tmp_path / "transcript.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps({"type": "ai-title", "aiTitle": "Initial AI Topic"}),
                    json.dumps({"type": "custom-title", "customTitle": "Renamed Thread"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        payload = sample_payload(cwd=str(self.project_dir))
        payload["fast_mode"] = True
        payload.pop("session_name", None)
        payload["transcript_path"] = str(transcript)

        res = self._run_cli(
            json.dumps(payload),
            extra_env={"COLUMNS": "140", "CLAUDE_STATUSLINE_LABEL": "team-dev"},
        )
        self.assertEqual(res.returncode, 0)
        lines = [strip_ansi(ln) for ln in res.stdout.splitlines()]
        self.assertIn("Opus 4.7 high fast", lines[0])
        self.assertIn("team-dev", lines[1])
        self.assertIn("Renamed Thread", lines[3])

    def test_rolling_7d_cost_and_30d_pruning(self):
        self.cost_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()

        recent = self.cost_dir / "sess-recent.json"
        recent.write_text(json.dumps({"session_id": "sess-recent", "cost": 2.50, "ts": int(now - 3600)}))
        os.utime(recent, (now - 3600, now - 3600))

        ten_days = self.cost_dir / "sess-10d.json"
        ten_days.write_text(json.dumps({"session_id": "sess-10d", "cost": 10.00, "ts": int(now - 10 * 86400)}))
        os.utime(ten_days, (now - 10 * 86400, now - 10 * 86400))

        stale = self.cost_dir / "sess-40d.json"
        stale.write_text(json.dumps({"session_id": "sess-40d", "cost": 99.00, "ts": int(now - 40 * 86400)}))
        os.utime(stale, (now - 40 * 86400, now - 40 * 86400))

        payload = sample_payload(cwd=str(self.project_dir))
        res = self._run_cli(json.dumps(payload), extra_env={"COLUMNS": "120"})
        self.assertEqual(res.returncode, 0)
        line2 = strip_ansi(res.stdout.splitlines()[1])
        # 2.50 (recent) + 1.25 (current) = 3.75; 10d and 40d excluded
        self.assertIn("7d $3.75", line2)
        self.assertTrue(ten_days.exists())
        self.assertFalse(stale.exists(), "Files older than 30 days should be pruned")


class TestInstallScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.config_dir = self.tmp_path / "claude-config"

    def tearDown(self):
        self.tmp.cleanup()

    def _run_install(self, *args):
        env = os.environ.copy()
        env["CLAUDE_CONFIG_DIR"] = str(self.config_dir)
        return subprocess.run(
            ["bash", str(INSTALL_SCRIPT), *args],
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
        )

    def test_install_preserves_keys_is_idempotent_and_uninstalls(self):
        self.config_dir.mkdir(parents=True, exist_ok=True)
        settings_file = self.config_dir / "settings.json"
        settings_file.write_text(
            json.dumps({"theme": "dark", "env": {"FOO": "bar"}}, indent=2) + "\n",
            encoding="utf-8",
        )

        # First install adds statusLine, preserves other keys, creates backup.
        r1 = self._run_install()
        self.assertEqual(r1.returncode, 0, r1.stderr)
        data1 = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertEqual(data1["theme"], "dark")
        self.assertEqual(data1["env"], {"FOO": "bar"})
        expected_cmd = f"python3 {STATUSLINE_SCRIPT.resolve()}"
        self.assertEqual(
            data1["statusLine"],
            {"type": "command", "command": expected_cmd, "padding": 0},
        )
        backups_after_install = list(self.config_dir.glob("settings.json.bak-*"))
        self.assertEqual(len(backups_after_install), 1)

        # Re-run is idempotent (no new backup, settings unchanged).
        r2 = self._run_install()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("Already configured", r2.stdout)
        self.assertEqual(len(list(self.config_dir.glob("settings.json.bak-*"))), 1)

        # Uninstall removes statusLine and preserves other keys.
        r3 = self._run_install("--uninstall")
        self.assertEqual(r3.returncode, 0, r3.stderr)
        data3 = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertNotIn("statusLine", data3)
        self.assertEqual(data3["theme"], "dark")
        self.assertEqual(data3["env"], {"FOO": "bar"})

        # Second uninstall is a clean no-op.
        r4 = self._run_install("--uninstall")
        self.assertEqual(r4.returncode, 0, r4.stderr)

    def test_install_creates_missing_settings_and_uninstall_ignores_other_command(self):
        r1 = self._run_install()
        self.assertEqual(r1.returncode, 0, r1.stderr)
        settings_file = self.config_dir / "settings.json"
        self.assertTrue(settings_file.exists())

        # Replace statusLine with a different command; --uninstall must leave it alone.
        other = {"type": "command", "command": "python3 /opt/other/status.py", "padding": 0}
        settings_file.write_text(json.dumps({"statusLine": other}), encoding="utf-8")
        r2 = self._run_install("--uninstall")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertEqual(data["statusLine"], other)


if __name__ == "__main__":
    unittest.main()
