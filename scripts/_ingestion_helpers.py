from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Any
from urllib.parse import urljoin, urlparse

import httpx
import yaml
from bs4 import BeautifulSoup
from markdownify import markdownify

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class IngestedPage:
    """Common return format for all ingestion functions."""
    source_url: str
    source_type: str          # "html" | "swagger" | "github"
    title: str
    content_markdown: str
    content_type: str         # "reference" | "example" | "overview"
    error: Optional[str] = None


def _unavailable_block(page: IngestedPage) -> str:
    """Generate markdown for an unavailable page."""
    return f"## {page.title}\n\n> *Content unavailable: {page.error}*\n"



# ---------------------------------------------------------------------------
# GitHub Token Handling
# ---------------------------------------------------------------------------

def _get_github_token(github_token_arg: Optional[str] = None) -> Optional[str]:
    """Get GitHub token from arg, env, or config file."""
    if github_token_arg:
        return github_token_arg

    token = os.environ.get("GITHUB_TOKEN")
    if token:
        return token

    token_file = Path.home() / ".config" / "github_token"
    if token_file.exists():
        try:
            return token_file.read_text(encoding="utf-8").strip() or None
        except Exception as e:
            log.warning("Could not read GitHub token from %s: %s", token_file, e)

    return None


# ---------------------------------------------------------------------------
# HTML site crawler
# ---------------------------------------------------------------------------

_SKIP_LINK_PATTERNS = re.compile(
    r"(login|signup|sign-up|sign-in|signin|pricing|blog|privacy|terms|"
    r"twitter\.com|linkedin\.com|facebook\.com|youtube\.com|"
    r"mailto:|javascript:|#$)",
    re.IGNORECASE,
)

_DOC_TITLE_KEYWORDS = re.compile(
    r"(documentation|api reference|guide|tutorial|getting started|"
    r"quickstart|overview|reference|handbook|manual)",
    re.IGNORECASE,
)


async def crawl_html_site(
    entry_url: str,
    max_depth: int = 3,
    max_pages: int = 30,
) -> list[IngestedPage]:
    """Breadth-first crawl of a documentation site, same-domain only."""
    pages: list[IngestedPage] = []
    base_domain = urlparse(entry_url).netloc
    visited: set[str] = {entry_url}
    
    # We'll process by levels (depths) to correctly implement BFS with concurrency
    current_level = [entry_url]
    semaphore = asyncio.Semaphore(5)

    async def _fetch_and_parse(client: httpx.AsyncClient, url: str) -> tuple[Optional[IngestedPage], list[str]]:
        html = None
        # 1. Fetch holding semaphore
        async with semaphore:
            try:
                resp = await client.get(url, timeout=10, follow_redirects=True)
                resp.raise_for_status()
                html = resp.text
            except Exception as exc:
                log.warning("Failed to fetch %s: %s", url, exc)
                return IngestedPage(
                    source_url=url, source_type="html", title=f"Unavailable: {url}",
                    content_markdown="", content_type="reference", error=f"Failed to fetch: {exc}",
                ), []

        # 2. Parse OUTSIDE semaphore (CPU bound)
        try:
            soup = BeautifulSoup(html, "html.parser")
            title_tag = soup.find("title")
            title = title_tag.get_text(strip=True) if title_tag else url

            for tag in soup.find_all(["script", "style", "footer", "header"]):
                tag.decompose()

            main_content = soup.find("main") or soup.find("article") or soup.find("div", role="main") or soup
            md = markdownify(str(main_content), heading_style="ATX", strip=["img"])
            md = re.sub(r"\n{3,}", "\n\n", md).strip()

            content_type = _classify_page(url, md)
            if url == entry_url:
                content_type = "overview"
                
            page = IngestedPage(
                source_url=url, source_type="html", title=title,
                content_markdown=md, content_type=content_type,
            )

            # Discover child links
            links = []
            nav_elements = soup.find_all(["nav", "aside"]) + soup.find_all("div", role="navigation")
            containers = nav_elements if nav_elements else [soup]
            for container in containers:
                for anchor in container.find_all("a", href=True):
                    href = anchor["href"]
                    if _SKIP_LINK_PATTERNS.search(href):
                        continue
                    abs_url = urljoin(url, href).split("#")[0].split("?")[0]
                    if urlparse(abs_url).netloc == base_domain:
                        links.append(abs_url)
                        
            return page, links
            
        except Exception as exc:
            log.warning("Failed to parse HTML from %s: %s", url, exc)
            return IngestedPage(
                source_url=url, source_type="html", title=f"Unavailable: {url}",
                content_markdown="", content_type="reference", error=f"Failed to parse HTML: {exc}",
            ), []

    async with httpx.AsyncClient() as client:
        depth = 0
        while current_level and depth <= max_depth and len(pages) < max_pages:
            # Take only what we have quota for
            quota = max_pages - len(pages)
            to_fetch = current_level[:quota]
            
            tasks = [_fetch_and_parse(client, url) for url in to_fetch]
            results = await asyncio.gather(*tasks)
            
            next_level_urls = []
            for page, links in results:
                if page:
                    pages.append(page)
                for link in links:
                    if link not in visited:
                        visited.add(link)
                        next_level_urls.append(link)
                        
            current_level = next_level_urls
            depth += 1

    return pages


def _classify_page(url: str, markdown: str) -> str:
    """Classify a page as reference or example based on heuristics."""
    url_lower = url.lower()
    if any(kw in url_lower for kw in ("/example", "/tutorial", "/guide", "/quickstart")):
        return "example"
    if markdown.count("```") >= 4:
        return "example"
    return "reference"


# ---------------------------------------------------------------------------
# Swagger / OpenAPI spec parser
# ---------------------------------------------------------------------------

async def parse_swagger_spec(spec_url: str) -> list[IngestedPage]:
    """Parse a Swagger/OpenAPI spec URL into structured IngestedPages."""
    pages: list[IngestedPage] = []
    
    async with httpx.AsyncClient() as client:
        try:
            resp = await client.get(spec_url, timeout=15, follow_redirects=True)
            resp.raise_for_status()
            raw_spec_content = resp.text
        except Exception as exc:
            return [IngestedPage(
                source_url=spec_url, source_type="swagger", title=f"Unavailable: {spec_url}",
                content_markdown="", content_type="reference", error=f"Failed to fetch spec: {exc}",
            )]

        if raw_spec_content.strip().startswith("<!") or raw_spec_content.strip().startswith("<html"):
            soup = BeautifulSoup(raw_spec_content, "html.parser")
            for script in soup.find_all("script"):
                text = script.get_text()
                match = re.search(r'url\s*[:=]\s*["\']([^"\']+\.(?:json|yaml|yml))["\']', text)
                if match:
                    extracted = urljoin(spec_url, match.group(1))
                    try:
                        resp = await client.get(extracted, timeout=15, follow_redirects=True)
                        resp.raise_for_status()
                        raw_spec_content = resp.text
                        spec_url = extracted
                    except Exception as exc:
                        return [IngestedPage(
                            source_url=spec_url, source_type="swagger", title=f"Unavailable: {spec_url}",
                            content_markdown="", content_type="reference", error=f"Failed to fetch extracted URL: {exc}",
                        )]
                    break
            else:
                return [IngestedPage(
                    source_url=spec_url, source_type="swagger", title=f"Unavailable: {spec_url}",
                    content_markdown="", content_type="reference", error="Response HTML, no spec URL found.",
                )]

    try:
        if spec_url.endswith((".yaml", ".yml")):
            spec = yaml.safe_load(raw_spec_content)
        else:
            try:
                spec = json.loads(raw_spec_content)
            except json.JSONDecodeError:
                spec = yaml.safe_load(raw_spec_content)
    except Exception as exc:
        return [IngestedPage(
            source_url=spec_url, source_type="swagger", title=f"Unavailable: {spec_url}",
            content_markdown="", content_type="reference", error=f"Failed to parse spec: {exc}",
        )]

    info = spec.get("info", {})
    overview_md = f"# {info.get('title', 'API')}\n\n**Version:** {info.get('version', 'unknown')}\n\n{info.get('description', '')}\n"
    pages.append(IngestedPage(
        source_url=spec_url, source_type="swagger", title=info.get("title", "API Overview"),
        content_markdown=overview_md, content_type="overview",
    ))

    paths = spec.get("paths", {})
    for path, methods in paths.items():
        for method, details in methods.items():
            if method.startswith("x-") or method == "parameters":
                continue
            try:
                md = _format_endpoint(path, method.upper(), details, spec)
                pages.append(IngestedPage(
                    source_url=spec_url, source_type="swagger", title=f"{method.upper()} {path}",
                    content_markdown=md, content_type="reference",
                ))
            except Exception as exc:
                pages.append(IngestedPage(
                    source_url=spec_url, source_type="swagger", title=f"Unavailable: {method.upper()} {path}",
                    content_markdown="", content_type="reference", error=f"Failed to parse endpoint: {exc}",
                ))

    schemas = spec.get("components", {}).get("schemas", {}) or spec.get("definitions", {})
    for name, schema in schemas.items():
        try:
            md = _format_schema(name, schema)
            pages.append(IngestedPage(
                source_url=spec_url, source_type="swagger", title=f"Schema: {name}",
                content_markdown=md, content_type="reference",
            ))
        except Exception as exc:
            pages.append(IngestedPage(
                source_url=spec_url, source_type="swagger", title=f"Unavailable: Schema {name}",
                content_markdown="", content_type="reference", error=f"Failed to parse schema: {exc}",
            ))

    return pages


def _format_endpoint(path: str, method: str, details: dict, spec: dict) -> str:
    md = f"### {details.get('summary', f'{method} {path}')}\n`{method} {path}`\n\n**Description:** {details.get('description', 'No description.')}\n\n"

    params = details.get("parameters", [])
    if params:
        md += "**Parameters:**\n\n| Name | In | Type | Required | Description |\n|------|-----|------|----------|-------------|\n"
        for p in params:
            p_type = p.get("schema", {}).get("type", p.get("type", "string"))
            md += f"| `{p.get('name', '?')}` | {p.get('in', '?')} | `{p_type}` | {p.get('required', False)} | {p.get('description', '')} |\n"
        md += "\n"

    req_body = details.get("requestBody", {})
    if req_body:
        md += "**Request Body:**\n\n"
        for media_type, media_details in req_body.get("content", {}).items():
            schema = media_details.get("schema", {})
            md += f"Content-Type: `{media_type}`\n\n```json\n{json.dumps(_resolve_schema(schema, spec), indent=2)}\n```\n\n"

    responses = details.get("responses", {})
    if responses:
        md += "**Responses:**\n\n"
        for status, resp in responses.items():
            md += f"- **{status}**: {resp.get('description', '')}\n"
            for media_type, media_details in resp.get("content", {}).items():
                schema = media_details.get("schema", {})
                md += f"\n  ```json\n  {json.dumps(_resolve_schema(schema, spec), indent=2)}\n  ```\n"

    return md


def _format_schema(name: str, schema: dict) -> str:
    md = f"### {name}\n\n{schema.get('description', '')}\n\n"
    props = schema.get("properties", {})
    required_fields = schema.get("required", [])
    if props:
        md += "| Field | Type | Required | Description |\n|-------|------|----------|-------------|\n"
        for fname, fdetails in props.items():
            f_type = fdetails.get("type", "object")
            f_desc = fdetails.get("description", "")
            is_req = "yes" if fname in required_fields else "no"
            md += f"| `{fname}` | `{f_type}` | {is_req} | {f_desc} |\n"
    return md


def _resolve_schema(schema: dict, spec: dict, depth: int = 0) -> Any:
    if depth > 3:
        return {"...": "max depth reached"}
    ref = schema.get("$ref")
    if ref:
        parts = ref.lstrip("#/").split("/")
        resolved = spec
        for part in parts:
            if isinstance(resolved, dict):
                resolved = resolved.get(part, {})
            else:
                return {"...": f"Invalid schema path: {ref}"}
        return _resolve_schema(resolved, spec, depth + 1)
    if schema.get("type") == "array":
        return [_resolve_schema(schema.get("items", {}), spec, depth + 1)]
    if schema.get("properties"):
        return {k: _resolve_schema(v, spec, depth + 1) for k, v in schema["properties"].items()}
    return schema.get("type", "object")


# ---------------------------------------------------------------------------
# GitHub content fetcher
# ---------------------------------------------------------------------------

_GITHUB_IGNORE_DIRS = {
    "tests", "test", "testing", "__tests__", "spec",
    "lint", "format", ".github", ".vscode", ".devcontainer",
    ".git", ".cursor", ".claude", ".idea",
    "scripts", "ci", "cd", "hooks",
    "build", "dist", "node_modules", "venv", "__pycache__",
    ".tox", ".mypy_cache", ".pytest_cache", "coverage",
    "vendor", "third_party", ".devops",
}

_GITHUB_IGNORE_FILES = {
    ".editorconfig", ".prettierrc", ".prettierignore",
    "Makefile", "Dockerfile", ".dockerignore",
    ".gitignore", ".gitattributes",
    ".travis.yml", "tox.ini", ".flake8",
    "CODEOWNERS", "LICENSE", "LICENSE.md",
}

_GITHUB_IGNORE_EXTENSIONS = {
    ".lock", ".env", ".cfg", ".ini", ".toml",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico",
    ".woff", ".woff2", ".ttf", ".eot",
}

_DOC_EXTENSIONS = {".md", ".rst", ".txt"}
_SOURCE_EXTENSIONS = {".py", ".js", ".ts", ".go", ".rs", ".java", ".rb", ".kt", ".c", ".cpp", ".h", ".hpp"}
_GITHUB_INCLUDE_DIRS = {"src", "lib", "docs", "doc", "documentation", "examples", "example", "samples", "sample"}


async def fetch_github_content(repo_url: str, github_token: Optional[str] = None) -> list[IngestedPage]:
    """Fetch library footprint from a GitHub repository."""
    pages: list[IngestedPage] = []
    parsed = urlparse(repo_url)
    path_parts = parsed.path.strip("/").split("/")
    if len(path_parts) < 2:
        return [IngestedPage(
            source_url=repo_url, source_type="github", title=f"Unavailable: {repo_url}",
            content_markdown="", content_type="reference", error="Could not parse owner/repo from GitHub URL.",
        )]

    owner, repo = path_parts[0], path_parts[1]
    api_base = f"https://api.github.com/repos/{owner}/{repo}"
    semaphore = asyncio.Semaphore(5)

    headers = {}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    async with httpx.AsyncClient(headers=headers) as client:
        try:
            meta_resp = await client.get(api_base, timeout=10)
            meta_resp.raise_for_status()
            default_branch = meta_resp.json().get("default_branch", "main")
        except Exception as exc:
            return [IngestedPage(
                source_url=repo_url, source_type="github", title=f"Unavailable: {repo_url}",
                content_markdown="", content_type="overview", error=f"Failed to fetch repo metadata: {exc}",
            )]

        try:
            tree_resp = await client.get(f"{api_base}/git/trees/{default_branch}?recursive=1", timeout=15)
            tree_resp.raise_for_status()
            tree = tree_resp.json().get("tree", [])
        except Exception as exc:
            return [IngestedPage(
                source_url=repo_url, source_type="github", title=f"Unavailable: {repo_url}",
                content_markdown="", content_type="reference", error=f"Failed to fetch tree: {exc}",
            )]

        relevant_files = _filter_github_tree(tree, repo)
        
        async def _fetch_file(file_path: str) -> Optional[IngestedPage]:
            raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{default_branch}/{file_path}"
            async with semaphore:
                try:
                    resp = await client.get(raw_url, timeout=10)
                    resp.raise_for_status()
                    content = resp.text
                except Exception as exc:
                    return IngestedPage(
                        source_url=raw_url, source_type="github", title=f"Unavailable: {file_path}",
                        content_markdown="", content_type="reference", error=f"Failed to fetch: {exc}",
                    )

            ext = Path(file_path).suffix.lower()
            page_url = f"https://github.com/{owner}/{repo}/blob/{default_branch}/{file_path}"

            if ext in _DOC_EXTENSIONS:
                content_type = "example" if "example" in file_path.lower() else "reference"
                if file_path.lower() in ("readme.md", "readme.rst"):
                    content_type = "overview"
                return IngestedPage(
                    source_url=page_url, source_type="github", title=file_path,
                    content_markdown=content, content_type=content_type,
                )
            elif ext in _SOURCE_EXTENSIONS:
                extracted = _extract_api_surface(content, ext, file_path)
                if extracted.strip():
                    return IngestedPage(
                        source_url=page_url, source_type="github", title=f"API: {file_path}",
                        content_markdown=extracted, content_type="reference",
                    )
            return None

        tasks = [_fetch_file(fp) for fp in relevant_files]
        results = await asyncio.gather(*tasks)
        pages.extend([r for r in results if r])

    return pages


def _filter_github_tree(tree: list[dict], repo_name: str) -> list[str]:
    relevant: list[str] = []
    repo_name_normalized = repo_name.lower().replace("-", "_")

    for item in tree:
        if item.get("type") != "blob":
            continue
        path = item["path"]
        parts = Path(path).parts

        if any(part.lower() in _GITHUB_IGNORE_DIRS for part in parts[:-1]):
            continue

        filename = parts[-1]
        if filename in _GITHUB_IGNORE_FILES:
            continue

        ext = Path(filename).suffix.lower()
        if ext in _GITHUB_IGNORE_EXTENSIONS:
            continue

        if any(part.lower() in (".github", ".circleci") for part in parts):
            continue

        # Root README
        if filename.lower() in ("readme.md", "readme.rst") and len(parts) == 1:
            relevant.append(path)
            continue

        # Files in relevant directories
        if parts and parts[0].lower() in _GITHUB_INCLUDE_DIRS:
            if ext in _DOC_EXTENSIONS or ext in _SOURCE_EXTENSIONS:
                relevant.append(path)
                continue

        # Source files in package dir
        if parts and parts[0].lower() == repo_name_normalized:
            if ext in _SOURCE_EXTENSIONS:
                relevant.append(path)
                continue

        # Type definitions
        if filename.endswith((".pyi", ".d.ts")) or filename in ("types.py", "typing.py", "interfaces.ts"):
            relevant.append(path)
            continue

    return relevant


def _extract_api_surface(content: str, ext: str, file_path: str) -> str:
    lines = content.split("\n")
    body: list[str] = []

    if ext == ".py":
        _extract_python_api(lines, body)
    elif ext in (".js", ".ts"):
        _extract_js_ts_api(lines, body)
    else:
        for line in lines:
            stripped = line.strip()
            if any(kw in stripped for kw in ("pub fn", "pub struct", "pub enum", "public class", "public interface", "func ", "export ")):
                if ext == ".go" and stripped.startswith("func Test"):
                    continue
                body.append(f"    {stripped}")

    if body:
        return f"## `{file_path}`\n" + "\n".join(body)
    return ""


def _extract_python_api(lines: list[str], extracted: list[str]) -> None:
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if stripped.startswith(("class ", "def ", "async def ")):
            name_match = re.match(r"(?:async\s+)?(?:def|class)\s+(\w+)", stripped)
            if name_match:
                name = name_match.group(1)
                # Ensure no private methods are matched (except dunder methods)
                if not name.startswith("_") or (name.startswith("__") and name.endswith("__")):
                    extracted.append(f"\n```python\n{stripped}")
                    j = i + 1
                    while j < len(lines) and not lines[j].strip():
                        j += 1
                    if j < len(lines):
                        doc_line = lines[j].strip()
                        if doc_line.startswith(('"""', "'''")):
                            delim = doc_line[:3]
                            if doc_line.count(delim) >= 2:
                                extracted.append(f"    {doc_line}")
                            else:
                                extracted.append(f"    {doc_line}")
                                j += 1
                                while j < len(lines):
                                    extracted.append(f"    {lines[j].strip()}")
                                    if delim in lines[j]:
                                        break
                                    j += 1
                    extracted.append("```\n")
        i += 1


def _extract_js_ts_api(lines: list[str], extracted: list[str]) -> None:
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("export ", "export default ")):
            extracted.append(f"\n```typescript\n{stripped}\n```\n")
        elif stripped.startswith(("interface ", "type ")) and "export" not in stripped:
            extracted.append(f"\n```typescript\n{stripped}\n```\n")


# ---------------------------------------------------------------------------
# URL classifier
# ---------------------------------------------------------------------------

def classify_url(url: str) -> str:
    """Classify a URL as 'swagger', 'github', or 'html'."""
    lower = url.lower()
    
    # Swagger first
    if any(kw in lower for kw in ("swagger", "openapi")) or lower.endswith((".json", ".yaml", ".yml")):
        return "swagger"
    # Then GitHub
    if "github.com" in lower:
        return "github"
    # Fallback to HTML
    return "html"

