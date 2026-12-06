from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class AtlassianStub(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/jenkins-ci/login":
            self._html("<form action='j_spring_security_check'></form>")
            return
        if self.path == "/jenkins-ci/whoAmI/api/json":
            self._json({"name": "user", "authenticated": True, "anonymous": False})
            return
        if self.path.startswith("/jenkins-ci/api/json"):
            self._json({"mode": "NORMAL", "views": []}, headers={"X-Jenkins": "2.492.3"})
            return
        if self.path.startswith("/rest/api/2/issue/TST-1"):
            self._json({"key": "TST-1", "fields": {"summary": "Smoke"}})
            return
        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/jenkins-ci/j_spring_security_check":
            self.send_response(302)
            self.send_header("Location", "/jenkins-ci/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(404)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _json(self, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _html(self, payload: str) -> None:
        raw = payload.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def test_stdio_server_lists_tools_and_calls_mocked_read() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), AtlassianStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        asyncio.run(_run_stdio_smoke(server.server_port))
    finally:
        server.shutdown()
        server.server_close()


def _stdio_params(port: int) -> StdioServerParameters:
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(root / "src"),
            "JIRA_BASE_URL": f"http://127.0.0.1:{port}",
            "CONFLUENCE_BASE_URL": f"http://127.0.0.1:{port}",
            "BITBUCKET_BASE_URL": f"http://127.0.0.1:{port}",
            "JENKINS_BASE_URL": f"http://127.0.0.1:{port}/jenkins-ci",
            "AUTH_USERNAME": "user",
            "AUTH_PASSWORD": "pass",
            "BITBUCKET_SERVER_BEARER_TOKEN": "",
            "REQUESTS_CA_BUNDLE": "",
            "CLIENT_P12_PATH": "",
            "CLIENT_P12_PASSWORD": "",
            "SBERWORKS_MCP_ENABLE_WRITES": "false",
        }
    )
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "sberworks_mcp"],
        cwd=str(root),
        env=env,
    )

async def _run_stdio_smoke(port: int) -> None:
    async with stdio_client(_stdio_params(port)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            assert "confluence_get_spaces" in names
            assert "confluence_search" in names
            assert "confluence_get_attachments" in names
            assert "confluence_download_attachment" in names
            assert "jira_get_issue" in names
            assert "jira_get_remote_links" in names
            assert "jira_get_development_details" in names
            assert "jira_create_issue" in names
            assert "bitbucket_list_repositories" in names
            assert "bitbucket_create_repo" in names
            assert "bitbucket_create_pull_request" in names
            assert "bitbucket_find_pull_requests_by_issue_key" in names
            assert "bitbucket_put_file" in names
            assert "bitbucket_download_file" in names
            assert "zephyr_get_cycle" in names
            assert "zephyr_get_test_case_details" in names
            assert "zephyr_export_cycle_case_details" in names
            assert "jenkins_get_info" in names
            assert "jenkins_get_console" in names
            assert "jenkins_download_artifact" in names
            assert "jenkins_trigger_build" in names
            assert "jenkins_stop_build" in names
            assert "jenkins_cancel_queue_item" in names

            issue = await session.call_tool("jira_get_issue", {"key": "TST-1"})
            assert issue.isError is False

            jenkins = await session.call_tool("jenkins_get_info", {})
            assert jenkins.isError is False

            denied = await session.call_tool("jira_add_comment", {"key": "TST-1", "body": "blocked"})
            assert denied.isError is True
            assert "SBERWORKS_MCP_ENABLE_WRITES=true" in denied.content[0].text

            jenkins_denied = await session.call_tool("jenkins_trigger_build", {"job_path": "test"})
            assert jenkins_denied.isError is True
            assert "SBERWORKS_MCP_ENABLE_WRITES=true" in jenkins_denied.content[0].text

            jenkins_stop_denied = await session.call_tool(
                "jenkins_stop_build",
                {"job_path": "test", "build_number": 1},
            )
            assert jenkins_stop_denied.isError is True
            assert "SBERWORKS_MCP_ENABLE_WRITES=true" in jenkins_stop_denied.content[0].text

            jenkins_cancel_denied = await session.call_tool(
                "jenkins_cancel_queue_item",
                {"queue_id": 1},
            )
            assert jenkins_cancel_denied.isError is True
            assert "SBERWORKS_MCP_ENABLE_WRITES=true" in jenkins_cancel_denied.content[0].text


class BatchStub(AtlassianStub):
    protocol_version = "HTTP/1.1"
    requests: list[tuple[str, dict[str, list[str]], int]]
    parallel: threading.Barrier

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        self.requests.append((url.path, params, self.client_address[1]))
        if url.path == "/rest/api/2/search":
            if params["jql"] == ["large"]:
                start = int(params["startAt"][0])
                self._json({
                    "issues": [{"key": f"TST-{index}", "fields": {"description": "x" * 8_000}}
                               for index in range(start, 2)],
                    "total": 2,
                })
                return
            if params["jql"] == ["parallel"]:
                self.parallel.wait(timeout=5)
                self._json({"issues": [{"key": "TST-1", "fields": {"summary": "First"}}], "total": 3})
                return
            assert params["maxResults"] == ["3"]
            assert params["fields"][0].endswith(",comment")
            if params["startAt"] == ["0"]:
                self._json({
                    "issues": [{"key": "TST-1", "fields": {
                        "summary": "First",
                        "comment": {"startAt": 0, "total": 1, "comments": [{"id": "1", "body": "Embedded"}]},
                    }}], "total": 2,
                })
            else:
                assert params["startAt"] == ["1"]
                self._json({
                    "issues": [{"key": "TST-2", "fields": {
                        "summary": "Second", "comment": {"startAt": 0, "total": 3, "comments": []},
                    }}], "total": 2,
                })
            return
        if url.path == "/rest/api/2/issue/TST-2/comment":
            assert params["maxResults"] == ["2"]
            self._json({"startAt": 0, "total": 3, "comments": [
                {"id": "2", "body": "x" * 2_000}, {"id": "3", "body": "Fetched"},
            ]})
            return
        if url.path == "/rest/api/content/search":
            if params["cql"] == ["forbidden"]:
                self._json({}, status=403)
                return
            self.parallel.wait(timeout=5)
            self._json({"results": [{"id": "7", "type": "page", "title": "Wiki"}],
                        "_links": {"next": "?start=1"}})
            return
        if url.path == "/rest/api/content/7":
            assert params["expand"] == ["version,body.storage"]
            self._json({"id": "7", "title": "Wiki", "version": {"number": 20},
                        "body": {"storage": {"value": "<p>Hello</p>"}}})
            return
        if url.path == "/rest/api/1.0/projects/TST/repos/repo/files/src":
            assert params["at"] == ["refs/heads/main"]
            self._json({"values": ["src/a.json", "src/b.txt"], "start": 2,
                        "isLastPage": False, "nextPageStart": 71})
            return
        if url.path == "/rest/api/1.0/projects/TST/repos/repo/raw/src/a.json":
            self._raw(b'{\n  "spaced": true\n}\n', "application/json")
            return
        if url.path == "/rest/api/1.0/projects/TST/repos/repo/raw/src/b.txt":
            self._raw("\u041f\u0440\u0438\u0432\u0435\u0442".encode("utf-8"), "text/plain")
            return
        if url.path.startswith("/rest/api/1.0/projects/TST/repos/repo/raw/long-"):
            self._raw(("\u041f\n" * 4_000).encode("utf-8"), "text/plain")
            return
        super().do_GET()

    def _json(self, payload: dict[str, Any], headers: dict[str, str] | None = None, status: int = 200) -> None:
        self._raw(json.dumps(payload).encode("utf-8"), "application/json", headers, status)

    def _raw(self, raw: bytes, content_type: str, headers: dict[str, str] | None = None, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def test_batch_reads_through_stdio() -> None:
    class ScenarioStub(BatchStub):
        requests = []
        parallel = threading.Barrier(2)

    server = ThreadingHTTPServer(("127.0.0.1", 0), ScenarioStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        asyncio.run(_run_batch_reads(server.server_port, ScenarioStub.requests))
    finally:
        server.shutdown()
        server.server_close()


async def _run_batch_reads(port: int, requests: list[tuple[str, dict[str, list[str]], int]]) -> None:
    async with stdio_client(_stdio_params(port)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            expected = {"sberworks_search", "jira_get_issues", "confluence_get_pages", "bitbucket_get_files",
                        "bitbucket_list_files"}
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            assert all(tools[name].annotations.readOnlyHint for name in expected)

            async def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
                response = await session.call_tool(name, args)
                assert not response.isError, response.content
                assert response.structuredContent is not None
                return response.structuredContent

            requests.clear()
            issues = await call("jira_get_issues", {
                "keys": [" tst-2 ", "TST-1", "TST-2", "TST-404"], "comments_limit": 2,
            })
            assert [item["key"] for item in issues["items"]] == ["TST-2", "TST-1", "TST-404"]
            first, second, missing = issues["items"]
            assert first["comments"]["next_start"] == 2
            assert first["comments"]["items"][0]["body_truncated"]
            assert second["comments"]["items"][0]["body"] == "Embedded"
            assert "comment" not in second["fields"]
            assert "error" in missing
            assert [request[0] for request in requests] == [
                "/rest/api/2/search", "/rest/api/2/search", "/rest/api/2/issue/TST-2/comment",
            ]
            assert requests[0][2] == requests[1][2], "Search pages should share one HTTP connection"

            # Both upstream handlers must arrive before either can finish.
            search = await call("sberworks_search", {"jql": "parallel", "cql": "parallel"})
            assert search["jira"]["items"][0]["key"] == "TST-1"
            assert search["jira"]["next_start"] == 1
            assert search["confluence"]["items"][0]["title"] == "Wiki"
            assert search["confluence"]["next_start"] == 1
            large = await call("sberworks_search", {"jql": "large", "jira_fields": "description"})
            assert [item["key"] for item in large["jira"]["items"]] == ["TST-0"]
            rest = await call("sberworks_search", {
                "jql": "large", "jira_fields": "description", "jira_start": large["jira"]["next_start"],
            })
            assert [item["key"] for item in rest["jira"]["items"]] == ["TST-1"]
            assert rest["jira"]["next_start"] is None
            failed_source = await call("sberworks_search", {"cql": "forbidden"})
            assert failed_source["confluence"]["error"]["status"] == 403

            pages = await call("confluence_get_pages", {
                "page_ids": ["7", "8", "7"], "include_body": True, "body_start": 3, "body_chars": 2,
            })
            assert pages["items"][0]["body"] == {"text": "He", "start": 3, "next_start": 5, "total_chars": 12}
            assert pages["items"][0]["version"] == 20
            assert pages["items"][1]["error"]["status"] == 404

            paths = await call("bitbucket_list_files", {
                "project": "TST", "repo": "repo", "path": "src", "at": "refs/heads/main", "start": 2,
            })
            assert paths == {"paths": ["src/a.json", "src/b.txt"], "start": 2, "next_start": 71}
            files = await call("bitbucket_get_files", {
                "project": "TST", "repo": "repo", "paths": [*paths["paths"], "missing.txt", "src/a.json"],
            })
            assert files["items"][0]["content"]["text"] == '{\n  "spaced": true\n}\n'
            assert files["items"][1]["content"]["text"] == "\u041f\u0440\u0438\u0432\u0435\u0442"
            assert files["items"][2]["error"]["status"] == 404
            assert files["total"] == 3

            long_files = await call("bitbucket_get_files", {
                "project": "TST", "repo": "repo", "paths": [f"long-{index}" for index in range(10)],
                "max_chars": 8_000,
            })
            assert len(long_files["items"]) == 10
            assert all(item["content"]["next_start"] for item in long_files["items"])
            assert len(json.dumps(long_files, ensure_ascii=False).encode("utf-8")) < 20_000
