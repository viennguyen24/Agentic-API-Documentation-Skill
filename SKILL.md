---
name: API-documentation-builder
description: >
  Generates a dedicated documentation skill for any library/framework.
  Accepts documentation URLs, GitHub repo URLs, and Swagger/OpenAPI spec URLs as input.
  Produces a fully functional `{library_name}-documentation` skill with static reference files,
  example code snippets, and a live MCP documentation server.

---

# API Documentation Builder Skill

## What This Skill Does
- Takes a **library name**, a list of **documentation sources** (web URLs, GitHub repositories, Swagger/OpenAPI specs), and an optional **output directory**.
- Generates a new skill folder `**{output_skill_dir}**/{library_name}-documentation/` containing:
  - `SKILL.md` – usage instructions for the generated skill.
  - `reference.md` – detailed API reference with citations.
  - `examples.md` – code examples in supported languages.
  - `mcp-server/` – a FastMCP server that provides live documentation lookup.
  - `scripts/` – helper scripts for building and updating the MCP server.

## Input Parameters
| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `library_name` | string | yes | Identifier for the target library (lower‑case, alphanumeric, hyphens allowed). |
| `docs_urls` | list[string] | yes | One or more URLs pointing to documentation sites, GitHub repos, or Swagger/OpenAPI specs. |
| `languages` | list[string] | no (default `["python"]`) | Languages/SDKs the user wants examples for (e.g., `python`, `javascript`). |
| `output_skill_dir` | string | no (default `~/.claude/skills/`) | The base directory where the new `{library_name}-documentation` skill folder will be created. |

## Validation Rules
- `library_name` must be non‑empty, lower‑case, and contain only letters, numbers, or hyphens.
- Each entry in `docs_urls` must be a syntactically valid HTTP/HTTPS URL.
- At least one URL must be provided; otherwise the skill will ask the user for a source.
- `output_skill_dir` must be a valid and writable directory path.

## Workflow (What the Agent Should Do)
1. **Validate inputs** – abort with a clear error message if any rule fails.
2. **Create output directory**: `Path(output_skill_dir) / f"{library_name}-documentation/`.
3. **Classify each URL**:
   - GitHub repo → `fetch_github_content`
   - Swagger/OpenAPI spec → `parse_swagger_spec`
   - General documentation site → `crawl_html_site`
4. **Ingest documentation** by calling the appropriate modular function for each URL.
5. **Merge all ingested content** and generate `reference.md` and `examples.md` using the provided templates.
6. **Generate the target skill's `SKILL.md`** (includes live‑lookup instructions and background‑update logic).
7. **Run `scripts/build_mcp_server.py`** to scaffold the MCP server, install dependencies, and register it with the user's IDE configuration.
8. **Report results** – list created files, any unavailable sections, and IDE registration status.

## How to Use the Generated Skill
After the builder runs, you will have a new skill at `**{output_skill_dir}**/{library_name}-documentation`.
- Call `query_docs("your question")` to get live documentation with citations.
- The skill will automatically spawn a background update (Claude Code only) to keep the static files fresh.
- If the MCP server is unavailable, the skill falls back to the locally generated `reference.md`/`examples.md`.

## Error Handling & Transparency
- Any network or parsing error creates an **Unavailable Section** in `reference.md` with a citation to the original URL and the error message.
- All citations are retained so the user can verify the source manually.
- If IDE auto‑registration fails, the skill prints clear manual‑registration instructions.

## Supported Languages (default)
- Python (default). Add other languages via the `languages` input.

## Future Extensions
- Add a `search_docs` tool (currently out of scope).
- Extend Swagger parsing to include additional extensions.
