# API Documentation Builder Skill – Implementation Plan

## Overview

A generator skill (`API-documentation-builder`) that accepts documentation sources at runtime (URLs, GitHub repos, Swagger UI links) and produces a new `{library_name}-documentation` skill locally under `~/.claude/skills/`. The generated skill includes static reference files, code examples, and a live MCP documentation server with background auto-updating.

---

## Success Metrics & Tests

### Functional Tests

| # | Test | Pass Condition |
|---|------|----------------|
| T1 | Invoke builder with `library_name=httpx`, `docs_urls=["https://www.python-httpx.org/"]` | Creates `~/.claude/skills/httpx-documentation/` with `SKILL.md`, `reference.md`, `examples.md`, `mcp-server/server.py`, `mcp-server/requirements.txt` |
| T2 | Invoke builder with a Swagger spec URL (e.g. `https://petstore.swagger.io/v2/swagger.json`) | `reference.md` contains endpoint definitions parsed from the spec (not scraped HTML) with correct HTTP methods, parameters, and response schemas |
| T3 | Invoke builder with a GitHub repo URL (e.g. `https://github.com/encode/httpx`) | `reference.md` contains API signatures extracted from source code in `src/`; does NOT contain content from `tests/`, `.github/`, config files |
| T4 | Provide a root documentation URL that requires child-page crawling | `reference.md` contains content from child pages (depth ≤ 3, ≤ 30 pages), not just the landing page |
| T5 | Provide a URL that returns HTTP 500 or times out | No crash. The failed page is marked as `## Unavailable Section` in `reference.md` with the original URL |
| T6 | Query the generated MCP server with `query_docs("how to make a GET request")` | Returns ≥ 1 result with `content`, `source_url`, and `citation` fields; response time < 2s after startup |
| T7 | Check generated `reference.md` and `examples.md` for citations | Every section has a `Source: [url](url)` line linking to the original page |
| T8 | Run builder and check IDE config | MCP server entry added to `.cursor/mcp.json` OR `~/.claude/settings.json` OR fallback instructions printed |
| T9 | Invoke the generated skill, then check if `reference.md` was updated in the background | After the user gets an answer, `reference.md` should have a newer timestamp if fresh content was available |
| T10 | Invoke the generated skill in an environment without background agent support | User gets their answer synchronously; no crash; a note about manual update is provided |

### Performance Targets

| Metric | Target |
|--------|--------|
| MCP server startup + index build | < 30s for ≤ 30 pages |
| `query_docs` latency (after startup) | < 2s |
| Cached `query_docs` latency | < 200ms |
| Background update impact on main flow | 0 (non-blocking) |

---

## Generated Output Structure

For a library called `foo`:

```
~/.claude/skills/foo-documentation/
├── SKILL.md               # Claude Code skill with frontmatter, usage instructions
├── reference.md           # API schemas, endpoints, detailed descriptions + citations
├── examples.md            # Code examples, common patterns, debugging + citations
├── mcp-server/
│   ├── server.py          # FastMCP server (modular ingestion, persistent BM25, caching)
│   └── requirements.txt
└── scripts/
    └── build_mcp_server.py
```

---

## Phase 1: Core Skill Structure

### Goal
Create the builder skill directory and the `SKILL.md` that tells Claude Code how to use it.

### Steps

1. Create directory `~/.claude/skills/API-documentation-builder/`.
2. Write `SKILL.md` with Claude Code frontmatter:
   ```yaml
   ---
   name: API-documentation-builder
   description: >
     Generates a dedicated documentation skill for any library/framework.
     Accepts documentation URLs, GitHub repos, and Swagger specs as input.
     Produces a fully functional skill with static docs and a live MCP server.
   globs:
   alwaysApply: false
   ---
   ```
3. The body of `SKILL.md` must contain:
   - **Inputs section**: defines what the agent must collect from the user:
     - `library_name` (required, string)
     - `docs_urls` (required, list of strings — any mix of doc site URLs, GitHub repo URLs, Swagger/OpenAPI spec URLs)
     - `languages` (optional, list of strings, default `["python"]`)
   - **Input validation rules**:
     - `library_name` must be non-empty, lowercase, alphanumeric + hyphens only
     - Each URL in `docs_urls` must be a valid HTTP/HTTPS URL
     - If no `docs_urls` provided, ask the user — do not proceed without at least one source
   - **Orchestration workflow** (step-by-step instructions for the agent):
     1. Validate all inputs
     2. Create the output directory: `~/.claude/skills/{library_name}-documentation/`
     3. Classify each URL in `docs_urls` by type:
        - GitHub repo → contains `github.com/{org}/{repo}`
        - Swagger/OpenAPI → ends in `.json`/`.yaml` or contains `swagger`/`openapi` in path
        - HTML documentation site → everything else
     4. For each URL, call the appropriate ingestion function (Phase 2)
     5. Merge all ingested content and call `write_static_files()` to generate `reference.md` and `examples.md` (Phase 3)
     6. Generate the target skill's `SKILL.md` (Phase 3)
     7. Run `scripts/build_mcp_server.py` to scaffold the MCP server, install dependencies, and register with the IDE (Phases 4–5)
     8. Report to the user what was created and any sections that failed

### Success Criteria
- Skill is recognized by Claude Code (appears in skill list)
- Correctly parses and validates inputs
- Provides clear error messages for invalid inputs (e.g., missing `library_name`, malformed URL)

### Checkpoint
Run: invoke the skill with `library_name=test-lib`, `docs_urls=["https://example.com"]`. Verify the directory `~/.claude/skills/test-lib-documentation/` is created (even if empty at this phase).

---

## Phase 2: Documentation Ingestion Modules

### Goal
Implement four separate functions, each handling one source type. All functions return a common intermediate format for downstream processing.

### Common Return Format

```python
@dataclass
class IngestedPage:
    source_url: str          # original URL for citation
    source_type: str         # "html" | "swagger" | "github"
    title: str               # page/section title
    content_markdown: str    # parsed content as markdown
    content_type: str        # "reference" | "example" | "overview"
    error: Optional[str]     # None if success, error message if failed
```

### Steps

#### 2a. `crawl_html_site(entry_url: str, max_depth: int = 3, max_pages: int = 30) -> List[IngestedPage]`

1. Fetch the entry URL using `httpx.AsyncClient` with timeout (10s per request).
2. Parse the HTML with `beautifulsoup4`.
3. **Discover child pages** using breadth-first crawl:
   - Extract all `<a href>` links.
   - Filter to same-domain links only.
   - Prioritize links found inside `<nav>`, `<aside>`, `<div role="navigation">` elements — these are most likely documentation navigation.
   - Also check `<title>` and `<meta name="description">` tags for documentation keywords (`Documentation`, `API Reference`, `Guide`, `Tutorial`, `Getting Started`).
   - Skip links matching patterns: `login`, `signup`, `pricing`, `blog`, `privacy`, `terms`, `social`, `twitter`, `linkedin`, `github.com` (external).
   - Respect `max_depth` and `max_pages` limits.
4. Fetch all discovered pages concurrently using `asyncio.gather` with semaphore (max 5 concurrent).
5. Convert each page's HTML to markdown using `markdownify`.
6. Classify each page as `"reference"` or `"example"` based on URL path and content heuristics (presence of code blocks → example, presence of parameter tables → reference).
7. Return list of `IngestedPage`. For failed fetches, return an `IngestedPage` with `error` set and `content_markdown` empty.

#### 2b. `parse_swagger_spec(spec_url: str) -> List[IngestedPage]`

1. Fetch the spec URL using `httpx`.
2. Detect format: `.json` → `json.load()`, `.yaml`/`.yml` → `yaml.safe_load()`.
3. Handle Swagger UI HTML pages: if the response is HTML (not JSON/YAML), look for the spec URL in the page source (usually in a `<script>` tag or `url` parameter) and fetch that instead.
4. Parse the spec:
   - Extract `info.title`, `info.description`, `info.version` for the overview.
   - Iterate over `paths` → for each path + method:
     - Extract: HTTP method, path, summary, description, parameters (name, type, required, description), request body schema, response schemas (by status code).
     - Format as markdown following the reference template structure.
   - Extract `components/schemas` (OpenAPI 3) or `definitions` (Swagger 2) for data model documentation.
5. Each endpoint becomes one `IngestedPage` with `content_type="reference"`.
6. If the spec contains `x-code-samples` or similar extensions, extract those as `content_type="example"`.
7. On parse failure, return a single `IngestedPage` with `error` set.

#### 2c. `fetch_github_content(repo_url: str) -> List[IngestedPage]`

1. Parse the repo URL to extract `{owner}/{repo}`.
2. Use GitHub API (`https://api.github.com/repos/{owner}/{repo}`) to:
   - Fetch repo metadata (description, language, topics).
   - Fetch the repository tree (`GET /repos/{owner}/{repo}/git/trees/{default_branch}?recursive=1`).
3. **Filter the tree to library footprint only**:
   - **Include**:
     - `README.md`, `README.rst` (root level)
     - All `.md` files in `docs/`, `doc/`, `documentation/`
     - All `.md` files in `examples/`, `example/`
     - Source files (`.py`, `.js`, `.ts`, `.go`, `.rs`, `.java`) in `src/`, `lib/`, `{library_name}/` (the main package directory)
     - Type definition files: `*.pyi`, `*.d.ts`, `types.py`, `typing.py`, `interfaces.ts`
     - `CHANGELOG.md`, `MIGRATION.md` (useful for API changes)
   - **Exclude** (hard ignore list):
     - Directories: `tests/`, `test/`, `testing/`, `__tests__/`, `spec/`, `lint/`, `format/`, `.github/`, `.vscode/`, `.devcontainer/`, `.git/`, `.cursor/`, `.claude/`, `.idea/`, `scripts/`, `ci/`, `cd/`, `hooks/`, `build/`, `dist/`, `node_modules/`, `venv/`, `__pycache__/`, `.tox/`, `.mypy_cache/`, `.pytest_cache/`, `coverage/`, `vendor/`, `third_party/`
     - Files: `.editorconfig`, `.prettierrc`, `.eslintrc*`, `pyproject.toml` (unless it contains `[project]` metadata), `setup.cfg`, `Makefile`, `Dockerfile`, `docker-compose*`, `*.lock`, `.env*`, `.gitignore`, `.gitattributes`, CI/CD YAML (`.github/workflows/*.yml`, `.travis.yml`, `.circleci/*`)
4. Fetch included files via raw GitHub URLs (concurrent, semaphore limited).
5. For source code files, extract the **public API surface**:
   - Python: class definitions, function signatures (with type hints), docstrings, `__all__` exports.
   - JavaScript/TypeScript: exported functions, classes, interfaces, type definitions.
   - Other languages: exported/public symbols with signatures.
   - Do NOT include function bodies/implementation details unless they are short and illustrative.
6. For markdown files: convert directly to `IngestedPage`.
7. For source files: format extracted API surface as markdown and create `IngestedPage` with `content_type="reference"`.
8. Example files (from `examples/` directory): create `IngestedPage` with `content_type="example"`.

#### 2d. Error handling across all ingestion functions

- Every network call wrapped in try/except with specific handling for:
  - `httpx.TimeoutException` → log, mark page as unavailable
  - `httpx.HTTPStatusError` (4xx/5xx) → log status code, mark page as unavailable
  - `json.JSONDecodeError` / `yaml.YAMLError` → log, mark spec as unavailable
  - `KeyError` / `TypeError` during parsing → log, mark section as unavailable
- Unavailable pages produce an `IngestedPage` with:
  ```python
  IngestedPage(
      source_url=url,
      source_type=source_type,
      title=f"Unavailable: {url}",
      content_markdown="",
      content_type="reference",
      error=f"Failed to fetch/parse: {error_message}"
  )
  ```
- The agent is instructed to report all errors to the user after generation completes.

### Success Criteria
- `crawl_html_site("https://www.python-httpx.org/")` returns ≥ 5 pages with non-empty content
- `parse_swagger_spec("https://petstore.swagger.io/v2/swagger.json")` returns endpoint pages with correct HTTP methods and parameters
- `fetch_github_content("https://github.com/encode/httpx")` returns README + source API signatures, does NOT return test files
- All functions return `IngestedPage` objects with `error` set (not exceptions) on failure

### Checkpoint
Run each function independently against a known URL. Verify output structure and content quality.

---

## Phase 3: Static File Generation

### Goal
Transform `IngestedPage` lists into well-structured `reference.md`, `examples.md`, and the target skill's `SKILL.md`.

### Steps

#### 3a. `write_static_files(pages: List[IngestedPage], output_dir: str, library_name: str, languages: List[str])`

1. Separate `pages` into two groups based on `content_type`:
   - `reference_pages` = pages where `content_type == "reference"` or `content_type == "overview"`
   - `example_pages` = pages where `content_type == "example"`
2. **Generate `reference.md`**:
   - Write header: `# {Library Name} API Reference`
   - Write overview section from pages with `content_type == "overview"` (if any)
   - For each `reference_pages` entry:
     - If `error` is set, write:
       ```markdown
       ## Unavailable: {title}
       > Documentation for this section could not be fetched or parsed.
       > See the original source for manual review: [{source_url}]({source_url})
       > Error: {error}
       ```
     - If `error` is None, write the `content_markdown` under a heading derived from `title`
     - Append citation: `*Source: [{source_url}]({source_url})*`
   - Write footer: link to `examples.md` for usage examples
3. **Generate `examples.md`**:
   - Write header: `# {Library Name} Usage Examples`
   - Note supported languages: `Supported languages: {", ".join(languages)}`
   - For each `example_pages` entry:
     - Same unavailable/available logic as reference
     - Append citation
   - Write footer: link to `reference.md` for API details
4. Write both files to `output_dir`.

#### 3b. Create `reference-template.md`

This template lives in the builder skill directory and serves as a structural guide. Content:

```markdown
# {Library Name} API Reference

> Auto-generated from library documentation sources. Each section includes a citation linking to the original source.
> For complete live documentation, use the MCP server's `query_docs` tool.
> Sections marked "Unavailable" could not be fetched — see the linked URL for manual review.

## Overview
{Library description, purpose, what problem it solves, what output it produces.}

## Supported SDKs
{List of supported languages/SDKs with version requirements.}

## Setup Guide
{Installation instructions, authentication setup, environment variables.}

## Documentation Lookup
- **Live**: Query the MCP server's `query_docs(query)` tool for up-to-date information with citations.
- **Fallback**: For complete API details, see [reference.md](reference.md). For usage examples, see [examples.md](examples.md).

---

## Endpoints / API Methods

### {Endpoint/Method Name}
`{HTTP Method} {/path}` or `{function_signature}`

**Description:** {What this endpoint/method does.}

**Parameters:**
| Name | Type | Required | Description |
|------|------|----------|-------------|
| `{param}` | `{type}` | {yes/no} | {description} |

**Request Example:**
```{language}
{request code example}
```

**Response Schema:**
```json
{response schema}
```

**Response Example:**
```json
{response example}
```

*Source: [{original_url}]({original_url})*

---

## Data Models / Schemas

### {Model Name}
{Model description.}

| Field | Type | Description |
|-------|------|-------------|
| `{field}` | `{type}` | {description} |

*Source: [{original_url}]({original_url})*
```

#### 3c. Create `examples-template.md`

```markdown
# {Library Name} Usage Examples

> Auto-generated from library documentation and source code.
> Each example includes a citation to its original source.
> Supported languages: {languages}

## Basic Setup / Initialization

```{language}
{initialization code}
```

*Source: [{original_url}]({original_url})*

---

## Common Tasks

### {Task Name}

**What it does:** {Brief description}

```{language}
{code example}
```

**Expected output:**
```
{expected output}
```

*Source: [{original_url}]({original_url})*

---

## Advanced Usage

### {Advanced Topic}

```{language}
{advanced code example}
```

*Source: [{original_url}]({original_url})*

---

## Debugging & Troubleshooting

### {Problem Description}
**Symptoms:** {What the user observes}
**Cause:** {Why it happens}
**Solution:**
```{language}
{fix code}
```

*Source: [{original_url}]({original_url})*
```

#### 3d. Generate the target skill's `SKILL.md`

Write `{output_dir}/SKILL.md` with:

```yaml
---
name: {library_name}-documentation
description: >
  Documentation skill for {Library Name}. Provides API reference, code examples,
  and live documentation lookup via MCP server. Supports: {languages}.
globs:
alwaysApply: false
---
```

Body content:

```markdown
# {Library Name} Documentation Skill

## What This Skill Does
{Description of the library: what problem it solves, what it produces, its primary use case.}

## Supported SDKs
{List of languages with versions.}

## Setup
{Installation commands, env vars, auth setup.}

## How to Use This Skill

### Live Documentation Lookup (Preferred)
1. Call the MCP server's `query_docs(query)` tool with your question.
2. The server returns relevant documentation snippets with citations.
3. Use the returned content to answer the user immediately.

### Background Update (Claude Code Only)
After answering the user:
1. If running in Claude Code (CLI or VS Code extension), spawn a background agent
   (`Agent` tool with `run_in_background: true`) with the prompt:
   "Compare the fresh documentation content just retrieved against the local
   `reference.md` and `examples.md` in `~/.claude/skills/{library_name}-documentation/`.
   Merge any new endpoints, schemas, or examples into the appropriate file.
   Preserve existing citations. Mark any failed fetches as Unavailable sections.
   Then call the MCP server's `refresh_index()` tool to update the live index."
2. This runs in the background — do NOT wait for it before responding to the user.

### Graceful Degradation
- If the MCP server is unavailable or returns no results, fall back to the local files:
  - For API details: see [reference.md](reference.md)
  - For code examples: see [examples.md](examples.md)
- If background agents are not supported in the current environment, skip the background
  update. Optionally inform the user they can manually trigger a refresh.

### Citations
Every piece of information returned by the MCP server or stored in static files includes
a source URL. Always include these citations in responses so the user can verify.
```

### Success Criteria
- `reference.md` follows the template structure with proper headings, tables, and code blocks
- `examples.md` contains runnable code examples with language tags
- Every section in both files has a `Source:` citation line
- Unavailable sections are clearly marked with the original URL and error reason
- Generated `SKILL.md` has valid Claude Code frontmatter

### Checkpoint
Run Phase 2 ingestion against `https://www.python-httpx.org/`, then pass results to `write_static_files()`. Open the generated `reference.md` and `examples.md` and verify structure, citations, and content quality.

---

## Phase 4: MCP Server Implementation

### Goal
Create the FastMCP server that provides live documentation queries with a persistent BM25 index.

### Steps

#### 4a. Generate `mcp-server/server.py`

The `build_mcp_server.py` script writes this file into the target skill directory. The server contains:

1. **Imports and configuration**:
   ```python
   from fastmcp import FastMCP
   import httpx
   from bs4 import BeautifulSoup
   from markdownify import markdownify
   from rank_bm25 import BM25Okapi
   import asyncio
   import json
   import yaml
   import time
   from dataclasses import dataclass
   from typing import Optional
   from pathlib import Path
   ```

2. **Server initialization**:
   ```python
   mcp = FastMCP("{library_name}-docs")

   # Configuration baked in at generation time
   CONFIG = {
       "library_name": "{library_name}",
       "doc_urls": [...],       # original URLs from builder input
       "languages": [...],      # supported languages
       "skill_dir": "...",      # path to the skill directory
   }
   ```

3. **Global state** (populated at startup):
   ```python
   _bm25_index: Optional[BM25Okapi] = None
   _documents: list[dict] = []           # [{content, source_url, title}]
   _tokenized_corpus: list[list[str]] = []
   _cache: dict[str, tuple[float, list]] = {}  # query -> (timestamp, results)
   CACHE_TTL = 300  # 5 minutes
   ```

4. **Startup hook** — build index once:
   ```python
   @mcp.server.on_event("startup")
   async def startup():
       pages = await _ingest_all_sources()
       _build_index(pages)
   ```

5. **Ingestion functions** — imported/inlined from the modular functions in Phase 2:
   - `crawl_html_site()`
   - `parse_swagger_spec()`
   - `fetch_github_content()`
   - `_ingest_all_sources()` — calls the appropriate function for each URL in `CONFIG["doc_urls"]`, returns combined list of `IngestedPage`.

6. **Index building**:
   ```python
   def _build_index(pages: list[IngestedPage]):
       global _bm25_index, _documents, _tokenized_corpus
       _documents = []
       for page in pages:
           if page.error:
               continue
           _documents.append({
               "content": page.content_markdown,
               "source_url": page.source_url,
               "title": page.title,
           })
       _tokenized_corpus = [doc["content"].lower().split() for doc in _documents]
       if _tokenized_corpus:
           _bm25_index = BM25Okapi(_tokenized_corpus)
   ```

7. **`query_docs` tool**:
   ```python
   @mcp.tool()
   async def query_docs(query: str) -> list[dict]:
       """Search library documentation. Returns relevant sections with citations."""
       # Check cache
       cache_key = query.lower().strip()
       if cache_key in _cache:
           ts, results = _cache[cache_key]
           if time.time() - ts < CACHE_TTL:
               return results

       if _bm25_index is None:
           return [{"error": "Index not built. Server may still be starting up."}]

       tokenized_query = query.lower().split()
       scores = _bm25_index.get_scores(tokenized_query)

       # Get top 5 results with score > 0
       scored_docs = [(score, doc) for score, doc in zip(scores, _documents) if score > 0]
       scored_docs.sort(key=lambda x: x[0], reverse=True)
       top_results = scored_docs[:5]

       results = []
       for score, doc in top_results:
           results.append({
               "content": doc["content"][:2000],  # truncate to avoid huge responses
               "source_url": doc["source_url"],
               "citation": f"[{doc['title']}]({doc['source_url']})",
               "relevance_score": round(score, 3),
           })

       # Cache results
       _cache[cache_key] = (time.time(), results)
       return results
   ```

8. **`refresh_index` tool**:
   ```python
   @mcp.tool()
   async def refresh_index() -> dict:
       """Re-ingest documentation sources and rebuild the BM25 index."""
       global _cache
       try:
           pages = await _ingest_all_sources()
           _build_index(pages)
           _cache = {}  # clear cache after refresh
           return {"status": "ok", "documents_indexed": len(_documents)}
       except Exception as e:
           return {"status": "error", "message": str(e)}
   ```

9. **Server entrypoint**:
   ```python
   if __name__ == "__main__":
       mcp.run()
   ```

#### 4b. Generate `mcp-server/requirements.txt`

```
fastmcp>=2.0.0
httpx>=0.27.0
beautifulsoup4>=4.12.0
markdownify>=0.13.0
rank-bm25>=0.2.2
pyyaml>=6.0
```

### Success Criteria
- Server starts without errors
- Index is built at startup within 30s for ≤ 30 pages
- `query_docs("GET request")` returns relevant results with citations
- `refresh_index()` rebuilds the index and clears cache
- Cached queries return in < 200ms
- Server handles malformed queries gracefully (returns empty list, not crash)

### Checkpoint
Generate the MCP server for `httpx`. Start it manually (`python server.py`). Call `query_docs` via MCP inspector or direct stdio. Verify results contain citations and relevant content.

---

## Phase 5: IDE Integration & Auto-Registration

### Goal
Automatically register the generated MCP server in the user's IDE configuration, with clear fallback instructions.

### Steps

#### 5a. IDE detection and registration logic (inside `build_mcp_server.py`)

```python
def register_mcp_server(library_name: str, server_path: str):
    """Register the MCP server in the user's IDE configuration."""
    registered = False
    results = []

    # 1. Cursor: .cursor/mcp.json (project-level or home-level)
    cursor_configs = [
        Path.cwd() / ".cursor" / "mcp.json",
        Path.home() / ".cursor" / "mcp.json",
    ]
    for cursor_config in cursor_configs:
        if cursor_config.parent.exists():
            _register_cursor(cursor_config, library_name, server_path)
            results.append(f"Registered in Cursor: {cursor_config}")
            registered = True
            break

    # 2. Claude Code: ~/.claude/settings.json
    claude_config = Path.home() / ".claude" / "settings.json"
    if claude_config.parent.exists():
        _register_claude_code(claude_config, library_name, server_path)
        results.append(f"Registered in Claude Code: {claude_config}")
        registered = True

    # 3. VS Code: .vscode/settings.json
    vscode_config = Path.cwd() / ".vscode" / "settings.json"
    if vscode_config.parent.exists():
        _register_vscode(vscode_config, library_name, server_path)
        results.append(f"Registered in VS Code: {vscode_config}")
        registered = True

    # 4. Fallback: print instructions
    if not registered:
        results.append(_fallback_instructions(library_name, server_path))

    return results
```

#### 5b. Per-IDE registration functions

**Cursor** (`.cursor/mcp.json`):
```python
def _register_cursor(config_path, library_name, server_path):
    config = json.loads(config_path.read_text()) if config_path.exists() else {"mcpServers": {}}
    config.setdefault("mcpServers", {})
    config["mcpServers"][f"{library_name}-docs"] = {
        "command": "python",
        "args": [str(server_path)],
    }
    config_path.write_text(json.dumps(config, indent=2))
```

**Claude Code** (`~/.claude/settings.json`):
```python
def _register_claude_code(config_path, library_name, server_path):
    config = json.loads(config_path.read_text()) if config_path.exists() else {}
    config.setdefault("mcpServers", {})
    config["mcpServers"][f"{library_name}-docs"] = {
        "command": "python",
        "args": [str(server_path)],
    }
    config_path.write_text(json.dumps(config, indent=2))
```

**VS Code** (`.vscode/settings.json`):
```python
def _register_vscode(config_path, library_name, server_path):
    config = json.loads(config_path.read_text()) if config_path.exists() else {}
    mcp_key = "mcp.servers"
    config.setdefault(mcp_key, {})
    config[mcp_key][f"{library_name}-docs"] = {
        "command": "python",
        "args": [str(server_path)],
    }
    config_path.write_text(json.dumps(config, indent=2))
```

#### 5c. Fallback instructions

```python
def _fallback_instructions(library_name, server_path):
    return f"""
No IDE configuration detected. To manually register the MCP server:

1. Cursor: Add to .cursor/mcp.json:
   {{"mcpServers": {{"{library_name}-docs": {{"command": "python", "args": ["{server_path}"]}}}}}}

2. Claude Code: Add to ~/.claude/settings.json:
   {{"mcpServers": {{"{library_name}-docs": {{"command": "python", "args": ["{server_path}"]}}}}}}

3. VS Code: Add to .vscode/settings.json:
   {{"mcp.servers": {{"{library_name}-docs": {{"command": "python", "args": ["{server_path}"]}}}}}}
"""
```

### Success Criteria
- If `.cursor/` directory exists, `mcp.json` is created/updated with the server entry
- If `~/.claude/` exists, `settings.json` is updated
- If neither exists, clear instructions are printed to stdout
- Existing config entries are preserved (not overwritten)
- The registered command actually starts the server when the IDE invokes it

### Checkpoint
Run `register_mcp_server("test-lib", "/path/to/server.py")` in an environment with `.cursor/` present. Verify `mcp.json` contains the correct entry. Then run in an environment with no IDE configs and verify fallback instructions are printed.

---

## Phase 6: Background Update Mechanism

### Goal
After the generated skill answers a user query using the MCP server, update the local static files without blocking the user.

### Steps

#### 6a. Instructions baked into the generated skill's `SKILL.md`

The generated `SKILL.md` (from Phase 3d) already contains these instructions. This phase ensures they work correctly.

The workflow:
1. Agent calls `query_docs(query)` → gets fresh content with citations.
2. Agent responds to the user immediately with the MCP results.
3. Agent checks environment:
   - **Claude Code**: Spawns background agent via `Agent` tool with `run_in_background: true`.
   - **Other environments**: Skips background update. Optionally tells the user: "To refresh local docs, re-run the builder skill."

#### 6b. Background agent prompt (baked into generated `SKILL.md`)

The generated `SKILL.md` specifies the exact prompt for the background agent:

```
Compare the documentation content just retrieved from the MCP server against
the local reference.md and examples.md files in ~/.claude/skills/{library_name}-documentation/.

For each new piece of information (new endpoint, new parameter, new example, updated description):
1. Find the appropriate section in reference.md or examples.md.
2. If the section exists, update it with the fresh content. Preserve the existing citation
   and add the new citation below it.
3. If the section does not exist, append it to the appropriate file following the existing
   format and heading structure.
4. If any fetch failed during this process, mark the section as Unavailable with the URL.

After updating the files, call the MCP server's refresh_index() tool to rebuild
the BM25 index with the new content.

Do not modify SKILL.md. Only modify reference.md and examples.md.
```

#### 6c. Graceful degradation

If background agent spawning fails or is unavailable:
- The main workflow is unaffected (user already got their answer).
- The generated `SKILL.md` instructs the agent to silently skip the update.
- No error is shown to the user unless they explicitly ask about freshness.

### Success Criteria
- After a `query_docs` call, the background agent spawns and runs without blocking
- `reference.md` timestamp changes after the background agent completes
- New content from the MCP server appears in the updated `reference.md`/`examples.md`
- In non-Claude-Code environments, the main flow works without errors (background update is skipped)

### Checkpoint
Invoke the generated skill in Claude Code. Answer a question. Wait 30s. Check `reference.md` modification time. Verify new content was merged.

---

## Phase 7: Integration & `build_mcp_server.py` Orchestration

### Goal
Tie all phases together into the `scripts/build_mcp_server.py` script that the builder skill auto-executes.

### Steps

#### 7a. Script structure

```python
#!/usr/bin/env python3
"""
Build and configure MCP documentation server for a library skill.
Auto-executed by the API-documentation-builder skill.

Usage: python build_mcp_server.py --library-name <name> --docs-urls <url1> <url2> ... [--languages python javascript]
"""

import argparse
import asyncio
import subprocess
import sys
from pathlib import Path

# Import ingestion modules (inlined in this script or imported from a package)
# crawl_html_site, parse_swagger_spec, fetch_github_content, write_static_files

def main():
    args = parse_args()

    skill_dir = Path.home() / ".claude" / "skills" / f"{args.library_name}-documentation"
    skill_dir.mkdir(parents=True, exist_ok=True)

    # 1. Install dependencies
    install_dependencies()

    # 2. Ingest documentation from all sources
    pages = asyncio.run(ingest_all(args.docs_urls))

    # 3. Write static files (reference.md, examples.md)
    write_static_files(pages, skill_dir, args.library_name, args.languages)

    # 4. Generate MCP server files
    write_mcp_server(skill_dir, args.library_name, args.docs_urls, args.languages)

    # 5. Register MCP server in IDE
    results = register_mcp_server(args.library_name, skill_dir / "mcp-server" / "server.py")

    # 6. Report results
    report(skill_dir, pages, results)


def install_dependencies():
    """Install required Python packages."""
    deps = ["fastmcp>=2.0.0", "httpx>=0.27.0", "beautifulsoup4>=4.12.0",
            "markdownify>=0.13.0", "rank-bm25>=0.2.2", "pyyaml>=6.0"]
    # Try uv first, fall back to pip
    try:
        subprocess.run(["uv", "pip", "install"] + deps, check=True, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError):
        subprocess.run([sys.executable, "-m", "pip", "install"] + deps, check=True)


async def ingest_all(docs_urls: list[str]) -> list:
    """Classify URLs and call appropriate ingestion function."""
    all_pages = []
    for url in docs_urls:
        if "github.com" in url and not url.endswith((".json", ".yaml", ".yml")):
            pages = await fetch_github_content(url)
        elif any(kw in url.lower() for kw in ["swagger", "openapi", ".json", ".yaml"]):
            pages = await parse_swagger_spec(url)
        else:
            pages = await crawl_html_site(url)
        all_pages.extend(pages)
    return all_pages


def report(skill_dir, pages, registration_results):
    """Print summary of what was created."""
    success = sum(1 for p in pages if not p.error)
    failed = sum(1 for p in pages if p.error)
    print(f"\nSkill created: {skill_dir}")
    print(f"Pages ingested: {success} successful, {failed} failed")
    for result in registration_results:
        print(result)
    if failed:
        print("\nFailed pages:")
        for p in pages:
            if p.error:
                print(f"  - {p.source_url}: {p.error}")
```

#### 7b. Full ingestion function implementations

The script includes the complete implementations of:
- `crawl_html_site()` (Phase 2a)
- `parse_swagger_spec()` (Phase 2b)
- `fetch_github_content()` (Phase 2c)
- `write_static_files()` (Phase 3a)
- `write_mcp_server()` (writes `server.py` and `requirements.txt` from Phase 4)
- `register_mcp_server()` (Phase 5)

All functions are defined in this single script file for portability — no external module imports needed beyond the pip dependencies.

### Success Criteria
- Running `python build_mcp_server.py --library-name httpx --docs-urls "https://www.python-httpx.org/"` produces a complete skill directory
- All files are present and correctly formatted
- MCP server starts and responds to queries
- IDE registration succeeds or fallback instructions are printed
- Failed pages are reported to the user

### Checkpoint
Full end-to-end test: invoke the builder skill with a real library. Verify all outputs. Run the test matrix from the Success Metrics table at the top of this document.

---

## Dependencies

| Package | Purpose | Min Version |
|---------|---------|-------------|
| `fastmcp` | MCP server framework | 2.0.0 |
| `httpx` | Async HTTP client | 0.27.0 |
| `beautifulsoup4` | HTML parsing | 4.12.0 |
| `markdownify` | HTML → Markdown conversion | 0.13.0 |
| `rank-bm25` | BM25 search index | 0.2.2 |
| `pyyaml` | YAML parsing (Swagger specs) | 6.0 |

## Builder Skill File Tree

```
~/.claude/skills/API-documentation-builder/
├── SKILL.md                  # Builder skill instructions (Phase 1)
├── reference-template.md     # Template for generated reference.md (Phase 3b)
├── examples-template.md      # Template for generated examples.md (Phase 3c)
└── scripts/
    └── build_mcp_server.py   # Orchestration script (Phase 7)
```
