#!/usr/bin/env python3
"""
Build and configure MCP documentation server for a library skill.
Auto-executed by the API-documentation-builder skill.

Usage:
    python build_mcp_server.py \
        --library-name <name> \
        --docs-urls <url1> <url2> ... \
        [--languages python javascript] \
        [--output-dir ~/.claude/skills] \
        [--github-token <token>]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Optional, Any

# Import shared ingestion helpers
from _ingestion_helpers import (
    IngestedPage, _get_github_token, classify_url, crawl_html_site,
    parse_swagger_spec, fetch_github_content, _unavailable_block
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Static file writer
# ---------------------------------------------------------------------------

def write_static_files(
    pages: list[IngestedPage],
    output_dir: Path,
    library_name: str,
    languages: list[str],
) -> None:
    """Generate reference.md and examples.md from ingested pages."""
    reference_pages = [p for p in pages if p.content_type in ("reference", "overview")]
    example_pages = [p for p in pages if p.content_type == "example"]

    ref_lines: list[str] = []
    ref_lines.append(f"# {library_name} API Reference\n")
    ref_lines.append(
        "> Auto-generated from library documentation sources. "
        "Each section includes a citation linking to the original source.\n"
        "> For live documentation, use the MCP server's `query_docs` tool.\n"
        "> Sections marked \"Unavailable\" could not be fetched — "
        "see the linked URL for manual review.\n"
    )

    for page in reference_pages:
        if page.content_type == "overview":
            if page.error:
                ref_lines.append(_unavailable_block(page))
            else:
                ref_lines.append(f"## Overview\n\n{page.content_markdown}\n")
                ref_lines.append(f"*Source: [{page.source_url}]({page.source_url})*\n")
            ref_lines.append("---\n")

    for page in reference_pages:
        if page.content_type == "reference":
            if page.error:
                ref_lines.append(_unavailable_block(page))
            else:
                ref_lines.append(f"## {page.title}\n\n{page.content_markdown}\n")
                ref_lines.append(f"*Source: [{page.source_url}]({page.source_url})*\n")
            ref_lines.append("---\n")

    ref_lines.append(f"\nFor usage examples, see [examples.md](examples.md).\n")
    try:
        (output_dir / "reference.md").write_text("\n".join(ref_lines), encoding="utf-8")
    except Exception as e:
        log.error(f"Failed to write reference.md: {e}")
        raise

    ex_lines: list[str] = []
    ex_lines.append(f"# {library_name} Usage Examples\n")
    ex_lines.append(
        "> Auto-generated from library documentation and source code.\n"
        "> Each example includes a citation to its original source.\n"
        f"> Supported languages: {', '.join(languages)}\n"
    )

    if not example_pages:
        ex_lines.append("\n*No example pages were found during ingestion.*\n")
    else:
        for page in example_pages:
            if page.error:
                ex_lines.append(_unavailable_block(page))
            else:
                ex_lines.append(f"## {page.title}\n\n{page.content_markdown}\n")
                ex_lines.append(f"*Source: [{page.source_url}]({page.source_url})*\n")
            ex_lines.append("---\n")

    ex_lines.append(f"\nFor API details, see [reference.md](reference.md).\n")
    try:
        (output_dir / "examples.md").write_text("\n".join(ex_lines), encoding="utf-8")
    except Exception as e:
        log.error(f"Failed to write examples.md: {e}")
        raise
    
    log.info("Wrote reference.md (%d sections) and examples.md (%d sections)", len(reference_pages), len(example_pages))


# ---------------------------------------------------------------------------
# Generated target skill SKILL.md writer
# ---------------------------------------------------------------------------

def write_target_skill_md(
    output_dir: Path,
    library_name: str,
    languages: list[str],
    docs_urls: list[str],
) -> None:
    urls_list = "\n".join(f"  - {url}" for url in docs_urls)
    content = textwrap.dedent(f"""\
    ---
    name: {library_name}-documentation
    description: >
      Documentation skill for {library_name}. Provides API reference, code examples,
      and live documentation lookup via MCP server. Supports: {", ".join(languages)}.
    globs:
    alwaysApply: false
    ---

    # {library_name} Documentation Skill

    ## Documentation Sources
    {urls_list}

    ## How to Use This Skill

    ### Live Documentation Lookup (Preferred)
    1. Call the MCP server's `query_docs(query)` tool with your question.
    2. The server returns relevant documentation snippets with citations.
    3. Use the returned content to answer the user immediately.

    ### Background Update (Claude Code Only)
    After answering the user:
    1. If running in Claude Code (CLI or VS Code extension), spawn a background agent
       (`Agent` tool with `run_in_background: true`) with the following prompt:

       "Compare the fresh documentation content just retrieved against the local
       `reference.md` and `examples.md` in `{output_dir}`.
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
    """)
    try:
        (output_dir / "SKILL.md").write_text(content, encoding="utf-8")
    except Exception as e:
        log.error(f"Failed to write SKILL.md: {e}")
        raise
    log.info("Wrote target skill SKILL.md")


# ---------------------------------------------------------------------------
# MCP server generator
# ---------------------------------------------------------------------------

def write_mcp_server(
    output_dir: Path,
    library_name: str,
    docs_urls: list[str],
    languages: list[str],
) -> None:
    """Generate the FastMCP server files."""
    mcp_dir = output_dir / "mcp-server"
    mcp_dir.mkdir(parents=True, exist_ok=True)

    # requirements.txt
    requirements_content = (
        "fastmcp>=2.0.0\n"
        "httpx>=0.27.0\n"
        "beautifulsoup4>=4.12.0\n"
        "markdownify>=0.13.0\n"
        "rank-bm25>=0.2.2\n"
        "pyyaml>=6.0\n"
    )
    try:
        (mcp_dir / "requirements.txt").write_text(requirements_content, encoding="utf-8")
    except Exception as e:
        log.error(f"Failed to write mcp-server/requirements.txt: {e}")
        raise

    # server.py
    # The generated server.py will import directly from _ingestion_helpers.py
    # For this to work, we need to ensure _ingestion_helpers.py is copied or accessible.
    # We'll copy it to the mcp-server directory for self-containment.
    try:
        helpers_source = Path(__file__).parent / "_ingestion_helpers.py"
        helpers_target = mcp_dir / "_ingestion_helpers.py"
        helpers_target.write_text(helpers_source.read_text(), encoding="utf-8")
    except Exception as e:
        log.error(f"Failed to copy _ingestion_helpers.py: {e}")
        raise

    server_code = textwrap.dedent(f'''\
    #!/usr/bin/env python3
    """
    MCP documentation server for {library_name}.
    Provides live documentation queries via BM25 index.
    Auto-generated by API-documentation-builder.
    """

    from __future__ import annotations

    import asyncio
    import json
    import logging
    import time
    from typing import Optional

    from fastmcp import FastMCP
    from fastmcp.server.lifespan import lifespan
    from rank_bm25 import BM25Okapi

    # Import shared ingestion helpers from local file
    from _ingestion_helpers import (
        IngestedPage, _get_github_token, classify_url, crawl_html_site,
        parse_swagger_spec, fetch_github_content
    )

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    log = logging.getLogger(__name__)

    CONFIG = {{
        "library_name": {json.dumps(library_name)},
        "doc_urls": {json.dumps(docs_urls)},
        "languages": {json.dumps(languages)},
        "skill_dir": {json.dumps(str(output_dir))},
    }}

    _bm25_index: Optional[BM25Okapi] = None
    _documents: list[dict] = []
    _tokenized_corpus: list[list[str]] = []
    _cache: dict[str, tuple[float, list]] = {{}}
    CACHE_TTL = 300  # seconds

    mcp = FastMCP("{library_name}-docs")


    async def _ingest_all_sources() -> list[IngestedPage]:
        all_pages: list[IngestedPage] = []

        async def ingest_single(url: str) -> list[IngestedPage]:
            url_type = classify_url(url)
            log.info("Ingesting %s (type: %s) for MCP index", url, url_type)
            try:
                if url_type == "github":
                    github_token = _get_github_token()
                    return await fetch_github_content(url, github_token)
                elif url_type == "swagger":
                    return await parse_swagger_spec(url)
                else:
                    return await crawl_html_site(url)
            except Exception as exc:
                log.error("Unexpected error ingesting %s for MCP: %s", url, exc)
                return [IngestedPage(
                    source_url=url, source_type=url_type, title=f"Unavailable: {{url}}",
                    content_markdown="", content_type="reference", error=f"Unexpected error: {{exc}}",
                )]

        tasks = [ingest_single(url) for url in CONFIG["doc_urls"]]
        results = await asyncio.gather(*tasks)

        for pages in results:
            all_pages.extend(pages)

        return all_pages


    def _build_index(pages: list[IngestedPage]) -> None:
        global _bm25_index, _documents, _tokenized_corpus
        _documents = []
        for page in pages:
            if not page.error and page.content_markdown.strip():
                _documents.append({{
                    "content": page.content_markdown,
                    "source_url": page.source_url,
                    "title": page.title,
                }})
        _tokenized_corpus = [doc["content"].lower().split() for doc in _documents]
        if _tokenized_corpus:
            _bm25_index = BM25Okapi(_tokenized_corpus)
            log.info("Built BM25 index with %d documents", len(_documents))
        else:
            _bm25_index = None
            log.warning("No documents to index for %s", CONFIG["library_name"])


    @mcp.lifespan
    async def lifespan():
        log.info("Starting %s documentation server...", CONFIG["library_name"])
        pages = await _ingest_all_sources()
        _build_index(pages)
        log.info("Server ready. Indexed %d documents.", len(_documents))
        yield  # This yields control back to the server


    @mcp.tool()
    async def query_docs(query: str) -> list[dict]:
        """Search {library_name} documentation. Returns relevant sections with citations."""
        cache_key = query.lower().strip()
        if cache_key in _cache:
            ts, results = _cache[cache_key]
            if time.time() - ts < CACHE_TTL:
                return results

        if _bm25_index is None:
            log.warning("Query received but BM25 index is not built.")
            return [{{"error": "Index not built. Server may still be starting up or had no content to index."}}]

        tokenized_query = query.lower().split()
        scores = _bm25_index.get_scores(tokenized_query)

        scored_docs = [(score, doc) for score, doc in zip(scores, _documents) if score > 0]
        scored_docs.sort(key=lambda x: x[0], reverse=True)
        top_results = scored_docs[:5] # Limit to top 5 results

        results = []
        for score, doc in top_results:
            results.append({{
                "content": doc["content"], # No truncation
                "source_url": doc["source_url"],
                "title": doc["title"],
                "citation": f"[{{doc['title']}}]({{doc['source_url']}})",
                "relevance_score": round(score, 3),
            }})

        _cache[cache_key] = (time.time(), results)
        return results


    @mcp.tool()
    async def refresh_index() -> dict:
        """Re-ingest documentation sources and rebuild the BM25 index."""
        global _cache
        log.info("Initiating index refresh for %s", CONFIG["library_name"])
        try:
            pages = await _ingest_all_sources()
            _build_index(pages)
            _cache = {{}} # Clear cache after refresh
            return {{"status": "ok", "documents_indexed": len(_documents)}}
        except Exception as e:
            log.error("Error refreshing index for %s: %s", CONFIG["library_name"], e)
            return {{"status": "error", "message": str(e)}}


    if __name__ == "__main__":
        mcp.run()
    ''')

    try:
        (mcp_dir / "server.py").write_text(server_code, encoding="utf-8")
    except Exception as e:
        log.error(f"Failed to write mcp-server/server.py: {e}")
        raise
    log.info("Wrote MCP server to %s", mcp_dir / "server.py")


# ---------------------------------------------------------------------------
# IDE auto-registration
# ---------------------------------------------------------------------------

def register_mcp_server(library_name: str, server_path: Path, github_token: Optional[str] = None) -> list[str]:
    registered = False
    results: list[str] = []
    server_str = str(server_path.resolve())

    env_vars = {}
    if github_token:
        env_vars["GITHUB_TOKEN"] = github_token
    elif os.environ.get("GITHUB_TOKEN"):
        env_vars["GITHUB_TOKEN"] = os.environ.get("GITHUB_TOKEN")

    entry: dict[str, Any] = {
        "command": "python",
        "args": [server_str],
    }
    if env_vars:
        entry["env"] = env_vars

    # Determine common config locations, prioritizing project-specific first
    config_locations = [
        (Path.cwd() / ".cursor" / "mcp.json", "Cursor (project)"),
        (Path.home() / ".cursor" / "mcp.json", "Cursor (user)"),
        (Path.home() / ".claude" / "settings.json", "Claude Code (user)"),
        (Path.cwd() / ".vscode" / "settings.json", "VS Code (project)"),
    ]

    # For Cursor, also check if app is installed to suggest ~/.cursor/mcp.json
    if sys.platform == "darwin" and Path("/Applications/Cursor.app").exists():
        log.info("Cursor app detected.")
    elif sys.platform == "win32" and (Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "cursor").exists():
        log.info("Cursor app detected.")
    # If Cursor is detected, ensure its user config path is considered valid for writing


    for config_path, name in config_locations:
        if config_path.parent.exists() or name.startswith("Cursor"):
            try:
                config_path.parent.mkdir(parents=True, exist_ok=True)
                config_content = config_path.read_text(encoding="utf-8") if config_path.exists() else "{}"
                config = json.loads(config_content)
                mcp_key_root = "mcp.servers" if "VS Code" in name else "mcpServers"
                config.setdefault(mcp_key_root, {})
                config[mcp_key_root][f"{library_name}-docs"] = entry
                config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
                results.append(f"Registered in {name}: {config_path}")
                registered = True
            except Exception as exc:
                results.append(f"Failed to register in {name} ({config_path}): {exc}")

    if not registered:
        env_str = f', "env": {json.dumps(env_vars)}' if env_vars else ''
        results.append(
            f"\nNo IDE configuration detected. To manually register the MCP server:\n\n"
            f"1. Cursor — add to ~/.cursor/mcp.json or .cursor/mcp.json (project-level):\n"
            f'   {{"mcpServers": {{"{library_name}-docs": {{"command": "python", "args": ["{server_str}"]{env_str}}}}}}}\n\n'
            f"2. Claude Code — add to ~/.claude/settings.json:\n"
            f'   {{"mcpServers": {{"{library_name}-docs": {{"command": "python", "args": ["{server_str}"]{env_str}}}}}}}\n\n'
            f"3. VS Code — add to .vscode/settings.json (project-level):\n"
            f'   {{"mcp.servers": {{"{library_name}-docs": {{"command": "python", "args": ["{server_str}"]{env_str}}}}}}}\n'
        )

    return results


# ---------------------------------------------------------------------------
# Dependency installer
# ---------------------------------------------------------------------------

def install_dependencies() -> None:
    deps = [
        "fastmcp>=2.0.0", "httpx>=0.27.0", "beautifulsoup4>=4.12.0",
        "markdownify>=0.13.0", "rank-bm25>=0.2.2", "pyyaml>=6.0",
    ]
    try:
        # Prefer uv, but allow pip
        uv_result = subprocess.run(
            ["uv", "pip", "install", "--quiet"] + deps,
            check=True, capture_output=True,
            text=True  # Capture as text
        )
        log.info("Dependencies installed via uv")
        if uv_result.stderr: # Log stderr even on success, if any warnings
            log.warning("uv stderr: %s", uv_result.stderr.strip())
    except (FileNotFoundError, subprocess.CalledProcessError) as uv_exc:
        log.warning("uv not found or failed (%s), falling back to pip...", uv_exc)
        try:
            pip_result = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--quiet"] + deps,
                check=True, capture_output=True,
                text=True # Capture as text
            )
            log.info("Dependencies installed via pip")
            if pip_result.stderr: # Log stderr even on success, if any warnings
                log.warning("pip stderr: %s", pip_result.stderr.strip())
        except subprocess.CalledProcessError as pip_exc:
            log.error("Failed to install dependencies with pip: %s", pip_exc)
            log.error("pip stdout: %s", pip_exc.stdout.strip())
            log.error("pip stderr: %s", pip_exc.stderr.strip())
            raise
        except Exception as exc:
            log.error("Unexpected error during pip install: %s", exc)
            raise


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------

async def ingest_all(docs_urls: list[str], github_token: Optional[str]) -> list[IngestedPage]:
    all_pages: list[IngestedPage] = []

    async def ingest_single(url: str) -> list[IngestedPage]:
        url_type = classify_url(url)
        log.info("Ingesting %s (type: %s)", url, url_type)
        try:
            if url_type == "github":
                return await fetch_github_content(url, github_token)
            elif url_type == "swagger":
                return await parse_swagger_spec(url)
            else:
                return await crawl_html_site(url)
        except Exception as exc:
            log.error("Unexpected error ingesting %s: %s", url, exc)
            return [IngestedPage(
                source_url=url, source_type=url_type, title=f"Unavailable: {url}",
                content_markdown="", content_type="reference", error=f"Unexpected error: {exc}",
            )]

    tasks = [ingest_single(url) for url in docs_urls]
    results = await asyncio.gather(*tasks)

    for pages in results:
        all_pages.extend(pages)

    return all_pages


def report(skill_dir: Path, pages: list[IngestedPage], registration_results: list[str]) -> None:
    success = sum(1 for p in pages if not p.error)
    failed = sum(1 for p in pages if p.error)
    print(f"\n{'='*60}\nSkill created: {skill_dir}\nPages ingested: {success} successful, {failed} failed\n\nFiles created:")
    for f in sorted(skill_dir.rglob("*")):
        if f.is_file(): print(f"  {f.relative_to(skill_dir)}")
    print(f"\nIDE registration:")
    for result in registration_results: print(f"  {result}")
    if failed:
        print(f"\nFailed pages:")
        for p in pages:
            if p.error: print(f"  - {p.source_url}: {p.error}")
    print(f"{'='*60}\n")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build documentation skill with MCP server.")
    parser.add_argument("--library-name", required=True, help="Library identifier.")
    parser.add_argument("--docs-urls", nargs="+", required=True, help="Documentation URLs.")
    parser.add_argument("--languages", nargs="+", default=["python"], help="Supported languages.")
    parser.add_argument("--output-dir", default=str(Path.home() / ".claude" / "skills"), help="Base directory.")
    parser.add_argument("--github-token", help="GitHub token for API rate limit. If not provided, will try GITHUB_TOKEN env var or ~/.config/github_token.")
    return parser.parse_args()


def main():
    args = parse_args()

    if not re.match(r"^[a-z0-9][a-z0-9-]*$", args.library_name):
        log.error("Invalid library name '%s'.", args.library_name)
        sys.exit(1)

    skill_dir = Path(args.output_dir) / f"{args.library_name}-documentation"
    skill_dir.mkdir(parents=True, exist_ok=True)

    github_token = _get_github_token(args.github_token)

    if github_token:
        os.environ["GITHUB_TOKEN"] = github_token  # Ensure it's in env for the generated server

    log.info("Building documentation skill for '%s' at %s", args.library_name, skill_dir)
    log.info("Installing dependencies...")
    install_dependencies()

    log.info("Ingesting documentation from %d source(s)...", len(args.docs_urls))
    pages = asyncio.run(ingest_all(args.docs_urls, github_token))

    log.info("Generating static documentation files...")
    write_static_files(pages, skill_dir, args.library_name, args.languages)

    log.info("Generating target skill SKILL.md...")
    write_target_skill_md(skill_dir, args.library_name, args.languages, args.docs_urls)

    log.info("Generating MCP server...")
    write_mcp_server(skill_dir, args.library_name, args.docs_urls, args.languages)

    log.info("Registering MCP server with IDE...")
    server_path = skill_dir / "mcp-server" / "server.py"
    registration_results = register_mcp_server(args.library_name, server_path, github_token)

    report(skill_dir, pages, registration_results)

if __name__ == "__main__":
    main()
