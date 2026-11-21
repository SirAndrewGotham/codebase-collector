# Codebase Collector

![Python](https://img.shields.io/badge/python-3.9%2B-blue)
![Dependencies](https://img.shields.io/badge/runtime%20deps-none-brightgreen)
![Version](https://img.shields.io/badge/version-2.1-informational)
[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Dump a directory tree into a **parser-safe context file** for LLM and AI-tool
consumption — with byte-budget splitting, subsystem scoping, and a verifiable
end-of-document marker.

Standard library only. No installation step. One file.

```bash
python3 codebase-collector.py exclude.txt -r myproject -o codebase.txt --verify
```

---

## Contents

- [Why this exists](#why-this-exists)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Output formats](#output-formats)
- [Splitting and the transport ceiling](#splitting-and-the-transport-ceiling)
- [Scoping a dump](#scoping-a-dump)
- [Ordering](#ordering)
- [Integrity and verification](#integrity-and-verification)
- [Text handling](#text-handling)
- [CLI reference](#cli-reference)
- [Exclude file format](#exclude-file-format)
- [Recipes](#recipes)
- [Troubleshooting](#troubleshooting)
- [Design notes and non-goals](#design-notes-and-non-goals)
- [Exit codes](#exit-codes)
- [Author](#author)

---

## Why this exists

Most "repo → text" tools emit Markdown. That works fine until you hand the
output to an arbitrary external parser, at which point three things go wrong:

**1. Markdown is not universally parsed.** Tilde fences (`~~~`) are CommonMark,
but Python-Markdown < 3.0 and many regex-based chunkers don't recognise them.
A GFM parser that *doesn't* know tilde fences *does* know `~~strikethrough~~` —
so it starts pairing your fence markers across the document and swallows
arbitrary spans. Backtick fences are safer, but only if the fence is longer
than the longest backtick run inside the content.

**2. The consumer has a byte budget, and Markdown wastes it.** A table of
contents plus a summary table prints every file path three times before a
single line of code arrives. On a 351-file project that was ~64 KB of pure
duplication — half the observed transport ceiling, spent on navigation the
consumer never uses.

**3. Truncation is silent.** The consumer stops mid-word and reports a
plausible-sounding reason. You cannot tell a parse failure from a budget cut,
and you cannot tell either from "the model didn't feel like reading it".

This tool addresses all three:

| Problem | Mitigation |
|---|---|
| Markdown mis-parsing | `plain` format (default): sentinel-delimited, zero Markdown. Write to `.txt`, not `.md`. |
| Wasted budget | No TOC or summary table by default. Generated artifacts excluded. Code-first ordering. |
| Silent truncation | Explicit `@@@ CODEBASE COMPLETE @@@` sentinel. Per-file `lines=` / `bytes=`. `--verify` round-trip proof. `--split-bytes` to stay under the ceiling. |

The sentinel format has been exercised against YAML frontmatter, nested
Markdown fences, GFM tables with alignment colons, Blade `@directives`,
Alpine `x-data` expressions containing braces and quotes, inline backticks
containing backticks, emoji, and Unicode arrows — without a single parse break.

---

## Requirements

- **Python 3.9+** — standard library only for all core features.

Optional extras:

```bash
pip install pathspec   # enables --gitignore
pip install rich       # enables a progress bar
```

Both degrade gracefully if absent. `--gitignore` is the only flag that
*requires* an extra, and it errors clearly rather than silently ignoring you.

---

## Quick start

```bash
# 1. Preview what would be collected — always do this first
python3 codebase-collector.py exclude.txt -r myproject --dry-run

# 2. Whole project, split into parts that fit a chat upload
python3 codebase-collector.py exclude.txt \
  -r myproject \
  -o codebase.txt \
  --split-bytes 60000 \
  --verify

# 3. One subsystem, single file
python3 codebase-collector.py exclude.txt \
  -r myproject \
  --only 'app/Models/*' \
  -o models.txt \
  --single --verify
```

**Two path rules that catch everyone once:**

- `exclude_file` and `-r/--root` are both resolved against your **current
  working directory**, not against each other. If your exclude list lives
  inside the project, pass `myproject/exclude.txt`.
- `-o/--output` is also CWD-relative. Point it **outside** the scanned tree so
  the dump never becomes its own input.

```bash
cd ~/Sites/Laravel
python3 codebase-collector.py myproject/exclude.txt -r myproject -o myproject-code.txt
```

---

## Output formats

Selected with `--format`. Default is `plain`.

### `plain` — recommended for external parsers

No Markdown, no XML, no JSON escaping. `@` is not a metacharacter in any of
them, so there is nothing to mis-parse.

```text
@@@ CODEBASE BEGIN root=/path/to/project files=3 part=1/1 files_in_part=3 @@@

@@@ BEGIN FILE 0001/0003 lines=12 bytes=284: routes/web.php @@@
<?php
// ... file content, verbatim ...
@@@ END FILE 0001/0003: routes/web.php @@@

@@@ BEGIN FILE 0002/0003 lines=48 bytes=1102: app/Models/User.php @@@
...
@@@ END FILE 0002/0003: app/Models/User.php @@@

@@@ CODEBASE END part=1/1 @@@
@@@ CODEBASE COMPLETE total_files=3 @@@
```

Every file is bracketed, numbered, and carries its own line and byte count.
The document ends with an unambiguous completion marker.

**Sentinel collision is impossible.** Before writing, the collector scans every
collected line for `^@@@ (BEGIN|END) FILE ` and `^@@@ CODEBASE `. On any hit it
switches the entire document to a random nonce marker (`@@@CB1a2b3c4d`). Your
content is never modified — no zero-width spaces, no backslash escaping, no
corruption of source.

### `markdown` — for human reading

ATX headings and backtick fences, with correct fence-length maths and blank
lines on both sides of every block.

````markdown
## routes/web.php

```php
<?php
// ...
```
````

The fence is always longer than the longest backtick run **anywhere** in the
file, so a `README.md` containing its own ``` blocks cannot close the outer
fence early. Use `--no-lang` to omit language hints if your renderer chokes on
unknown info strings.

### `xml` — for structured ingestion

```xml
<codebase root="/path/to/project" files="3" part="1/1">
  <file index="1" path="routes/web.php" lines="12" bytes="284">
<![CDATA[<?php
// ...]]>
  </file>
</codebase>
```

Attributes are escaped via `xml.sax.saxutils.quoteattr`. `]]>` inside content
is split into `]]]]><![CDATA[>` so CDATA cannot terminate early.

### `jsonl` — for programmatic pipelines

One JSON object per line. Immune to every content hazard, because
`json.dumps` handles the escaping.

```json
{"type":"manifest","root":"/path/to/project","files":3,"part":1,"parts":1}
{"type":"file","index":1,"of":3,"path":"routes/web.php","lines":12,"bytes":284,"lang":"php","truncated":false,"numbered":false,"content":"<?php\n..."}
{"type":"end","part":1,"parts":1,"complete":true}
```

Best choice when you're feeding a script rather than a chat window. Worst
choice for an LLM, which reads escaped `\n` poorly.

---

## Splitting and the transport ceiling

> **Measured, not theoretical.** Across repeated uploads to one chat platform,
> payloads were consistently cut at **~128 KiB per message** (131,072 bytes).
> Cuts landed *mid-identifier* — inside the word `Gedcom`, inside a `match`
> expression. That is the signature of a byte budget, not a parse failure:
> a parser that fails on syntax fails at a token boundary.

Your platform's ceiling will differ. Measure it once, then size your parts to
it with a 2× margin.

### Three mutually exclusive modes

| Flag | Behaviour |
|---|---|
| *(nothing)* or `--single` | One file, exactly the name given to `-o` |
| `--split-bytes N` | As many parts as needed, each ≤ N bytes |
| `--split-parts N` | At most N parts, balanced by size |

```bash
--single                 # one file
--split-bytes 60000      # ~60 KB parts, 2× margin under a 128 KiB ceiling
--split-parts 5          # at most 5 roughly equal parts
```

**A file is never split across parts.** If one file is larger than your target
it gets its own oversized part, and the collector warns you. Pair with
`--max-file-bytes` if you need a hard ceiling.

Multi-part output is named `<base>.part01<ext>`, `<base>.part02<ext>`, … Each
part carries its own header (`part=k/n`) and footer. Only the last part carries
`CODEBASE COMPLETE`. Single-part output uses the exact `-o` filename with no
suffix.

`--split-parts` uses a binary search for the smallest per-part limit that still
fits into N parts, so the parts come out genuinely balanced rather than
"N−1 full parts and one stub".

### Send one part per message

This is not optional. When two attachments were sent together, the budget was
applied to the **concatenated** payload and the second file did not arrive at
all. Upload part 1, confirm receipt, then part 2.

---

## Scoping a dump

The most effective way to fit a budget is to send less. `--only` whitelists
paths, which makes contamination structurally impossible.

```bash
# One subsystem
--only 'app/Services/Gedcom/*,app/Jobs/Gedcom/*'

# Several exact files
--only 'AGENTS.md,DECISIONS.md,README.md'

# A whole subtree (plain prefix, no glob characters)
--only 'app/Models'
```

Patterns are matched against the root-relative path with `fnmatch`. Two things
to know:

- **`*` crosses `/`** — unlike gitignore. `app/Services/Gedcom/*` includes
  `Records/` and everything below it.
- A pattern with no `*`, `?`, or `[` is treated as an exact path **or** a
  subtree prefix.

### Extension filters

```bash
--include-ext '.php,.blade.php'    # allowlist
--exclude-ext '.md,.min.js'        # denylist
```

These compose with `--only`, so you can carve out "the PHP in this subsystem,
but not the tests".

### Making two dumps disjoint

```bash
# Code only
... --exclude-ext .md -o project-code.txt --split-bytes 60000

# Docs only
... --include-ext .md -o project-docs.txt --single
```

No duplicated bytes across uploads.

### Always preview

```bash
python3 codebase-collector.py exclude.txt -r myproject --only 'app/Models/*' --dry-run
```

This prints the file list and total bytes, and writes nothing. The `Skipped:`
counters on a real run tell you exactly which filter rejected what:

```text
Skipped: {'excluded': 41, 'gitignored': 0, 'only': 0, 'ext': 3,
          'too_big': 0, 'binary': 0, 'unreadable': 0}
```

---

## Ordering

`--order` controls emission order. When a consumer truncates, ordering
determines *what it never sees*.

| Mode | Behaviour |
|---|---|
| `code-first` *(default)* | Routes → app → migrations → views → config → tests → lang → other → prose |
| `alpha` | Plain alphabetical by path |
| `size-asc` | Smallest files first |
| `size-desc` | Largest files first |

`code-first` buckets:

| Bucket | Paths |
|---:|---|
| 5 | Root-level files (`composer.json`, `phpunit.xml`, `vite.config.js`) |
| 10 | `routes/` |
| 20 | `app/` |
| 30–32 | `database/migrations/`, `seeders/`, `factories/` |
| 40–42 | `resources/views/`, `js/`, `css/` |
| 50 | `config/` |
| 60 | `tests/` |
| 70 | `lang/` |
| 80 | Everything else |
| 90 | `*.md` |

Ties break alphabetically. The rationale: a truncated dump should still contain
your actual source, not 130 KB of prose documentation and generated artifacts.

> **Caution with `alpha`:** dot-prefixed directories sort first. An un-excluded
> `.junie/` or `.github/` will consume the entire budget before `AGENTS.md` is
> reached. Use `--only` or fix your excludes.

---

## Integrity and verification

### `--verify`

Re-reads the written output, reconstructs every file from the sentinels, and
diffs against what the collector intended to write.

```text
verify: 344/344 files round-tripped, complete_sentinel=yes
verify: PASS
```

Supported for `plain` and `jsonl`. Reports `MISSING`, `UNEXPECTED`, `MISMATCH`,
and `UNTERMINATED` paths, and returns exit code **1** on any failure.

**What this proves:** the file on disk is lossless and unambiguous.
**What it does not prove:** that an external consumer received all of it.

### The completion sentinel

That second question is answered by the footer:

```text
@@@ CODEBASE COMPLETE total_files=344 @@@
```

Ask the consumer to quote the last line it received. If it isn't `CODEBASE
COMPLETE`, delivery was truncated — regardless of how confident the explanation
sounds. This turns an argument into a one-line check.

### Per-file counts

Every `BEGIN` marker carries `lines=` and `bytes=`, and every file has a matching
`END`. A mid-file cut is detectable at a glance without walking the content.

---

## Text handling

Content is normalised for downstream safety **without changing code semantics**.

| Operation | Detail |
|---|---|
| BOM removal | UTF-8/16/32 BOMs detected and stripped |
| Line endings | CRLF and lone CR folded to LF |
| Unicode separators | U+2028 / U+2029 → LF (these break JS `eval` and some line splitters) |
| Control characters | C0 controls stripped except TAB and LF; DEL removed |
| Lone surrogates | Replaced with U+FFFD |
| Trailing newline | Exactly one ensured |
| Tabs | **Preserved** — expanding them would alter code |

### Encoding detection

BOM check first (UTF-32BE/LE before UTF-16BE/LE, since the UTF-32LE BOM starts
with the UTF-16LE BOM), then `utf-8` → `cp1251` → `latin-1`.

### Binary detection

Whole-file scan, not just the first 1 KB. A file is skipped if it contains a NUL
byte anywhere, or if more than 30% of its first 8 KB are unexpected C0 controls.
BOM'd UTF-16/32 files are correctly recognised as text despite containing NULs.

This matters: NUL and stray control characters are genuine hard-truncation
triggers in XML sanitisers, some JSON encoders, and several tokenizers.

### Two opt-in transformations

- **`--line-numbers`** prefixes every line with `NNN | `. The dump is then
  *annotated*, not byte-identical to source. `--verify` still passes, because it
  compares against the intended output.
- **`--max-file-bytes N`** truncates oversized files and inserts an explicit
  `@@@ TRUNCATED: 123 lines omitted @@@` marker. Never silent.

---

## CLI reference

```text
python3 codebase-collector.py [exclude_file] [options]
```

| Option | Default | Description |
|---|---|---|
| `exclude_file` | — | Exclusion list (positional, CWD-relative) |
| `-o, --output` | `codebase.txt` | Output file. Use `.txt` for `plain` |
| `-r, --root` | `.` | Directory to scan (CWD-relative) |
| `--format` | `plain` | `plain` \| `markdown` \| `xml` \| `jsonl` |
| `--order` | `code-first` | `code-first` \| `alpha` \| `size-asc` \| `size-desc` |
| `--single` | *(default)* | Force one output file |
| `--split-bytes N` | `0` | Parts of at most N bytes |
| `--split-parts N` | `0` | At most N balanced parts |
| `--only GLOBS` | — | Comma-separated path allowlist |
| `--manifest` | off | Compact file index (paths only) on part 1 |
| `--no-lang` | off | Omit fence language hints (`markdown`) |
| `--line-numbers` | off | Annotate every line with its number |
| `--max-size N` | `1000000` | Skip files larger than N bytes (`0` = unlimited) |
| `--max-file-bytes N` | `0` | Truncate files above N bytes with a marker |
| `--include-ext LIST` | — | e.g. `'.php,.md,.blade.php'` |
| `--exclude-ext LIST` | — | e.g. `'.min.js,.map'` |
| `--no-default-excludes` | off | Disable built-in artifact excludes |
| `--gitignore` | off | Honour `.gitignore` (needs `pathspec`) |
| `--no-gitignore` | off | Never honour `.gitignore` |
| `--follow-symlinks` | off | Descend into symlinked directories |
| `--verify` | off | Round-trip proof (`plain` / `jsonl`) |
| `--dry-run` | off | List files and totals, write nothing |
| `--stdout` | off | Stream to stdout (single-part only) |
| `--quiet` | off | Suppress banner and progress |

`--single`, `--split-bytes`, and `--split-parts` are mutually exclusive;
argparse rejects combinations with exit code 2.

### Built-in default excludes

Applied unless `--no-default-excludes`:

```text
.git  node_modules  vendor  __pycache__  .venv
bootstrap/cache  phpstan-baseline.neon
composer.lock  package-lock.json  yarn.lock  bun.lockb
*.min.js  *.min.css  *.map  *.sqlite
storage  public/build  .DS_Store  codebase-collector.py
```

These are dependency trees and generated artifacts. On a typical Laravel
project they account for ~45 KB of noise that no analysis needs.

### Guardrails

- **Parent-of-projects warning.** If the scan root has no `composer.json` or
  `package.json` but several immediate subdirectories do, you are almost
  certainly scanning the parent of multiple projects. The collector says so.
- **Secrets warning.** Including `.env` (or any `.env.*` other than
  `.env.example`) prints a warning. The collector does **not** redact secrets —
  add `.env` to your exclude list.
- **Budget advisory.** A single-file dump over 120 KB triggers a note
  suggesting `--split-bytes`.

---

## Exclude file format

One entry per line. `#` starts a comment. Blank lines ignored.

```text
# Dependencies and VCS
.git
node_modules
vendor

# Generated
bootstrap/cache
phpstan-baseline.neon
directory_tree.md

# Local noise
.idea
.junie
screenshots
MoskvaEsperanto-bak

# Secrets
.env

# Globs
*.min.js
*.log
```

Matching rules:

- Entries are tested against the **basename**, the **root-relative path**, and
  **every path suffix at a segment boundary**.
- A plain directory name prunes the whole subtree.
- `fnmatch` globs (`*`, `?`, `[`) are supported.
- Matching is segment-aligned, so `app` does **not** match `app.php`.

The any-depth rule matters when the project is a subdirectory of the scan root:
`bootstrap/cache` still prunes `myproject/bootstrap/cache/`. In v2.0 it did not,
and generated caches leaked into the dump.

---

## Recipes

### Whole project for a chat upload

```bash
python3 codebase-collector.py exclude.txt -r myproject \
  -o project-code.txt \
  --format plain --order code-first \
  --exclude-ext .md \
  --split-bytes 60000 --verify
```

### Laravel subsystem slices

Each fits comfortably in one message.

```bash
# Tenancy and routing
--only 'routes/*,bootstrap/app.php,app/Http/Middleware/*,app/Scopes/*,app/Support/*'

# Domain models
--only 'app/Models/*'

# Schema
--only 'database/migrations/*'

# An engine plus its tests
--only 'app/Services/Gedcom/*,tests/Unit/Gedcom/*,tests/Feature/Gedcom/*'
```

### Project documents only

Whitelist exact filenames — no exclude file needed, since none of these are in
the default excludes:

```bash
python3 codebase-collector.py -r myproject \
  --only 'AGENTS.md,DECISIONS.md,BACKLOG.md,README.md' \
  -o project-docs.txt \
  --format plain --order alpha \
  --split-bytes 60000 --verify
```

### Programmatic ingestion

```bash
python3 codebase-collector.py exclude.txt -r myproject \
  --format jsonl -o codebase.jsonl --verify

jq -r 'select(.type=="file") | .path' codebase.jsonl
```

### Straight to the clipboard (macOS)

```bash
python3 codebase-collector.py exclude.txt -r myproject \
  --only 'app/Models/*' --stdout --quiet | pbcopy
```

### Equal parts for a fixed number of turns

```bash
python3 codebase-collector.py exclude.txt -r myproject \
  -o project.txt --split-parts 5 --verify
```

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Consumer stops mid-word; no `CODEBASE COMPLETE` | Transport byte budget | `--split-bytes`, one attachment per message |
| Consumer reports a "parse error" at a specific file | Almost always a budget cut misreported | Run `--verify`. If it PASSes, the file is sound — check the footer instead |
| Wrong files at the front; your code never arrives | Wrong `-r`, or noise sorting first | `--dry-run`; check the `root=` in the header |
| Second attachment didn't arrive at all | Budget applies to the concatenated payload | One file per message |
| `bootstrap/cache` or `public/build` leaked | v2.0 depth-matching bug | Upgrade to 2.1 |
| `No files matched` | `--only` too narrow, or excludes too broad | `--dry-run`, read the `Skipped:` counters |
| `--gitignore requires 'pathspec'` | Optional extra missing | `pip install pathspec` |
| argparse rejects your flags | `--single` with `--split-bytes` / `--split-parts` | Pick one mode |
| A part exceeds `--split-bytes` | One file is larger than the target | Add `--max-file-bytes N` |
| `--stdout cannot be combined with multi-part output` | Streaming needs one part | Drop the split flag, or write to files |
| `exclude file not found` | Path is CWD-relative, not root-relative | Pass `myproject/exclude.txt` |

### Diagnosing a ceiling you don't know

1. Run with `--split-bytes 60000 --verify`.
2. Upload **part 1 alone**.
3. Ask the consumer to quote its last received line.
4. `CODEBASE COMPLETE` or `CODEBASE END part=1/n` → the part arrived intact.
   Anything else → halve the part size and repeat.

Two uploads will pin down the ceiling. Then size your parts to it permanently.

---

## Design notes and non-goals

**Deliberate choices**

- **`.txt` by default.** The extension is what routes an upload into a Markdown
  loader in most pipelines. Naming the output `.md` invites parsing you don't
  need.
- **No TOC or summary table.** `--manifest` gives you a compact path index if
  you want one, at roughly a quarter of the byte cost.
- **Never modify content to escape a sentinel.** A nonce marker preserves
  byte-exact round-trip. Inserting zero-width spaces or backslashes into source
  would corrupt it.
- **Never split a file.** A half-file is worse than an oversized part.
- **Estimate tokens as `bytes // 4`.** Cheap and honest about being rough. No
  tokenizer dependency.

**Non-goals**

- No AST awareness or semantic chunking. Splits fall on file boundaries only.
- No secret redaction. `.env` triggers a warning, nothing more.
- No compression or archive output.
- No network access, no telemetry, no config file discovery.
- Not a substitute for giving a model actual repository access. If a consumer
  can hold 200k tokens usefully, a 900 KB codebase still won't fit — scope the
  dump to the task instead of shipping everything.

---

## Exit codes

| Code | Meaning |
|---:|---|
| `0` | Success (and `--verify` passed, if requested) |
| `1` | Filesystem or argument error, or `--verify` **FAILED** |
| `2` | argparse usage error |

`--verify` returning 1 makes the collector usable as a CI gate.

---

## Changelog

### 2.1

- `--only GLOBS` for path-scoped dumps
- Excludes match at any depth (fixes generated caches leaking when the project
  is a subdirectory of the scan root)
- `--single` / `--split-bytes` / `--split-parts` made mutually exclusive
- Warning when the scan root looks like a parent of several projects

### 2.0

- `plain` format with collision-proof sentinels; `.txt` default output
- TOC and summary table removed; `--manifest` added
- `code-first` ordering; generated artifacts excluded by default
- Backtick fences with correct fence-length maths and surrounding blank lines
- Whole-file binary detection; control-character, BOM, and CRLF normalisation
- `CODEBASE COMPLETE` sentinel; `--verify` round-trip proof
- Byte-budget splitting that never cuts a file

### 1.x

- Markdown output with tilde fences, anchor TOC, and summary table

---

## Author

**Andrew Gotham**

- GitHub: [@SirAndrewGotham](https://github.com/SirAndrewGotham)
- Telegram: [@SirAndrewGotham](https://t.me/SirAndrewGotham)
- Email: andreogotema@gmail.com

Copyright © 2026 Andrew Gotham.

## License

MIT — see [LICENSE](LICENSE).

Copyright © 2026 Andrew Gotham.

---

## Contributing

Issues and pull requests welcome. If you hit a truncation or parse failure on a
platform not covered in [Troubleshooting](#troubleshooting), please include:

1. The exact command line.
2. The `@@@ CODEBASE BEGIN … @@@` header line.
3. The last line the consumer received.
4. Whether `--verify` passed.

That is enough to distinguish a format bug from a transport budget in one round
trip — which is the whole point of the sentinels.