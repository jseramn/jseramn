"""Publish derived profile telemetry without copying the private export into Git."""

import argparse
import fnmatch
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REMOTE = os.environ.get("TELEMETRY_REMOTE", "https://github.com/jseramn/jseramn.git")
EXPORT = Path(os.environ.get("TOKEN_MONITOR_EXPORT", Path.home() / "usage-registry" / "token-monitor-export.json"))
STATE_DIR = Path(os.environ.get("TELEMETRY_STATE_DIR", Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "state")) / "jseramn-telemetry"))
ALLOWLIST = ("README.md", "assets/harness-*.svg", "assets/model-*.svg", "assets/*-tokens.svg", "assets/*-cost.svg", "assets/activity.svg")
PRIVATE_PATH = re.compile(r"(?i)(?<![a-z])[a-z]:[\\/]|file:/|\\\\[^\\\s]+\\|/(?:users|home)/[^/\s]+/")
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
IMAGE = re.compile(r'<img src="(assets/[^"]+)"')
MAX_ASSET_BYTES = 5 * 1024 * 1024
RECENT_CHECK = timedelta(hours=20)


class PublishError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def now_utc():
    return datetime.now(timezone.utc)


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def run(args, cwd=None, env=None, timeout=180, code="command_failed", allowed=(0,)):
    try:
        result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PublishError(code) from error
    if result.returncode not in allowed:
        raise PublishError(code)
    return result


def validate_export(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        generated = parse_time(data["generatedAt"])
        if data["app"]["name"] != "token-monitor" or not isinstance(data["daily"], list):
            raise ValueError("Unexpected export schema")
        if not any(row.get("month") == generated.strftime("%Y-%m") for row in data["monthly"]):
            raise ValueError("Current month missing")
        if generated > now_utc() + timedelta(minutes=10):
            raise ValueError("Export timestamp is in the future")
        return generated
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise PublishError("export_invalid_or_missing") from error


def has_private_content(text):
    if PRIVATE_PATH.search(text):
        return True
    for match in IPV4.finditer(text):
        try:
            ipaddress.IPv4Address(match.group())
        except ipaddress.AddressValueError:
            continue
        return True
    return False


def validate_public(repo, check_tracked=False):
    readme = repo / "README.md"
    if not readme.is_file():
        raise PublishError("readme_missing")
    try:
        content = readme.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise PublishError("readme_invalid") from error
    if has_private_content(content):
        raise PublishError("private_content_in_readme")
    images = set(IMAGE.findall(content))
    images.update(str(path.relative_to(repo)).replace("\\", "/") for path in (repo / "assets").glob("*.svg"))
    for relative in images:
        path = (repo / relative).resolve()
        if not path.is_relative_to(repo.resolve()) or not path.is_file():
            raise PublishError("image_missing_or_oversized")
        try:
            if path.stat().st_size > MAX_ASSET_BYTES:
                raise PublishError("image_missing_or_oversized")
        except OSError as error:
            raise PublishError("image_missing_or_oversized") from error
        if path.suffix == ".svg":
            try:
                markup = path.read_text(encoding="utf-8")
                ET.fromstring(markup)
            except (OSError, UnicodeError, ET.ParseError) as error:
                raise PublishError("svg_invalid") from error
            if has_private_content(markup):
                raise PublishError("private_content_in_svg")
        elif path.suffix == ".png":
            if not path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
                raise PublishError("png_invalid")
        else:
            raise PublishError("image_type_unsupported")
    if check_tracked:
        paths = run(["git", "ls-files", "-z"], cwd=repo, code="git_list_failed").stdout.split("\0")
        forbidden = {"token-monitor-export.json", "token-monitor-snapshot.csv", "token-monitor-daily.csv",
                     "token-monitor-daily-models.csv", "credentials.json"}
        if any(Path(path).name.lower() in forbidden for path in paths if path):
            raise PublishError("private_export_tracked")


def read_state():
    try:
        return json.loads((STATE_DIR / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def record(status, *, source=None, commit=None, error=None):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = read_state()
    stamp = now_utc().isoformat()
    state.update({"checked_at": stamp, "result": status, "source_generated_at": source, "commit": commit, "error_code": error})
    if status in {"published", "no_change"}:
        state["last_success_check_at"] = stamp
    if status == "published":
        state["last_published_commit"] = commit
    temporary = STATE_DIR / "status.tmp"
    temporary.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, STATE_DIR / "status.json")
    with (STATE_DIR / "events.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"at": stamp, "result": status, "source_generated_at": source,
                              "commit": commit, "error_code": error}, sort_keys=True) + "\n")


def recent_success(state):
    if state.get("result") == "failed":
        return False
    try:
        age = now_utc() - parse_time(state["last_success_check_at"])
        return timedelta() <= age < RECENT_CHECK
    except (KeyError, TypeError, ValueError):
        return False


def generated_files(repo):
    paths = {repo / "README.md"}
    for pattern in ALLOWLIST[1:]:
        paths.update(repo.glob(pattern))
    return sorted(str(path.relative_to(repo)).replace("\\", "/") for path in paths if path.is_file())


def publish_once(source, dry_run=False):
    with tempfile.TemporaryDirectory(prefix="jseramn-telemetry-") as temporary:
        checkout = Path(temporary) / "checkout"
        run(["git", "clone", "--quiet", "--depth", "1", "--branch", "main", REMOTE, str(checkout)],
            code="clone_failed", timeout=120)
        env = os.environ.copy()
        env["TOKEN_MONITOR_EXPORT"] = str(EXPORT)
        run([sys.executable, str(checkout / "scripts" / "render_profile.py")], cwd=checkout,
            env=env, code="render_failed")
        validate_public(checkout, check_tracked=True)
        files = generated_files(checkout)
        run(["git", "add", "--", *files], cwd=checkout, code="stage_failed")
        changed = run(["git", "diff", "--cached", "--quiet"], cwd=checkout,
                      code="diff_failed", allowed=(0, 1)).returncode == 1
        if not changed:
            return "no_change", run(["git", "rev-parse", "HEAD"], cwd=checkout).stdout.strip()
        if dry_run:
            return "dry_run", None
        staged = run(["git", "diff", "--cached", "--name-only"], cwd=checkout).stdout.splitlines()
        if any(not any(fnmatch.fnmatch(path, pattern) for pattern in ALLOWLIST) for path in staged):
            raise PublishError("unexpected_staged_file")
        message = f"chore(telemetry): token card refresh {source:%Y-%m-%d}"
        run(["git", "-c", "user.name=jseramn", "-c", "user.email=contacto@jseramn.tech",
             "commit", "--quiet", "-m", message], cwd=checkout, code="commit_failed")
        run(["git", "push", "--quiet", "origin", "HEAD:main"], cwd=checkout,
            code="push_failed", timeout=120)
        commit = run(["git", "rev-parse", "HEAD"], cwd=checkout).stdout.strip()
        return "published", commit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-public", action="store_true", help="Validate public assets without using the private export")
    parser.add_argument("--dry-run", action="store_true", help="Render and validate without committing or pushing")
    parser.add_argument("--force", action="store_true", help="Bypass the recent-success check")
    args = parser.parse_args()
    if args.check_public:
        try:
            validate_public(REPO, check_tracked=True)
        except PublishError as error:
            print(f"public profile validation failed: {error.code}", file=sys.stderr)
            return 1
        print("public profile assets validated")
        return 0
    if not args.force and recent_success(read_state()):
        print("telemetry checked recently; no action needed")
        return 0
    source = None
    try:
        source = validate_export(EXPORT)
        for attempt in range(2):
            try:
                status, commit = publish_once(source, args.dry_run)
                if not args.dry_run:
                    record(status, source=source.isoformat(), commit=commit)
                print(f"telemetry {status}" + (f" {commit[:12]}" if commit else ""))
                return 0
            except PublishError as error:
                if error.code != "push_failed" or attempt == 1:
                    raise
        raise PublishError("publish_failed")
    except PublishError as error:
        if not args.dry_run:
            record("failed", source=source.isoformat() if source else None, error=error.code)
        print(f"telemetry failed: {error.code}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
