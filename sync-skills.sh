#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
SKILL_NAME="youtube-illustrated-report"

ROOTS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --target|-t)
      [[ $# -ge 2 ]] || { echo "Error: --target requires a directory path" >&2; exit 2; }
      ROOTS+=("$2")
      shift 2
      ;;
    --help|-h)
      echo "Usage: $0 [--target <skills_root_dir>]..."
      echo "Syncs $SKILL_NAME into one or more agent skills directories and validates frontmatters."
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ ${#ROOTS[@]} -eq 0 ]]; then
  for candidate in "$HOME/.gemini/config/skills" "$HOME/.agents/skills"; do
    if [[ -d "$candidate" ]]; then
      ROOTS+=("$candidate")
    fi
  done
  if [[ ${#ROOTS[@]} -eq 0 ]]; then
    ROOTS+=("$HOME/.agents/skills")
  fi
fi

for root in "${ROOTS[@]}"; do
  dest="$root/$SKILL_NAME"
  mkdir -p "$dest/scripts"
  cp "$DIR/SKILL.md" "$dest/SKILL.md"
  [[ -f "$DIR/LICENSE" ]] && cp "$DIR/LICENSE" "$dest/LICENSE"
  rsync -a --delete \
    --exclude '__pycache__' \
    --exclude '*.pyc' \
    --exclude '.DS_Store' \
    "$DIR/scripts/" "$dest/scripts/"
  chmod +x "$dest/scripts/fetch_transcript.py" "$dest/scripts/capture_frames.py" "$dest/scripts/render_html.py"
  echo "Synced $dest"
done

python3 - "${ROOTS[@]}" <<'PY'
import glob
import os
import re
import sys

def validate_dir(base_dir: str) -> None:
    pattern = os.path.join(os.path.expanduser(base_dir), "*", "SKILL.md")
    files = sorted(glob.glob(pattern))
    names = {}
    errors = []

    for path in files:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()

        if not text.startswith("---\n"):
            errors.append(f"{path}: missing opening YAML frontmatter '---'")
            continue
        end_idx = text.find("\n---", 4)
        if end_idx == -1:
            errors.append(f"{path}: missing closing YAML frontmatter '---'")
            continue

        fm = text[4:end_idx]
        m_name = re.search(r"^name:\s*(.+?)\s*$", fm, flags=re.MULTILINE)
        m_desc = re.search(r"^description:\s*(.*)$", fm, flags=re.MULTILINE)
        if not m_name or not m_name.group(1).strip().strip("'\""):
            errors.append(f"{path}: missing or empty frontmatter 'name'")
            continue
        if not m_desc:
            errors.append(f"{path}: missing frontmatter 'description'")
            continue

        name = m_name.group(1).strip().strip("'\"")
        if name in names:
            errors.append(f"Duplicate skill name '{name}': {names[name]} and {path}")
        else:
            names[name] = path

    if errors:
        for err in errors:
            print(f"[ERROR] {err}", file=sys.stderr)
        sys.exit(1)

    print(f"[OK] {base_dir}: {len(files)} skills validated, {len(names)} unique names, 0 conflicts.")

for target_root in sys.argv[1:]:
    validate_dir(target_root)
PY
