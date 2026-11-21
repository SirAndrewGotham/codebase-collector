#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Andrew Gotham
"""
Codebase Collector v2.1
=======================
Copyright (c) 2026 Andrew Gotham
Email: andreogotema@gmail.com
GitHub: https://github.com/SirAndrewGotham/codebase-collector
Telegram: https://t.me/SirAndrewGotham

Recursively scans a directory tree and dumps the contents of all text-based
files into a parser-safe context file for AI/LLM consumption.

------------------------------------------------------------------------------
WHY v2 EXISTS
------------------------------------------------------------------------------
v1 emitted Markdown with tilde fences (~~~), a full anchor TOC and a summary
table. That cost ~64 KB of duplicate paths before any code, and tilde fences
are not understood by every Markdown loader. External parsers silently
truncated the result. Measured transport cap on the target platform: ~128 KiB.

v2 defaults:
  * format `plain` — sentinel-delimited, zero Markdown, nothing to mis-parse
  * write to .txt, not .md (the extension routes a file into a Markdown loader)
  * TOC/summary replaced by an optional compact --manifest
  * code-first ordering; generated artifacts excluded by default
  * whole-file binary detection, control-character stripping, BOM/CRLF handling
  * explicit CODEBASE COMPLETE sentinel so truncation is DETECTABLE
  * --verify proves a byte-exact round-trip of every collected file

v2.1 adds:
  * --only GLOBS      scope a dump to specific paths/subsystems
  * excludes now match at ANY depth (fixes bootstrap/cache leaking when the
    project is a subdirectory of the scan root)
  * --single / --split-bytes / --split-parts are mutually exclusive
  * warns when the scan root looks like a PARENT of several projects

------------------------------------------------------------------------------
REQUIREMENTS
------------------------------------------------------------------------------
Python 3.9+ (standard library only).
Optional:  pip install pathspec   (--gitignore)
           pip install rich       (progress bar)

------------------------------------------------------------------------------
QUICK START
------------------------------------------------------------------------------
Whole project, split into parts that fit a ~128 KiB transport cap:

    python3 codebase-collector.py exclude.txt \\
        -r g7y -o g7y-code.txt \\
        --format plain --order code-first \\
        --exclude-ext .md --split-bytes 100000 --verify

One subsystem, single file (fits in one message):

    python3 codebase-collector.py exclude.txt \\
        -r g7y -o g7y-models.txt \\
        --only 'app/Models/*' --single --verify

Separate docs dump:

    python3 codebase-collector.py exclude-docs.txt \\
        -r g7y -o g7y-docs.txt \\
        --include-ext .md --single --verify

------------------------------------------------------------------------------
OUTPUT MODES (mutually exclusive)
------------------------------------------------------------------------------
  (default) / --single      One file, exactly the name given to -o
  --split-bytes N           As many parts as needed, each <= N bytes
  --split-parts N           At most N parts, balanced by size

A file is NEVER split across parts. Multi-part output is named
<base>.part01<ext>, <base>.part02<ext>, ...

------------------------------------------------------------------------------
FORMATS
------------------------------------------------------------------------------
  plain     @@@ BEGIN FILE ... @@@ / @@@ END FILE ... @@@   (default, safest)
  markdown  ATX headings + backtick fences, correct fence maths, blank lines
  xml       <codebase><file path="..."><![CDATA[...]]></file></codebase>
  jsonl     One JSON object per line (best for programmatic pipelines)

------------------------------------------------------------------------------
SCOPING
------------------------------------------------------------------------------
  --only GLOBS            Comma-separated path globs, matched against the
                          root-relative path. A plain prefix (no * ? [)
                          matches the whole subtree. fnmatch's * DOES cross
                          '/', so 'app/Services/Gedcom/*' includes Records/.
  --include-ext LIST      e.g. '.php,.blade.php'
  --exclude-ext LIST      e.g. '.md,.min.js'

------------------------------------------------------------------------------
OTHER OPTIONS
------------------------------------------------------------------------------
  --order {code-first,alpha,size-asc,size-desc}
  --manifest              Compact file index (paths only, no anchors/table)
  --no-lang               Omit fence language hints (markdown only)
  --line-numbers          Prefix every line with its number (annotates content)
  --max-size N            Skip files larger than N bytes (0 = unlimited)
  --max-file-bytes N      Truncate files above N bytes with an explicit marker
  --no-default-excludes   Do not apply the built-in generated-artifact excludes
  --gitignore             Also honour .gitignore files (needs pathspec)
  --follow-symlinks
  --verify                Re-parse the output and diff against the source
  --dry-run               List what would be collected, write nothing
  --stdout                Stream to stdout (single-part only)
  --quiet

------------------------------------------------------------------------------
EXCLUDE FILE FORMAT
------------------------------------------------------------------------------
One entry per line; '#' starts a comment. Entries match the basename, the
root-relative path, and any path suffix at a segment boundary — so
'bootstrap/cache' prunes correctly even when scanning a parent directory.

------------------------------------------------------------------------------
EXIT CODES
------------------------------------------------------------------------------
  0  success (and --verify passed, if requested)
  1  filesystem/argument error, or --verify FAILED
  2  argparse usage error
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import secrets
import sys
from dataclasses import dataclass
from xml.sax.saxutils import quoteattr

# ---------------------------------------------------------------------------
# Optional dependencies
# ---------------------------------------------------------------------------

try:
    import pathspec  # type: ignore
    HAVE_PATHSPEC = True
except ImportError:
    HAVE_PATHSPEC = False

try:
    from rich.progress import track as _rich_track  # type: ignore
    HAVE_RICH = True
except ImportError:
    HAVE_RICH = False


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BANNER = 'Codebase Collector v2.1 — parser-safe codebase dumps'

DEFAULT_EXCLUDES = {
    '.git', 'node_modules', 'vendor', '__pycache__', '.venv',
    'bootstrap/cache', 'phpstan-baseline.neon',
    'composer.lock', 'package-lock.json', 'yarn.lock', 'bun.lockb',
    '*.min.js', '*.min.css', '*.map', '*.sqlite',
    'storage', 'public/build', '.DS_Store',
    'codebase-collector.py',
}

# Lower bucket = emitted earlier. Code before prose before everything else.
PREFIX_ORDER = [
    ('routes/', 10),
    ('app/', 20),
    ('database/migrations/', 30),
    ('database/seeders/', 31),
    ('database/factories/', 32),
    ('resources/views/', 40),
    ('resources/js/', 41),
    ('resources/css/', 42),
    ('config/', 50),
    ('tests/', 60),
    ('lang/', 70),
]

EXT_LANG = {
    '.py': 'python', '.pyi': 'python',
    '.php': 'php', '.phtml': 'php',
    '.js': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript',
    '.jsx': 'jsx', '.ts': 'typescript', '.tsx': 'tsx',
    '.vue': 'vue', '.svelte': 'svelte',
    '.html': 'html', '.htm': 'html',
    '.css': 'css', '.scss': 'scss', '.sass': 'sass', '.less': 'less',
    '.json': 'json', '.jsonc': 'json',
    '.md': 'markdown', '.markdown': 'markdown',
    '.xml': 'xml', '.svg': 'xml',
    '.yml': 'yaml', '.yaml': 'yaml', '.neon': 'yaml',
    '.sql': 'sql',
    '.sh': 'bash', '.bash': 'bash', '.zsh': 'bash',
    '.toml': 'toml', '.ini': 'ini', '.cfg': 'ini', '.conf': 'ini',
    '.go': 'go', '.rs': 'rust', '.rb': 'ruby', '.java': 'java',
    '.kt': 'kotlin', '.c': 'c', '.h': 'c', '.cpp': 'cpp', '.hpp': 'cpp',
    '.cs': 'csharp', '.swift': 'swift', '.dart': 'dart', '.lua': 'lua',
    '.graphql': 'graphql', '.proto': 'protobuf',
    '.txt': 'text', '.log': 'text', '.lock': 'text',
}

FILENAME_LANG = {
    'dockerfile': 'dockerfile', 'makefile': 'makefile',
    'gemfile': 'ruby', 'rakefile': 'ruby', 'justfile': 'makefile',
    '.env': 'bash', '.gitignore': 'text', '.dockerignore': 'text',
    '.editorconfig': 'ini', '.npmrc': 'ini', '.htaccess': 'apache',
}

# Order matters: the UTF-32LE BOM starts with the UTF-16LE BOM.
BOMS = [
    (b'\x00\x00\xfe\xff', 'utf-32-be'),
    (b'\xff\xfe\x00\x00', 'utf-32-le'),
    (b'\xfe\xff', 'utf-16-be'),
    (b'\xff\xfe', 'utf-16-le'),
    (b'\xef\xbb\xbf', 'utf-8-sig'),
]

# C0 controls except TAB (09) and LF (0A). CR is handled by CRLF folding.
CTRL_RE = re.compile(r'[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]')
SURROGATE_RE = re.compile(r'[\uD800-\uDFFF]')

# Room reserved in each part for its header/footer/manifest.
PART_OVERHEAD_RESERVE = 4096


# ---------------------------------------------------------------------------
# Text handling
# ---------------------------------------------------------------------------

def has_bom(b: bytes) -> bool:
    return any(b.startswith(bom) for bom, _ in BOMS)


def looks_binary(b: bytes) -> bool:
    """Whole-file check — not just the first 1 KB, which was v1's bug."""
    if b'\x00' in b:
        return True
    sample = b[:8192]
    if not sample:
        return False
    allowed = set(range(0x20, 0x7F)) | {0x09, 0x0A, 0x0D}
    bad = sum(1 for c in sample if c < 0x80 and c not in allowed)
    return bad / len(sample) > 0.30


def decode_bytes(b: bytes) -> tuple[str, str]:
    for bom, enc in BOMS:
        if b.startswith(bom):
            return b.decode(enc, errors='replace'), enc
    for enc in ('utf-8', 'cp1251'):
        try:
            return b.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return b.decode('latin-1'), 'latin-1'


def normalize_text(s: str) -> str:
    """Make text safe for every downstream consumer without changing code."""
    s = s.replace('\ufeff', '')
    s = s.replace('\r\n', '\n').replace('\r', '\n')
    s = s.replace('\u2028', '\n').replace('\u2029', '\n')
    s = CTRL_RE.sub('', s)
    s = SURROGATE_RE.sub('\ufffd', s)
    if s and not s.endswith('\n'):
        s += '\n'
    return s


def add_line_numbers(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if not lines:
        return text
    width = len(str(len(lines)))
    return ''.join(f'{str(i + 1).rjust(width)} | {ln}'
                   for i, ln in enumerate(lines))


def human_size(n: float) -> str:
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024
    return f'{n:.1f} TB'


def get_language(path: str) -> str:
    name = os.path.basename(path).lower()
    if name.endswith('.blade.php'):
        return 'php'
    if name in FILENAME_LANG:
        return FILENAME_LANG[name]
    if name.startswith('.env.'):
        return 'bash'
    return EXT_LANG.get(os.path.splitext(name)[1], 'text')


def safe_fence(content: str, char: str = '`') -> str:
    """
    Fence must be longer than the longest run of `char` ANYWHERE in content.
    v1 scanned only tildes, so switching to backticks without fixing the
    regex would let an inner ``` close the outer fence early.
    """
    pattern = re.escape(char) + '+'
    longest = max((len(m.group()) for m in re.finditer(pattern, content)),
                  default=0)
    return char * max(3, longest + 1)


# ---------------------------------------------------------------------------
# Excludes / .gitignore / path filters
# ---------------------------------------------------------------------------

def normalize_exclude(line: str) -> str:
    line = line.strip().replace('\\', '/')
    if line.startswith('./'):
        line = line[2:]
    return line.rstrip('/')


def load_exclude_file(path: str) -> set[str]:
    items: set[str] = set()
    with open(path, 'r', encoding='utf-8', errors='ignore') as f:
        for raw in f:
            line = raw.strip()
            if line and not line.startswith('#'):
                n = normalize_exclude(line)
                if n:
                    items.add(n)
    return items


def is_excluded(rel: str, name: str, items: set[str]) -> bool:
    """
    Match exclude entries at ANY depth, not only from the scan root.

    v2.0 only tested rel.startswith(pat + '/'), so a multi-segment entry like
    'bootstrap/cache' silently stopped matching when the project was a
    subdirectory of the scan root (rel = 'g7y/bootstrap/cache/...').
    Matching is segment-aligned, so 'app' still does not match 'app.php'.
    """
    if name in items or rel in items:
        return True
    padded = '/' + rel + '/'
    parts = rel.split('/')
    suffixes = ['/'.join(parts[i:]) for i in range(1, len(parts))]
    for pat in items:
        if any(ch in pat for ch in '*?['):
            if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat):
                return True
            if any(fnmatch.fnmatch(s, pat) for s in suffixes):
                return True
        elif ('/' + pat + '/') in padded:
            return True
    return False


def load_gitignores(root: str):
    if not HAVE_PATHSPEC:
        return []
    specs = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != '.git']
        if '.gitignore' in filenames:
            try:
                with open(os.path.join(dirpath, '.gitignore'),
                          'r', encoding='utf-8', errors='ignore') as f:
                    spec = pathspec.PathSpec.from_lines('gitwildmatch', f)
                base = os.path.relpath(dirpath, root).replace(os.sep, '/')
                specs.append((base, spec))
            except Exception:
                pass
    return specs


def is_gitignored(rel: str, specs) -> bool:
    for base, spec in specs:
        if base == '.':
            sub = rel
        elif rel.startswith(base + '/'):
            sub = rel[len(base) + 1:]
        else:
            continue
        if spec.match_file(sub):
            return True
    return False


def matches_any_ext(filename: str, patterns) -> bool:
    low = filename.lower()
    return any(low.endswith(p.lower()) for p in patterns)


def matches_only(rel: str, patterns: list[str]) -> bool:
    """
    --only filter. Glob patterns use fnmatch (so '*' crosses '/').
    A plain prefix with no glob characters matches the whole subtree.
    """
    for pat in patterns:
        if any(ch in pat for ch in '*?['):
            if fnmatch.fnmatch(rel, pat):
                return True
        elif rel == pat or rel.startswith(pat.rstrip('/') + '/'):
            return True
    return False


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

@dataclass
class Entry:
    path: str
    content: str      # final form: normalized, truncated, numbered
    lang: str
    lines: int
    nbytes: int
    tokens: int
    encoding: str
    truncated: bool = False
    numbered: bool = False


def order_key(e: Entry, mode: str):
    p = e.path
    if mode == 'alpha':
        return (0, p)
    if mode == 'size-asc':
        return (e.nbytes, p)
    if mode == 'size-desc':
        return (-e.nbytes, p)
    # code-first
    if p.endswith('.md'):
        bucket = 90
    elif '/' not in p:
        bucket = 5
    else:
        bucket = 80
        for prefix, b in PREFIX_ORDER:
            if p.startswith(prefix):
                bucket = b
                break
    return (bucket, p)


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------

def choose_marker(entries: list[Entry]) -> str:
    """Guarantee the sentinel cannot collide with any collected line."""
    clash = re.compile(r'^@@@ (BEGIN|END) FILE |^@@@ CODEBASE ')
    for e in entries:
        for line in e.content.split('\n'):
            if clash.match(line):
                return '@@@CB' + secrets.token_hex(4)
    return '@@@'


def render_plain(e: Entry, i: int, total: int, m: str) -> str:
    return (
        f'{m} BEGIN FILE {i:04d}/{total:04d} lines={e.lines} '
        f'bytes={e.nbytes}: {e.path} {m}\n'
        f'{e.content}'
        f'{m} END FILE {i:04d}/{total:04d}: {e.path} {m}\n\n'
    )


def render_markdown(e: Entry, i: int, total: int, m: str,
                    lang_hints: bool = True) -> str:
    fence = safe_fence(e.content)
    lang = e.lang if lang_hints else ''
    # Blank line before the heading, after it, and after the closing fence.
    return f'\n## {e.path}\n\n{fence}{lang}\n{e.content}{fence}\n\n'


def render_xml(e: Entry, i: int, total: int, m: str) -> str:
    cdata = '<![CDATA[' + e.content.replace(']]>', ']]]]><![CDATA[>') + ']]>'
    return (
        f'  <file index={quoteattr(str(i))} path={quoteattr(e.path)} '
        f'lines={quoteattr(str(e.lines))} bytes={quoteattr(str(e.nbytes))}>\n'
        f'{cdata}\n  </file>\n'
    )


def render_jsonl(e: Entry, i: int, total: int, m: str) -> str:
    return json.dumps({
        'type': 'file', 'index': i, 'of': total, 'path': e.path,
        'lines': e.lines, 'bytes': e.nbytes, 'lang': e.lang,
        'truncated': e.truncated, 'numbered': e.numbered,
        'content': e.content,
    }, ensure_ascii=False) + '\n'


RENDERERS = {
    'plain': render_plain,
    'markdown': render_markdown,
    'xml': render_xml,
    'jsonl': render_jsonl,
}


def part_header(fmt: str, m: str, root: str, total: int,
                k: int, n: int, count: int) -> str:
    if fmt == 'plain':
        return (f'{m} CODEBASE BEGIN root={root} files={total} '
                f'part={k}/{n} files_in_part={count} {m}\n\n')
    if fmt == 'markdown':
        return (f'# Codebase dump\n\nRoot: {root}\n\n'
                f'Files: {total}. Part {k} of {n} '
                f'({count} files in this part).\n\n')
    if fmt == 'xml':
        return (f'<codebase root={quoteattr(root)} '
                f'files={quoteattr(str(total))} '
                f'part={quoteattr(f"{k}/{n}")}>\n')
    return json.dumps({'type': 'manifest', 'root': root, 'files': total,
                       'part': k, 'parts': n}, ensure_ascii=False) + '\n'


def part_footer(fmt: str, m: str, k: int, n: int,
                total: int, last: bool) -> str:
    if fmt == 'plain':
        s = f'{m} CODEBASE END part={k}/{n} {m}\n'
        if last:
            s += f'{m} CODEBASE COMPLETE total_files={total} {m}\n'
        return s
    if fmt == 'markdown':
        return '\n_End of codebase._\n' if last else f'\n_End of part {k} of {n}._\n'
    if fmt == 'xml':
        return '</codebase>\n'
    return json.dumps({'type': 'end', 'part': k, 'parts': n,
                       'complete': last}, ensure_ascii=False) + '\n'


# ---------------------------------------------------------------------------
# Packing — a block (one whole file) is never split
# ---------------------------------------------------------------------------

def pack_greedy(sizes: list[int], limit: int) -> list[list[int]]:
    """Fill parts up to `limit` bytes. limit <= 0 means unlimited."""
    parts: list[list[int]] = [[]]
    used = 0
    for idx, n in enumerate(sizes):
        if limit and parts[-1] and used + n > limit:
            parts.append([])
            used = 0
        parts[-1].append(idx)
        used += n
    return parts


def pack_balanced(sizes: list[int], n: int) -> list[list[int]]:
    """Find the smallest per-part limit that still fits into <= n parts."""
    if n <= 1 or not sizes:
        return [list(range(len(sizes)))]
    lo, hi = max(sizes), sum(sizes)
    best = pack_greedy(sizes, hi)
    while lo <= hi:
        mid = (lo + hi) // 2
        parts = pack_greedy(sizes, mid)
        if len(parts) <= n:
            best, hi = parts, mid - 1
        else:
            lo = mid + 1
    return best


# ---------------------------------------------------------------------------
# Verification — prove the output round-trips
# ---------------------------------------------------------------------------

def verify_plain(paths: list[str], entries: list[Entry], m: str) -> bool:
    esc = re.escape(m)
    begin = re.compile('^' + esc +
                       r' BEGIN FILE \d+/\d+ lines=\d+ bytes=\d+: (.*?) ' +
                       esc + '$')
    end = re.compile('^' + esc + r' END FILE \d+/\d+: (.*?) ' + esc + '$')

    expected = {e.path: e.content for e in entries}
    seen: dict[str, str] = {}
    cur, buf, complete = None, [], False

    for p in paths:
        with open(p, 'r', encoding='utf-8', newline='') as f:
            for raw in f:
                line = raw.rstrip('\n')
                if cur is None:
                    mb = begin.match(line)
                    if mb:
                        cur, buf = mb.group(1), []
                    elif line.startswith(m + ' CODEBASE COMPLETE'):
                        complete = True
                else:
                    if end.match(line):
                        seen[cur] = ''.join(buf)
                        cur = None
                    else:
                        buf.append(raw)

    missing = sorted(set(expected) - set(seen))
    extra = sorted(set(seen) - set(expected))
    mismatched = sorted(p for p in seen
                        if p in expected and seen[p] != expected[p])
    ok = complete and cur is None and not (missing or extra or mismatched)

    print(f'verify: {len(seen)}/{len(expected)} files round-tripped, '
          f'complete_sentinel={"yes" if complete else "NO"}', file=sys.stderr)
    for p in missing[:10]:
        print(f'  MISSING   {p}', file=sys.stderr)
    for p in extra[:10]:
        print(f'  UNEXPECTED {p}', file=sys.stderr)
    for p in mismatched[:10]:
        print(f'  MISMATCH  {p}', file=sys.stderr)
    if cur is not None:
        print(f'  UNTERMINATED {cur}', file=sys.stderr)
    print('verify: PASS' if ok else 'verify: FAIL', file=sys.stderr)
    return ok


def verify_jsonl(paths: list[str], entries: list[Entry]) -> bool:
    expected = {e.path: e.content for e in entries}
    seen: dict[str, str] = {}
    complete = False
    for p in paths:
        with open(p, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get('type') == 'file':
                    seen[rec['path']] = rec['content']
                elif rec.get('type') == 'end' and rec.get('complete'):
                    complete = True
    ok = complete and seen == expected
    print(f'verify: {len(seen)}/{len(expected)} files, '
          f'complete={"yes" if complete else "NO"}, '
          f'{"PASS" if ok else "FAIL"}', file=sys.stderr)
    return ok


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog='codebase-collector.py',
        description='Recursively dump a directory tree into a parser-safe '
                    'context file.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            'Examples:\n'
            '  python3 codebase-collector.py exclude.txt -r g7y -o code.txt --verify\n'
            '  python3 codebase-collector.py exclude.txt -r g7y -o code.txt \\\n'
            '      --exclude-ext .md --split-bytes 100000 --verify\n'
            "  python3 codebase-collector.py exclude.txt -r g7y -o models.txt \\\n"
            "      --only 'app/Models/*' --single --verify\n"
        ),
    )
    p.add_argument('exclude_file', nargs='?', default=None,
                   help='Exclusion list file (resolved against the CWD).')
    p.add_argument('-o', '--output', default='codebase.txt',
                   help='Output file. Use .txt for --format plain.')
    p.add_argument('-r', '--root', default='.',
                   help='Directory to scan (resolved against the CWD).')
    p.add_argument('--format', choices=list(RENDERERS), default='plain',
                   help='Output format (default: plain).')
    p.add_argument('--order',
                   choices=['code-first', 'alpha', 'size-asc', 'size-desc'],
                   default='code-first',
                   help='File ordering (default: code-first).')

    g = p.add_mutually_exclusive_group()
    g.add_argument('--single', action='store_true',
                   help='Force one output file (this is the default).')
    g.add_argument('--split-bytes', type=int, default=0, metavar='N',
                   help='Split into parts of at most N bytes each.')
    g.add_argument('--split-parts', type=int, default=0, metavar='N',
                   help='Split into at most N parts, balanced by size.')

    p.add_argument('--only', default=None, metavar='GLOBS',
                   help='Comma-separated path globs to include, e.g. '
                        "'app/Services/Gedcom/*,app/Jobs/Gedcom/*'. "
                        'A plain prefix matches the whole subtree.')
    p.add_argument('--manifest', action='store_true',
                   help='Emit a compact file index (paths only).')
    p.add_argument('--no-lang', action='store_true',
                   help='Omit fence language hints (markdown only).')
    p.add_argument('--line-numbers', action='store_true',
                   help='Prefix every line with its number (annotates content).')
    p.add_argument('--max-size', type=int, default=1_000_000, metavar='N',
                   help='Skip files larger than N bytes (0 = unlimited).')
    p.add_argument('--max-file-bytes', type=int, default=0, metavar='N',
                   help='Truncate files above N bytes with an explicit marker.')
    p.add_argument('--include-ext', default=None, metavar='LIST',
                   help="Comma-separated extensions, e.g. '.php,.md'.")
    p.add_argument('--exclude-ext', default=None, metavar='LIST',
                   help='Comma-separated extensions to skip.')
    p.add_argument('--no-default-excludes', action='store_true',
                   help='Do not apply the built-in generated-artifact excludes.')
    p.add_argument('--gitignore', action='store_true',
                   help='Also honour .gitignore files (needs pathspec).')
    p.add_argument('--no-gitignore', action='store_true',
                   help='Never honour .gitignore.')
    p.add_argument('--follow-symlinks', action='store_true')
    p.add_argument('--verify', action='store_true',
                   help='Re-parse the output and diff against the source.')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--stdout', action='store_true')
    p.add_argument('--quiet', action='store_true')
    # v1 compatibility no-ops (the TOC and summary table no longer exist).
    p.add_argument('--no-toc', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--no-summary', action='store_true', help=argparse.SUPPRESS)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    def say(msg: str = '') -> None:
        if not args.quiet:
            print(msg, file=sys.stderr)

    # ---- Validate -------------------------------------------------------
    if args.gitignore and args.no_gitignore:
        print('error: --gitignore and --no-gitignore are mutually exclusive.',
              file=sys.stderr)
        return 1
    if args.gitignore and not HAVE_PATHSPEC:
        print("error: --gitignore needs 'pathspec'. pip install pathspec",
              file=sys.stderr)
        return 1
    if args.split_bytes < 0 or args.split_parts < 0 or args.max_size < 0:
        print('error: size/part arguments must be non-negative.', file=sys.stderr)
        return 1
    if args.split_parts == 1:
        args.split_parts = 0  # same as --single

    root = os.path.abspath(os.path.expanduser(args.root))
    if not os.path.isdir(root):
        print(f'error: root directory not found: {root}', file=sys.stderr)
        return 1

    if args.exclude_file:
        args.exclude_file = os.path.expanduser(args.exclude_file)
        if not os.path.isfile(args.exclude_file):
            print(f'error: exclude file not found: {args.exclude_file} '
                  f'(resolved against {os.getcwd()})', file=sys.stderr)
            return 1

    out_abs = os.path.abspath(os.path.expanduser(args.output))
    out_base, out_ext = os.path.splitext(out_abs)

    def is_own_output(fp: str) -> bool:
        ap = os.path.abspath(fp)
        if ap == out_abs:
            return True
        return ap.startswith(out_base + '.part') and ap.endswith(out_ext)

    say(BANNER)

    # ---- Guardrail: scanning a parent of several projects ---------------
    if not (os.path.isfile(os.path.join(root, 'composer.json'))
            or os.path.isfile(os.path.join(root, 'package.json'))):
        try:
            kids = [d for d in sorted(os.listdir(root))
                    if os.path.isfile(os.path.join(root, d, 'composer.json'))]
        except OSError:
            kids = []
        if len(kids) > 1:
            say(f'WARNING: {root} has no composer.json but {len(kids)} '
                f'subdirectories do ({", ".join(kids[:5])}). You are scanning '
                f'a PARENT of several projects — use -r <project>.')

    # ---- Excludes -------------------------------------------------------
    excludes = set() if args.no_default_excludes else set(DEFAULT_EXCLUDES)
    if args.exclude_file:
        loaded = load_exclude_file(args.exclude_file)
        excludes |= loaded
        say(f'Loaded {len(loaded)} exclude entries from {args.exclude_file}')

    specs = load_gitignores(root) if args.gitignore else []
    if specs:
        say(f'Loaded {len(specs)} .gitignore file(s)')

    # ---- Filters --------------------------------------------------------
    inc = ([e.strip() for e in args.include_ext.split(',') if e.strip()]
           if args.include_ext else None)
    exc = ([e.strip() for e in args.exclude_ext.split(',') if e.strip()]
           if args.exclude_ext else [])
    only = ([p.strip().replace('\\', '/') for p in args.only.split(',') if p.strip()]
            if args.only else None)
    if only:
        say(f'Path filter (--only): {", ".join(only)}')

    # ---- Walk -----------------------------------------------------------
    entries: list[Entry] = []
    skipped = {'excluded': 0, 'gitignored': 0, 'only': 0, 'ext': 0,
               'too_big': 0, 'binary': 0, 'unreadable': 0}
    pending: list[tuple[str, str]] = []

    def on_walk_error(err):
        say(f'warning: {err}')

    for dirpath, dirnames, filenames in os.walk(
            root, followlinks=args.follow_symlinks, onerror=on_walk_error):
        dirnames.sort()
        filenames.sort()

        kept = []
        for d in dirnames:
            rel = os.path.relpath(os.path.join(dirpath, d), root).replace(os.sep, '/')
            if is_excluded(rel, d, excludes):
                continue
            if specs and is_gitignored(rel, specs):
                continue
            kept.append(d)
        dirnames[:] = kept

        for name in filenames:
            fp = os.path.join(dirpath, name)
            if is_own_output(fp):
                continue
            if os.path.islink(fp) and not os.path.exists(fp):
                continue
            rel = os.path.relpath(fp, root).replace(os.sep, '/')
            if is_excluded(rel, name, excludes):
                skipped['excluded'] += 1
                continue
            if specs and is_gitignored(rel, specs):
                skipped['gitignored'] += 1
                continue
            if only and not matches_only(rel, only):
                skipped['only'] += 1
                continue
            if inc and not matches_any_ext(name, inc):
                skipped['ext'] += 1
                continue
            if exc and matches_any_ext(name, exc):
                skipped['ext'] += 1
                continue
            try:
                size = os.path.getsize(fp)
            except OSError:
                skipped['unreadable'] += 1
                continue
            if args.max_size and size > args.max_size:
                skipped['too_big'] += 1
                continue
            pending.append((rel, fp))

    # ---- Read -----------------------------------------------------------
    iterator = pending
    if HAVE_RICH and not args.quiet and not args.stdout and not args.dry_run:
        iterator = _rich_track(pending, description='Reading', transient=True)

    for rel, fp in iterator:
        try:
            with open(fp, 'rb') as f:
                raw = f.read()
        except OSError:
            skipped['unreadable'] += 1
            continue

        if not has_bom(raw) and looks_binary(raw):
            skipped['binary'] += 1
            continue

        text, enc = decode_bytes(raw)
        text = normalize_text(text)

        truncated = False
        if args.max_file_bytes and len(text.encode('utf-8')) > args.max_file_bytes:
            keep = text.encode('utf-8')[:args.max_file_bytes].decode('utf-8', 'ignore')
            dropped = text.count('\n') - keep.count('\n')
            text = (keep.rstrip('\n')
                    + f'\n@@@ TRUNCATED: {dropped} lines omitted @@@\n')
            truncated = True

        numbered = False
        if args.line_numbers and text:
            text = add_line_numbers(text)
            numbered = True

        nb = len(text.encode('utf-8'))
        entries.append(Entry(
            path=rel, content=text, lang=get_language(rel),
            lines=text.count('\n'), nbytes=nb, tokens=max(1, nb // 4),
            encoding=enc, truncated=truncated, numbered=numbered,
        ))

    if not entries:
        say('No files matched. Nothing to write.')
        say(f'Skipped: {skipped}')
        return 0

    entries.sort(key=lambda e: order_key(e, args.order))
    total = len(entries)
    total_bytes = sum(e.nbytes for e in entries)
    total_tokens = sum(e.tokens for e in entries)

    for e in entries:
        if e.path == '.env' or (e.path.startswith('.env.')
                                and not e.path.endswith('.example')):
            say(f'WARNING: {e.path} is included — it may contain APP_KEY '
                f'and other secrets.')
            break
    if any(e.truncated for e in entries):
        say(f'note: {sum(1 for e in entries if e.truncated)} file(s) truncated '
            f'by --max-file-bytes (marked in the output).')
    if args.line_numbers:
        say('note: --line-numbers annotates content; the dump is not '
            'byte-identical to the source files.')

    say(f'Collected {total} files, {human_size(total_bytes)}, '
        f'~{total_tokens:,} tokens.')
    say(f'Skipped: {skipped}')

    # ---- Dry run --------------------------------------------------------
    if args.dry_run:
        for i, e in enumerate(entries, 1):
            print(f'{e.nbytes:>10,}  {i:>4}. {e.path}')
        print(f'\n{total} files would be collected '
              f'({human_size(total_bytes)}).')
        return 0

    # ---- Render blocks --------------------------------------------------
    marker = choose_marker(entries)
    render = RENDERERS[args.format]

    def render_one(e: Entry, i: int) -> str:
        if args.format == 'markdown':
            return render(e, i, total, marker, lang_hints=not args.no_lang)
        return render(e, i, total, marker)

    blocks = [render_one(e, i) for i, e in enumerate(entries, 1)]
    sizes = [len(b.encode('utf-8')) for b in blocks]

    manifest_text = ''
    if args.manifest and args.format in ('plain', 'markdown'):
        manifest_text = '\n'.join(f'{i:>4}. {e.path}'
                                 for i, e in enumerate(entries, 1)) + '\n\n'
    if manifest_text and sizes:
        sizes[0] += len(manifest_text.encode('utf-8'))  # reserve room in part 1

    # ---- Pack into parts (never split a file) ---------------------------
    if args.split_parts:
        parts = pack_balanced(sizes, args.split_parts)
    elif args.split_bytes:
        limit = max(1024, args.split_bytes - PART_OVERHEAD_RESERVE)
        parts = pack_greedy(sizes, limit)
    else:
        parts = [list(range(len(sizes)))]
    nparts = len(parts)

    if not args.split_bytes and not args.split_parts and sum(sizes) > 120_000:
        say(f'note: single file is {human_size(sum(sizes))}. The measured '
            f'transport cap is ~128 KiB — consider --split-bytes 100000 '
            f'or a narrower --only.')
    if args.stdout and nparts > 1:
        print('error: --stdout cannot be combined with multi-part output.',
              file=sys.stderr)
        return 1

    # ---- Write ----------------------------------------------------------
    written: list[str] = []
    for k, idxs in enumerate(parts, 1):
        path = out_abs if nparts == 1 else f'{out_base}.part{k:02d}{out_ext}'
        head = part_header(args.format, marker, root, total, k, nparts, len(idxs))
        if k == 1:
            head += manifest_text
        body = ''.join(blocks[i] for i in idxs)
        tail = part_footer(args.format, marker, k, nparts, total, k == nparts)
        data = head + body + tail
        nbytes = len(data.encode('utf-8'))

        if args.stdout:
            sys.stdout.write(data)
        else:
            with open(path, 'w', encoding='utf-8', newline='\n') as f:
                f.write(data)
            written.append(path)
            say(f'  wrote {path}  ({human_size(nbytes)}, {len(idxs)} files)')
            if args.split_bytes and nbytes > args.split_bytes:
                say(f'  warning: part {k} exceeds --split-bytes '
                    f'({nbytes} > {args.split_bytes}); a single file is '
                    f'larger than the target. Consider --max-file-bytes.')

    # ---- Verify ---------------------------------------------------------
    if args.verify and not args.stdout:
        if args.format == 'plain':
            return 0 if verify_plain(written, entries, marker) else 1
        if args.format == 'jsonl':
            return 0 if verify_jsonl(written, entries) else 1
        say('verify: only supported for --format plain / jsonl (skipped).')

    if not args.stdout:
        say(f'Done. {total} files -> {nparts} part(s), '
            f'{human_size(total_bytes)} of content.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
