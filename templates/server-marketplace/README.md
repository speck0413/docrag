# Server marketplace template

A Claude Code marketplace with one plugin that points agents at **one docrag server**. Its skill says what the
server holds and when to use it, and its MCP server reads only that server. Copy this folder once per server
(or add more plugins to one marketplace), fill in the blanks, and publish it.

## 1. Fill in the blanks
Replace every `{{…}}` in these files:
`.claude-plugin/marketplace.json`, `plugins/docrag-server/.claude-plugin/plugin.json`,
`plugins/docrag-server/.mcp.json`, `plugins/docrag-server/docrag.toml` and
`plugins/docrag-server/skills/docrag-server/SKILL.md`.

| blank | what to put | example |
|---|---|---|
| `{{MARKETPLACE_NAME}}` | marketplace name, lowercase with hyphens | `acme-docs` |
| `{{OWNER}}` | team that maintains it | `ACME firmware team` |
| `{{PLUGIN_NAME}}` | plugin, skill and MCP server name, lowercase with hyphens; unique per server | `docrag-acme-widgets` |
| `{{SERVER_NAME}}` | what people call the server | `ACME widget documentation server` |
| `{{SERVER_URL}}` | scheme, host name or IP, and port, with no trailing slash | `http://docs.acme.lan:8321` |
| `{{SOURCE_NAME}}` | short label for this server, shown in scope notes (and in `source::path` citations when a config reads several sources) | `acme` |
| `{{WHEN_TO_USE}}` | one phrase: the questions this server answers | `questions about ACME widget hardware, firmware and datasheets` |
| `{{WHEN_NOT_TO_USE}}` | what belongs elsewhere | `other vendors' parts or general programming questions` |
| `{{SCOPE_PATHS}}` | default read scope: quoted `/category/vendor/tool` paths, comma-separated; `"/"` for everything | `"/docs/acme/widget", "/feedback/acme/widget"` |
| `{{ALLOW_UPLOAD}}` | `true` to offer `docrag ingest` to this server, otherwise `false` | `false` |
| `{{CATEGORY}}`, `{{VENDOR}}`, `{{TOOL}}`, `{{CONTENTS}}`, `{{VERSIONS}}` | one coverage row; copy the row for each tool | `docs`, `acme`, `widget`, `datasheets and manuals`, `v1, v2 (latest)` |
| `{{VERSION_POLICY}}` | which version to answer from | `Answer from the latest version unless the user names one; field units run v1.` |

Check that nothing is left: `grep -rn --exclude=README.md '{{' .` prints nothing. To serve several servers, give each its own
`{{PLUGIN_NAME}}`, and copy `plugins/docrag-server` once per server with its own entry in `marketplace.json`.

## 2. Publish it
Commit the folder to a git repository your team can read (or put it on a shared drive).

## 3. Install it (each user)
1. Put `docrag` on `PATH`: extract a docrag bundle for your platform. A client needs only the `docrag` binary,
   not Python.
2. In Claude Code: `/plugin marketplace add <git URL, owner/repo, or folder path>`, then
   `/plugin install {{PLUGIN_NAME}}@{{MARKETPLACE_NAME}}`.
3. Check it: `docrag --config <plugin folder>/docrag.toml ls` lists the server's documents.

The server's operator sets what it serves, whether it accepts uploads, and who can reach it (see
`docs/DEPLOYMENT.md` in the docrag bundle). docrag has no logins, so put a proxy or network rules in front of it.
