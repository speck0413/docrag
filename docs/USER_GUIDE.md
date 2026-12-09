# docrag user guide

For people and agents who look things up in a docrag store, and for whoever adds documents to it.

## Set up
- **Readers:** install the `docrag` binary (from the release, or `cargo install --path .`).
- **Configuration:** put a `docrag.toml` in the folder you work from, or pass `--config`. Use one of the following:
  - **Standalone:** `[paths] md_dir = "/mnt/share/docrag/md"`. The `raw/` folder sits next to `md/`.
  - **Server:** `mode = "remote"` and `server_url = "http://docs.example:8790"`.
- **Claude Code:** install the plugin (`/plugin marketplace add <repo>`, then `/plugin install docrag`), or run
  `docrag mcp` as an MCP server.

## Finding things
| command | what it does |
|---|---|
| `docrag sources` | which stores are in use and whether they are reachable |
| `docrag ls [path]` | browse `docs/<vendor>/<tool>/<version>/…`, `internal/`, `feedback/` |
| `docrag find <glob>` | find documents by name |
| `docrag grep <regex> [path] [-i] [-l\|-c] [-V 1.0]` | search the text; latest versions only, unless `-V` is given |
| `docrag read <path>:<from>-<to>` | read lines; every line carries its number for citations |
| `docrag stat <path>` | title, versions, original file, page count |
| `docrag image <path>/<doc>_assets/fig_003.png` | a figure (the MCP returns it as an image) |
| `docrag search "<question>"` | semantic search, only if the store has it turned on |

**Tips**
- Cite as `path:line`. `<!-- page: N -->` markers give the page in the original PDF.
- Figure-only values such as pinouts, package drawings and plots live in the PNGs, so read the image.
  - Captions, when present, are marked unverified.
- `feedback/` overrides `internal/`, which overrides vendor docs: the priority is 3, then 2, then 1.
- Results come only from the latest version of each document unless you ask for a version with `-V`.

## Adding documents
Your config needs `allow_upload = true`. In standalone mode `docrag-ingest` must also be installed; in server mode
the server does the conversion.

```bash
docrag ingest datasheet.pdf --vendor ti --tool tmp102 --version A
docrag ingest manuals/ --vendor acme --tool widget --version 2.0          # a folder: subfolders kept
docrag ingest bundle.zip --category internal --version 2026-12            # an archive: ingested like a folder
docrag ingest specs.tar.zst --vendor acme --tool widget --version 2.0     # .zip, .tar.gz/.tgz, .tar.zst/.tzst
```

- **Supported:** PDF, DOCX, PPTX, XLSX, HTML, CSV, Markdown, text, and `.zip`, `.tar.gz` or `.tar.zst` archives of these.
  - Other files in an archive are skipped.
  - A folder sent to a server is packed into one `.tar.zst` automatically.
- **Size limit:** 1 GB per file or archive by default (`max_upload_mb`).
- **On a server:** up to 4 conversions run at once, and the rest wait in a queue.
- **Same file again:** nothing happens.
- **Changed file under the same version:** exit code 3. `--replace` swaps it, and the old original is kept in `archive/`.
- **New version:** becomes the latest for that document. `--not-latest` adds an older one.
- **Conversion time:** PDFs take about 2 s a page on CPU, so a 1,000-page datasheet takes about half an hour.
