#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 [--uninstall]" >&2
}

ACTION="install"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall)
      ACTION="uninstall"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage
      exit 1
      ;;
  esac
done

for cmd in python3 git; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: $cmd is required but was not found on PATH." >&2
    exit 1
  fi
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
STATUSLINE_PY="$SCRIPT_DIR/statusline.py"
if [[ ! -f "$STATUSLINE_PY" ]]; then
  echo "Error: statusline.py not found at $STATUSLINE_PY" >&2
  exit 1
fi

CONFIG_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
SETTINGS_PATH="$CONFIG_DIR/settings.json"

python3 - "$ACTION" "$SETTINGS_PATH" "$STATUSLINE_PY" <<'PY'
import json
import os
import shlex
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

action, settings_arg, script_arg = sys.argv[1:4]
settings_path = Path(settings_arg)
script_path = Path(script_arg).resolve()
expected_command = f"python3 {shlex.quote(str(script_path))}"
desired_entry = {
    "type": "command",
    "command": expected_command,
    "padding": 0,
}


def atomic_write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".settings.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp = fh.name
            json.dump(data, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def backup_file(path):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.parent / f"{path.name}.bak-{stamp}"
    counter = 1
    while backup.exists():
        backup = path.parent / f"{path.name}.bak-{stamp}-{counter}"
        counter += 1
    shutil.copy2(path, backup)
    return backup


def points_to_this_clone(entry):
    if not isinstance(entry, dict):
        return False
    cmd = entry.get("command")
    if not isinstance(cmd, str):
        return False
    if cmd == expected_command or str(script_path) in cmd:
        return True
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    for token in tokens:
        try:
            if Path(token).expanduser().resolve() == script_path:
                return True
        except OSError:
            continue
    return False


if action == "install":
    if settings_path.exists():
        raw = settings_path.read_text(encoding="utf-8").strip()
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            print(f"Error: {settings_path} must contain a JSON object.", file=sys.stderr)
            sys.exit(1)
        if data.get("statusLine") == desired_entry:
            print(f"Already configured: {settings_path} already points to {script_path}")
            sys.exit(0)
        backup = backup_file(settings_path)
        data["statusLine"] = desired_entry
        atomic_write_json(settings_path, data)
        print(f"Backed up {settings_path} to {backup}")
        print(f"Updated statusLine in {settings_path} -> {expected_command}")
    else:
        data = {"statusLine": desired_entry}
        atomic_write_json(settings_path, data)
        print(f"Created {settings_path} with statusLine -> {expected_command}")

elif action == "uninstall":
    if not settings_path.exists():
        print(f"Nothing to uninstall: {settings_path} does not exist.")
        sys.exit(0)
    raw = settings_path.read_text(encoding="utf-8").strip()
    data = json.loads(raw) if raw else {}
    if not isinstance(data, dict):
        print(f"Error: {settings_path} must contain a JSON object.", file=sys.stderr)
        sys.exit(1)
    if "statusLine" not in data:
        print(f"Nothing to uninstall: no statusLine entry in {settings_path}.")
        sys.exit(0)
    if not points_to_this_clone(data["statusLine"]):
        print(
            f"Left {settings_path} unchanged: statusLine points to a different command "
            f"({data['statusLine'].get('command', '')})."
        )
        sys.exit(0)
    backup = backup_file(settings_path)
    del data["statusLine"]
    atomic_write_json(settings_path, data)
    print(f"Backed up {settings_path} to {backup}")
    print(f"Removed statusLine from {settings_path}")
PY
