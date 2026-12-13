#!/usr/bin/env python3
# version: 2026-12-11 | b8d35a8f
"""
stamp.py -- keep a "version: DATE | HASH" header on line 1 of every source file.

    python3 stamp.py              stamp every file whose content changed
    python3 stamp.py --check      exit 1 if any header is missing or stale (no writes)
    python3 stamp.py --report     print date + hash for every file (compare machines)
    python3 stamp.py --staged     stamp only files staged in git, then re-add them
                                  (this is what .githooks/pre-commit runs)
    python3 stamp.py app.py ...   only the named files

HASH is the first 8 hex chars of the SHA-1 of the file WITHOUT its header line,
with line endings normalised, so the same content gives the same hash on every
machine. DATE is the day the hash last changed; unchanged files keep their date.
Same hash in two places = identical file. Different hash = look at the dates.
"""
import argparse
import hashlib
import os
import re
import subprocess
import sys
from datetime import date

ROOT = os.path.dirname(os.path.abspath(__file__))
SKIP_DIRS = {".git", "venv", ".venv", "env", "__pycache__", "node_modules", ".idea", ".vscode"}

# style -> (prefix, suffix). Jinja's "-#}" also swallows the newline after the
# comment, so the header never reaches the browser, not even as a blank line.
STYLES = {
    "hash": ("# ", ""),
    "jinja": ("{# ", " -#}"),
    "xml": ("<!-- ", " -->"),
    "css": ("/* ", " */"),
}
EXT = {".py": "hash", ".sh": "hash", ".yml": "hash", ".yaml": "hash",
       ".html": "jinja", ".md": "xml", ".css": "css"}
NAMED = {"requirements.txt": "hash", "Dockerfile": "hash"}

HASH_RE = r"(\d{4}-\d{2}-\d{2}) \| ([0-9a-f]{8})"


def style_for(path):
    base = os.path.basename(path)
    return NAMED.get(base) or EXT.get(os.path.splitext(base)[1].lower())


def header_re(style):
    pre, suf = STYLES[style]
    return re.compile(re.escape(pre) + "version: " + HASH_RE + re.escape(suf) + r"\s*$")


def analyse(text, style):
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    keep_first = []
    # A shebang (or a Dockerfile "# syntax=" line) must stay on line 1.
    if lines and (lines[0].startswith("#!") or lines[0].startswith("# syntax=")):
        keep_first, lines = [lines[0]], lines[1:]
    match = header_re(style).match(lines[0].rstrip("\r\n")) if lines else None
    if match:
        lines = lines[1:]
    body = "".join(lines)
    digest = hashlib.sha1(body.replace("\r\n", "\n").encode("utf-8")).hexdigest()[:8]
    return nl, keep_first, match, body, digest


def process(path, today, write):
    """Returns (status, date, hash); status is ok / stale / missing."""
    style = style_for(path)
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    nl, keep_first, match, body, digest = analyse(text, style)
    if match and match.group(2) == digest:
        return "ok", match.group(1), digest
    status = "stale" if match else "missing"
    pre, suf = STYLES[style]
    if write:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("".join(keep_first) + f"{pre}version: {today} | {digest}{suf}{nl}" + body)
        return status, today, digest
    return status, (match.group(1) if match else None), digest


def all_files():
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            if style_for(path):
                yield path


def staged_files():
    out = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [os.path.join(ROOT, p) for p in out.splitlines()
            if style_for(p) and os.path.isfile(os.path.join(ROOT, p))]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--staged", action="store_true")
    ap.add_argument("--date", default=date.today().isoformat(), help="override today's date")
    args = ap.parse_args()

    if args.staged:
        files = staged_files()
    elif args.files:
        files = [os.path.abspath(p) for p in args.files]
    else:
        files = list(all_files())

    write = not (args.check or args.report)
    bad = 0
    for path in files:
        rel = os.path.relpath(path, ROOT)
        try:
            status, d, h = process(path, args.date, write)
        except UnicodeDecodeError:
            print(f"skip   {rel} (not UTF-8)")
            continue
        if args.report:
            print(f"{d or '----------'}  {h}  {rel}" + ("" if status == "ok" else f"   <- header {status}"))
        elif status != "ok":
            bad += 1
            print(f"{'fixed ' if write else status:<6} {rel}")
            if write and args.staged:
                subprocess.run(["git", "add", path], cwd=ROOT, check=True)
    if args.check and bad:
        print(f"\n{bad} file(s) need stamping: run  python3 stamp.py")
        sys.exit(1)


if __name__ == "__main__":
    main()
