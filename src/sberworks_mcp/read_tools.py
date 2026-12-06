from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from requests import RequestException

from sberworks_mcp.clients.base import AtlassianHTTPError
from sberworks_mcp.clients.bitbucket import BitbucketClient
from sberworks_mcp.clients.confluence import ConfluenceClient
from sberworks_mcp.clients.jira import JiraClient
from sberworks_mcp.read_pool import run_read


DEFAULT_JIRA_FIELDS = "summary,status,issuetype,priority,resolution,updated"
PAGE_BYTES = 20_000
SEARCH_PAGE_BYTES = 14_000


def _check_window(start: int, limit: int, maximum: int) -> None:
    if start < 0:
        raise ValueError("start must be non-negative")
    if not 1 <= limit <= maximum:
        raise ValueError(f"limit must be between 1 and {maximum}")


def _unique(values: list[str], maximum: int) -> list[str]:
    if not 1 <= len(values) <= maximum or any(not value for value in values):
        raise ValueError(f"Supply between 1 and {maximum} non-empty values")
    return list(dict.fromkeys(values))


def _page(
    rows: list[dict[str, Any]], start: int, next_start: int | None, total: int | None = None,
    *, budget: int = PAGE_BYTES,
) -> dict[str, Any]:
    items = []
    remaining = budget
    for row in rows:
        size = len(json.dumps(row, ensure_ascii=False, indent=2).encode("utf-8")) + 16
        if size > budget:
            row = {name: row[name] for name in ("id", "key", "path") if name in row}
            row["error"] = {"message": "Item exceeds the response budget. Request fewer fields or read it individually."}
            size = len(json.dumps(row, ensure_ascii=False, indent=2).encode("utf-8")) + 16
        if size > remaining:
            next_start = start + len(items)
            break
        items.append(row)
        remaining -= size
    return {"items": items, "start": start, "next_start": next_start, "total": total}


def _chunk(text: str, start: int, length: int, budget: int) -> dict[str, Any]:
    # Account for UTF-8 and JSON escaping so the requested files can share the result page.
    piece = text[start:start + length]
    if len(json.dumps(piece, ensure_ascii=False).encode("utf-8")) > budget:
        low, high = 0, len(piece)
        while low < high:
            middle = (low + high + 1) // 2
            if len(json.dumps(piece[:middle], ensure_ascii=False).encode("utf-8")) <= budget:
                low = middle
            else:
                high = middle - 1
        piece = piece[:low]
    end = start + len(piece)
    return {
        "text": piece, "start": start, "next_start": end if end < len(text) else None,
        "total_chars": len(text),
    }


async def _read_result(function: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
    try:
        return await run_read(function, *args)
    except AtlassianHTTPError as exc:
        return {"error": {"status": exc.status_code, "message": f"HTTP {exc.status_code}"}}
    except RequestException as exc:
        return {"error": {"message": type(exc).__name__}}
    except (KeyError, TypeError, ValueError):
        return {"error": {"message": "Unexpected response from the service"}}
    except RuntimeError as exc:
        return {"error": {"message": str(exc)[:240]}}


def _issue_row(issue: dict[str, Any]) -> dict[str, Any]:
    return {"key": issue["key"], "fields": issue.get("fields") or {}}


def _comments_page(payload: dict[str, Any], limit: int) -> dict[str, Any]:
    start = int(payload.get("startAt", 0))
    comments = (payload.get("comments") or [])[:limit]
    total = int(payload.get("total", start + len(comments)))
    items = []
    for comment in comments:
        body = str(comment.get("body") or "")
        author = comment.get("author") or {}
        items.append({
            "id": comment.get("id"), "author": author.get("displayName"),
            "created": comment.get("created"), "updated": comment.get("updated"),
            "body": body[:1_200], "body_truncated": len(body) > 1_200,
        })
    end = start + len(comments)
    return {"items": items, "total": total, "next_start": end if end < total else None}


def _confluence_row(row: dict[str, Any]) -> dict[str, Any]:
    content = row.get("content") or row
    links = content.get("_links") or {}
    return {
        "id": str(content.get("id") or row.get("id") or ""),
        "title": content.get("title") or row.get("title"),
        "type": content.get("type") or row.get("type"),
        "version": (content.get("version") or {}).get("number"),
        "web_path": links.get("webui") or row.get("url"),
    }


class ReadTools:
    def __init__(
        self, jira: Callable[[], JiraClient], confluence: Callable[[], ConfluenceClient],
        bitbucket: Callable[[], BitbucketClient],
    ) -> None:
        self.jira = jira
        self.confluence = confluence
        self.bitbucket = bitbucket

    async def jira_get_issues(
        self, keys: list[str], fields: str = DEFAULT_JIRA_FIELDS, comments_limit: int = 0,
        start: int = 0, limit: int = 12,
    ) -> dict[str, Any]:
        """Read known Jira issues in bulk, in input order. Pass comments_limit (0-10) for comment
        previews and counts. Use next_start with the original keys for the next page. Use
        jira_get_comments for full comments or to continue an issue's comment page."""
        _check_window(start, limit, 20)
        keys = _unique([key.strip().upper() for key in keys], 100)
        if any(not re.fullmatch(r"[A-Z][A-Z0-9_]{0,62}-[0-9]{1,16}", key) for key in keys):
            raise ValueError("Each key must be a Jira issue key, for example PROJECT-123")
        if not fields.strip():
            raise ValueError("fields must contain at least one field")
        if not 0 <= comments_limit <= 10:
            raise ValueError("comments_limit must be between 0 and 10")

        requested = keys[start:start + limit]
        if not requested:
            return _page([], start, None, len(keys))
        results = await run_read(self._jira_by_keys, requested, fields, comments_limit > 0)

        async def assemble(key: str) -> dict[str, Any]:
            issue = results.get(key)
            if issue is None:
                return {"key": key, "error": {"message": "Issue was not returned by Jira search"}}
            row = _issue_row(issue)
            if comments_limit:
                row["fields"] = dict(row["fields"])
                embedded = row["fields"].pop("comment", None)
                if (isinstance(embedded, dict) and embedded.get("startAt", 0) == 0 and "total" in embedded
                        and len(embedded.get("comments") or []) >= min(comments_limit, embedded["total"])):
                    row["comments"] = _comments_page(embedded, comments_limit)
                else:
                    row["comments"] = await _read_result(self._jira_comments, key, comments_limit)
            return row

        rows = await asyncio.gather(*(assemble(key) for key in requested))
        end = start + len(requested)
        return _page(rows, start, end if end < len(keys) else None, len(keys))

    def _jira_by_keys(self, keys: list[str], fields: str, include_comments: bool) -> dict[str, dict[str, Any]]:
        jql = "key in (" + ", ".join(f'"{key}"' for key in keys) + ")"
        if include_comments and "comment" not in {field.strip() for field in fields.split(",")}:
            fields += ",comment"
        client = self.jira()
        results = {}
        offset = 0
        while offset < len(keys):
            response = client.search(jql, max_results=len(keys), fields=fields, start_at=offset)
            issues = response["issues"]
            results.update((issue["key"].upper(), issue) for issue in issues)
            offset += len(issues)
            if not issues or offset >= response.get("total", offset):
                break
        return results

    def _jira_comments(self, key: str, limit: int) -> dict[str, Any]:
        return _comments_page(self.jira().get_comments(key, max_results=limit), limit)

    async def sberworks_search(
        self, jql: str | None = None, cql: str | None = None, limit: int = 12, jira_start: int = 0,
        confluence_start: int = 0, jira_fields: str = DEFAULT_JIRA_FIELDS,
    ) -> dict[str, Any]:
        """Search Jira (JQL), Confluence (CQL), or both in one call. Returns compact results
        and separate next_start values for jira_start and confluence_start. Use page IDs or
        issue keys from the results with confluence_get_pages or jira_get_issues."""
        _check_window(jira_start, limit, 25)
        _check_window(confluence_start, limit, 25)
        queries = {}
        if jql and jql.strip():
            if not jira_fields.strip():
                raise ValueError("jira_fields must contain at least one field")
            queries["jira"] = _read_result(self._search_jira, jql, limit, jira_fields, jira_start)
        if cql and cql.strip():
            queries["confluence"] = _read_result(self._search_confluence, cql, limit, confluence_start)
        if not queries:
            raise ValueError("Supply jql, cql, or both")
        results = await asyncio.gather(*queries.values())
        return dict(zip(queries, results))

    def _search_jira(self, jql: str, limit: int, fields: str, start: int) -> dict[str, Any]:
        payload = self.jira().search(jql, max_results=limit, fields=fields, start_at=start)
        rows = [_issue_row(issue) for issue in payload["issues"]]
        total = payload.get("total")
        end = start + len(rows)
        return _page(rows, start, end if rows and total is not None and end < total else None, total,
                     budget=SEARCH_PAGE_BYTES)

    def _search_confluence(self, cql: str, limit: int, start: int) -> dict[str, Any]:
        payload = self.confluence().search(cql, limit=limit, start=start)
        rows = []
        for result in payload["results"]:
            row = _confluence_row(result)
            if result.get("excerpt"):
                row["excerpt"] = result["excerpt"][:600]
            rows.append(row)
        next_start = None
        next_link = (payload.get("_links") or {}).get("next")
        if rows and next_link:
            query = parse_qs(urlsplit(next_link).query)
            next_start = int(query["start"][0]) if "start" in query else start + len(rows)
        return _page(rows, start, next_start, budget=SEARCH_PAGE_BYTES)

    async def confluence_get_pages(
        self, page_ids: list[str], include_body: bool = False, body_start: int = 0, body_chars: int = 2_000,
        start: int = 0, limit: int = 10,
    ) -> dict[str, Any]:
        """Read several Confluence pages by ID. Returns metadata by default. With include_body,
        returns storage HTML chunks with character offsets. Pass next_start with the same IDs
        to continue the page list, or body.next_start as body_start to continue one page."""
        _check_window(start, limit, 20)
        _check_window(body_start, body_chars, 8_000)
        page_ids = _unique([page_id.strip() for page_id in page_ids], 100)
        if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", page_id) for page_id in page_ids):
            raise ValueError("Invalid Confluence page ID")
        selected = page_ids[start:start + limit]
        budget = PAGE_BYTES // max(len(selected), 1) - 600
        results = await asyncio.gather(*(
            _read_result(self._confluence_page, page_id, include_body, body_start, body_chars, budget)
            for page_id in selected
        ))
        end = start + len(selected)
        return _page([{"id": page_id, **result} for page_id, result in zip(selected, results)],
                     start, end if end < len(page_ids) else None, len(page_ids))

    def _confluence_page(
        self, page_id: str, include_body: bool, start: int, length: int, budget: int,
    ) -> dict[str, Any]:
        payload = self.confluence().get_page(page_id, expand="version,body.storage" if include_body else "version")
        row = _confluence_row(payload)
        if include_body:
            storage = (payload.get("body") or {}).get("storage") or {}
            if "value" in storage:
                row["body"] = _chunk(storage["value"], start, length, budget)
            else:
                row["body_error"] = "Confluence did not return a storage body for this page"
        return row

    async def bitbucket_list_files(
        self, project: str, repo: str, path: str = "", at: str | None = None, start: int = 0, limit: int = 100,
    ) -> dict[str, Any]:
        """List actual file paths recursively at a branch, tag or commit. Set path to narrow
        the directory. Use the returned next_start to continue, then use bitbucket_get_files."""
        _check_window(start, limit, 100)
        return await run_read(self._bitbucket_paths, project, repo, path, at, start, limit)

    def _bitbucket_paths(
        self, project: str, repo: str, path: str, at: str | None, start: int, limit: int,
    ) -> dict[str, Any]:
        payload = self.bitbucket().list_files(project, repo, path, at, limit, start)
        return {
            "paths": payload["values"], "start": payload.get("start", start),
            "next_start": None if payload["isLastPage"] else payload["nextPageStart"],
        }

    async def bitbucket_get_files(
        self, project: str, repo: str, paths: list[str], at: str | None = None, start: int = 0,
        limit: int = 10, start_char: int = 0, max_chars: int = 2_000,
    ) -> dict[str, Any]:
        """Read multiple text files in the same repository and revision, with per-file errors.
        Pass next_start with the original paths for more files, or content.next_start as
        start_char for more text from a single file. Get actual paths with bitbucket_list_files."""
        _check_window(start, limit, 20)
        _check_window(start_char, max_chars, 8_000)
        paths = _unique([path.strip("/") for path in paths], 100)
        if any(len(json.dumps(path, ensure_ascii=False).encode("utf-8")) > 4_096 for path in paths):
            raise ValueError("Encoded file paths must fit in 4096 bytes")
        selected = paths[start:start + limit]
        budget = PAGE_BYTES // max(len(selected), 1) - 250
        results = await asyncio.gather(*(
            _read_result(self._bitbucket_file, project, repo, file, at, start_char, max_chars, budget)
            for file in selected
        ))
        end = start + len(selected)
        return _page([{"path": path, **result} for path, result in zip(selected, results)],
                     start, end if end < len(paths) else None, len(paths))

    def _bitbucket_file(
        self, project: str, repo: str, path: str, at: str | None, start: int, length: int, budget: int,
    ) -> dict[str, Any]:
        text = self.bitbucket().get_file(project, repo, path, at, raw_text=True)
        return {"content": _chunk(text, start, length, budget)}


def register_read_tools(
    mcp: FastMCP, jira: Callable[[], JiraClient], confluence: Callable[[], ConfluenceClient],
    bitbucket: Callable[[], BitbucketClient],
) -> None:
    reads = ReadTools(jira, confluence, bitbucket)
    for tool in (reads.sberworks_search, reads.jira_get_issues, reads.confluence_get_pages,
                 reads.bitbucket_list_files, reads.bitbucket_get_files):
        mcp.add_tool(tool, annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
