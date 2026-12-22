# docrag user guide

For people and agents who look things up in a docrag store, and for whoever adds documents to it.

## Set up
- **Readers:** install the `docrag` binary (from the release, or `cargo install --path .`).
- **Configuration:** put a `docrag.toml` in the folder you work from, set `DOCRAG_CONFIG` or pass `--config` (highest priority). Use one of the following:
  - **Standalone:** `[paths] md_dir = "/mnt/share/docrag/md"`. For writes also set `raw_dir` and `archive_dir` to separate directories.
  - **Client:** `mode = "remote"` and `server_url = "http://docs.example:8321"`.
- For a single local command, put `--md` after the subcommand, as in `docrag sources --md /store/md`.
- **Claude Code:** install the plugin (`/plugin marketplace add speck0413/docrag` then `/plugin install docrag@docrag-marketplace`), or run
  `docrag mcp` as an MCP server.

## Finding things
| command | what it does |
|---|---|
| `docrag sources` | categories, vendors, tools, versions and document counts |
| `docrag ls [path]` | browse `docs/<vendor>/<tool>/<version>/…`, `src/`, `internal/`, `feedback/` |
| `docrag find <text>` | case-insensitive substring of the path, title or headings (use `.md`, no globs) |
| `docrag grep <regex> [paths...] [-i] [-l\|-c] [-V 1.0]` | search the text; latest versions only, unless `-V` is given |
| `docrag read <path>:<from>-<to>` | read lines; every line carries its number for citations |
| `docrag stat <path>` | title, versions, original path if permitted, hash, line and byte counts |
| `docrag image <path>/<doc>_assets/fig_003.png` | a figure (the MCP returns it as an image) |
| `docrag search "<question>"` | semantic search, only if the store has it turned on |

`read` and `stat` check each citation separately and keep successful results in order.
They exit with code 0 if all succeed and 1 if any source is unknown or a path is
missing, ambiguous or unreadable. The MCP tools set `isError` on these failures.

If any selected store is unreachable, needs recovery or returns HTTP 5xx, the command
exits 1. Federated queries can still return matches from healthy stores. A partial-results
notice applies to the whole command, including every pattern in a multi-pattern grep.
MCP returns the partial results with `isError`. This includes stores selected with
`--with-supplemental`. Retry after recovery or narrow the query to a healthy source.

Start with a specific regex. Combine alternatives with `|` to see each matching line once.
Grep shows no context by default. Use `-C 1` (MCP `context: 1`) for one line on either side.
For a single hit without context, the path precedes the line number. For multiple
rows, the version and full path appear once per file per pattern. For example,

```text
[acme/widget v2.0 (latest)] docs/acme/widget/v2.0/ds.md.zst
-5-## Electrical
:6:Vcc 5 V
```

Here `:6:` marks the hit and `-5-` marks context. Cite `docs/acme/widget/v2.0/ds.md.zst:6`.
Keep any `source::` prefix. Use `read` for additional lines and `image` for drawing values.
The HTTP API still returns full paths on each row for clients to group.

For multiple patterns, pass `-e` for each one. With `-e`, every positional argument is a path.

### Narrow a large store

Run `docrag sources` to see counts and `docrag ls` to browse names.

```bash
docrag sources /docs,/internal
docrag ls docs/acme/
docrag find "datasheet" /docs/acme /docs/example
docrag grep -e "Pitch" -e "Package" /docs/acme/widget,/internal
docrag search "package dimensions" '/*/*/widget'
```

All five accept one or more paths separated by spaces or commas. MCP takes a single
comma-separated `paths` string. Paths follow the stored spelling, from category
through vendor, tool, version and any subfolders down to a single document.
A leading or trailing slash is optional. Quote `*` in the shell to match exactly
one segment, as in `'/*/ti/tps22916'`. No other glob syntax is supported.
Use `/`, `.` or no paths for the whole default scope. A missing path reports
the deepest existing prefix and up to 20 choices. The other paths are searched if any match. Use direct citations for names containing commas.
Empty comma-separated entries are ignored.

Use `docrag sources --all-versions` to see historical versions. When only some documents
in a version folder have been superseded, `ls` and `sources` show the remaining current documents.
Direct paths in `read`, `stat` and `image` can refer to older versions.

Cite the stored spelling returned by `find`, including the version and any `.zst` suffix.
For `read` and `stat`, the suffix is optional. For example, `x.txt`, `table.csv` and
`manual.md` also resolve to `x.txt.zst`, `table.csv.zst` and `manual.md.zst`.
Use the converted Markdown name for a PDF or Office document.
For `image`, choose the exact figure PNG path shown by grep or read.
MCP accepts up to 8 figures and 12 MiB of PNG data per call before base64 encoding.
If either limit is exceeded, the whole call fails. Split large batches across calls.
HTTP serves one PNG per request. HTTP and the CLI both limit each PNG to 12 MiB.
The CLI has no batch limit.

The CLI prints two tab-separated columns per figure. Cite the store path in the first
column and open the local PNG in the second, including when using `-o`.

### Choose what to search

The owner can set `categories = ["docs", "src", "internal", "feedback", "firmware"]` above
all tables in docrag.toml. This replaces the default write list of the first four names.
Use one portable folder name per category, preferably lowercase. All readers can see categories
already on disk. Only `feedback` (3.0) and `internal` (2.0) outrank ordinary categories (1.0).
A new category cannot override either one.

Under `[paths]` or each `[[sources]]`, set read defaults such as
`paths = ["/firmware", "/specs/ti"]`. Typed paths narrow them. A missing default
produces a warning and is skipped. If none exist, the whole source is used.
Read the scope printed on stderr, including skipped supplemental stores. A miss only applies
to that scope. Use the following commands to check another store or widen the search.

```bash
docrag sources --with-supplemental
docrag grep "thermal" team::/,mine::/
docrag search "temperature limits" --unscoped mine::/internal
docrag find "datasheet" --with-supplemental --unscoped
```

A qualified path such as `mine::/internal` selects that source, even if it is
supplemental. Unqualified paths apply to every selected source. `--with-supplemental`
includes all supplemental stores. `--unscoped` removes path defaults for discovery.
Keep the source prefix on citations. You can pass a path from `grep --unscoped`
straight to `read`, `stat` or `image`. These commands ignore path defaults within
selected stores. For a supplemental store use `source::path` or `--with-supplemental`.

Grep, find, search, ls and sources stay latest-only even for
a version path unless given `-V` / `--version` or `--all-versions`.

Without explicit narrowing, scans over 50,000 documents in the
effective scope end with a count and a narrowing tip. Results are unchanged. Set the top-level
`warn_unscoped_docs` to another threshold or to 0 to disable the note.

See [deployment measurements](DEPLOYMENT.md#sizing-for-100000-documents)
for whole-store timings, memory and disk planning.

**Tips**
- Cite as `path:line`. `<!-- page: N -->` markers give the page in the original PDF.
- Figure-only values such as pinouts, package drawings and plots live in the PNGs, so read the image.
  - Machine captions are unverified. Flattened PDF labels help locate a figure and may lose spatial associations.
- Keep the `source::` prefix in federated results, for example `docrag read team::docs/acme/widget/v1/x.md.zst:2`.
  Unqualified paths with conflicting content are ambiguous. Supply one destination for ingest using `--md`, `--raw` and `--archive` or a single-source config.
- Grep matches escaped underscores in converted identifiers. Overlapping context lines appear once.
- Remote CLI images without `-o` use unique temporary PNGs. Delete them after inspection or use `-o DIR` to keep them.
- `feedback/` overrides `internal/`, which overrides vendor docs: the priority is 3, then 2, then 1.
- Grep and search list skipped files in warnings. A partial result may omit matches. Restore a damaged manifest
  from backup. For a damaged document, ingest its original under the same relative name and version.
  If the store needs recovery, rerun the interrupted add before relying on citations.
- Grep, find, search, ls and sources return the latest version of each document unless you ask for a version with `-V`.
  If none of the requested versions exists in the selected scope, grep exits with an error.
  If some are missing, it reports them alongside the results. Check `docrag sources --all-versions` for older version names.
  An incomplete manifest can hide versions from default results. Restore the manifest from backup
  before relying on latest status.

## Adding documents
Your config needs `allow_upload = true`. In standalone mode `docrag` converts with docmill on your machine (in the
glibc and Windows bundles); in server mode the server does the conversion.

```bash
docrag ingest datasheet.pdf --vendor ti --tool tmp102 --version A
docrag ingest manuals/ --vendor acme --tool widget --version 2.0          # a folder: subfolders kept
docrag ingest bundle.zip --category internal --vendor acme --tool widget --version 2026-12            # an archive: ingested like a folder
docrag ingest specs.tar.zst --vendor acme --tool widget --version 2.0     # .zip, .tar.gz/.tgz, .tar.zst/.tzst
```

- **Supported:** PDF, DOCX, PPTX, XLSX, HTML, CSV, Markdown, text, and `.zip`, `.tar.gz` or `.tar.zst` archives of these.
  - If a folder scan fails, ingest reports the affected paths, keeps completed results and exits non-zero.
  - Folder and archive scans skip symbolic links. Results list skipped archive links in `warnings`. Unsupported archive members are skipped.
  - When a folder contains both `report.pdf` and `report.docx`, new conversions use
    `report.pdf.md.zst` and `report.docx.md.zst`. Existing documents keep their names.
  - Folder uploads pack ordinary files into a `.tar.zst` and send each archive separately. Archives inside archives are skipped.
    The defaults are 1,000,000 entries (`max_archive_files`) and 64 GiB expanded data (`max_unpacked_gb`) per archive or packed folder.
    The writer checks staging space for the expanded archive plus 10% (at least 64 MiB extra).
    Directory entries and skipped members count. Split large inputs or configure both client and server.
  - Folder and archive adds publish every 500 files. Ctrl-C and SIGTERM stop conversion
    and publish the completed files in the current group.
  - One bad file doesn't stop the others in `docrag add`, uploaded archives and packed folders: a file that can't be
    converted, has an invalid or too long name, or exists with different content is left out and the rest are added.
    Stderr names every file left out, with the reason, and counts newly published files. The exit code is 3 when
    each of them exists with different content, else 1.
    Problems every file would meet stop the add at once: docmill or its models missing, a full disk or a store that
    can't be read or written. So do GitHub imports, and separate files sent to a server one by one, at their first failure.
    Fix the cause and rerun the same command. Intact files are skipped unless you requested `--reconvert`.
  - Lock files Office keeps beside open documents (`~$report.docx`) are skipped in folders and archives.
- **Archive integrity.** Before publishing any member, the writer checks ZIP CRCs, gzip trailers,
  zstd frame completion and available checksums, and both TAR end blocks. A zstd frame without
  a checksum cannot detect every content change. Enable checksums when creating archives.
- **Remote size limit:** 1 GB per file or archive by default (`max_upload_mb`).
- **On a server:** up to 4 conversions run at once, and up to 16 requests wait. Retry a full queue later.
- **Same file again:** verifies the original, rebuilds damaged Markdown or missing converted figure PNGs and repairs a stale index when enabled.
  Use `--reconvert` with `docrag ingest` or `docrag add` to regenerate intact output, for example
  after a docmill upgrade. A different source name or format counts as a change even with identical bytes.
- **Repair one document.** For Markdown with imported images, reimport the original folder or archive
  with its images and the same relative paths. The stored Markdown alone cannot rebuild the figures.
  The writer refuses that repair and leaves surviving figures in place. A deleted imported figure PNG
  can't be checked against what was published, so supplying it again needs `--replace`, which
  archives the surviving figures first. If the stored Markdown is gone too, the same images repair it
  without `--replace`, and different images need it.
  For other documents, when original access is enabled, run the missing Markdown warning's command on the writer host.
  It includes absolute paths for the original and for `--md`, `--raw` and `--archive`.
  Check that the paths match the mounted store. For custom categories, pass `--config` with the store configuration.
  `--name` sets the original path relative to the ingested folder or archive. For example, use
  `docrag add /backup/guide.pdf --name manuals/guide.pdf --vendor acme --tool widget --version 1`.
  Preserve the category and caption options. Unchanged originals need no `--replace`.
- **Changed file under the same version:** exit code 3. `--replace` swaps it, and the old original is kept in `archive/`.
  The version keeps its place: replacing an older version doesn't make it the latest. `--replace --not-latest` takes the flag away.
  For archives and packed folder uploads, confirming a replacement covers every conflict in that archive.
  To replace only selected members, ingest those files separately.
- **Accented names:** `é` can be stored as one character or as `e` and an accent (files from macOS). Both are the same
  document, stored under the first form.
- **New version:** becomes the latest for that document. `--not-latest` adds an older one.
- **Conversion time:** PDFs go through layout and table models on CPU. Time a representative datasheet before a
  large import.

- All categories require `--vendor` and `--tool`. Reserve `_assets` folders for figures.
- For plain Markdown instead of `.md.zst`, run `docrag add` on the store host, for example
  `docrag add notes.pdf --vendor acme --tool widget --version 1 --no-compress`.
  Supply `--caption-url` and `--caption-model` together. Both sync commands also accept these flags.
- The server gives each upload one hour by default (`conversion_timeout_secs = 3600`).
  A packed folder or archive shares one deadline. Split large batches or ask the operator to raise it.
  Local ingestion has no deadline. On timeout, conflict or conversion failure, check the JSON `results`
  for completed documents. A file being published at interruption may need verification.
  After a timeout or lost reply use `docrag find`
  and `docrag stat` to compare the version and original SHA-256 before retrying. Check each archive member.

### Conversion with docmill

docrag converts PDF, Office and HTML files with docmill, which runs Docling's layout and table models. The glibc
and Windows bundles carry it; the operator installs its models ([deployment](DEPLOYMENT.md#docmill-and-its-models)).
On remote uploads the server converts. Markdown, text and CSV are stored without docmill.
docmill runs no OCR, so text on a scanned page, or in a figure with no text layer, does not reach the Markdown.
Check such pages in the figure PNGs or the original ([below](#reading-original-files)). docmill can misread some
tables, so check important values against the original.

## Reading original files

Use the Markdown citation as the key. When the store allows access, save
a new file with `docrag original docs/acme/widget/v1/manual.md --out manual.pdf`.
Add `--page 4` and use `--out page.png` for a drawing or table on page 4.
Grep shows [p.N] for hits following source page markers. Pages start at 1.
Request one page per call. MCP `original` takes `path` and optional integer
`page`. With a remote source, MCP always lists `original` (and `search`), because
listing tools never waits on the network. If the server doesn't allow originals,
a call answers "Original unavailable. Use the Markdown citation instead."
Otherwise it returns a PNG for a page or an embedded file up to 1 MiB.
HTTP GET `/v1/original?path=docs/acme/widget/v1/manual.md&page=4` returns
a PNG. Omit page for the bytes. X-Docrag-Name gives the percent-encoded
source name. The server limits original files to 128 MiB.

Broad MCP grep responses may show a preview. Match counts cover the whole
query. Narrow the path or pattern, or request `full=true` for all lines.
CLI grep always returns all lines.

## Uploading Markdown

Use `docrag ingest notes --vendor acme --tool widget --version 1` with a
folder containing Markdown and its linked image files, or upload a ZIP,
tar.gz or tar.zst of the tree. This works on a local or remote store.
Inline relative links such as `![plot](figures/plot.png)` import PNG, JPEG,
GIF, BMP or WebP images as PNG figures numbered by link position (the third
distinct image link is `fig_003.png`; a repeated link keeps its first number). Keep files inside the submitted tree. A lone
Markdown file uploads without its images and reports missing links in the
result; submit the folder later to supply them, and the figure numbers stay the
same. Once a document has figures, an import missing any of its images is
refused, even with `--replace`. Changing an image of a published document
needs `--replace`, which archives the old figures. Image links inside code are
left as text, with a warning.

## Importing a GitHub repository

On the writer host run, for example,

```sh
docrag add --from-github acme/widgets --ref release-2 --path docs --path guides --vendor acme --tool widget --category docs
```

The same flags work with `docrag ingest` on a local writer. Omit --ref for
the default branch or supply a branch, tag or full commit ID. Omit --path
for the whole repository. Tags supply the version. Otherwise use --version
or accept the short commit ID. Standard store version naming applies.
Git fetches shallow history and reads selected blobs without checkout conversions. Stat includes
the commit and blob URL. Use a dedicated vendor/tool for each repository.
Unchanged documents in the same version are skipped. A new version
publishes a separate snapshot. Previously imported files missing from the
selection upstream are reported and kept. Unsupported entries are counted.
Files kept in Git LFS are skipped with a warning: clone the repository, run `git lfs pull` and add the folder.
See DEPLOYMENT.md for private repositories and Enterprise configuration.
