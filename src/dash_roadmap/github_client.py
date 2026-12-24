
"""GitHub transport and complete, cursor-based repository reads."""

import json
import re
import subprocess
from urllib.parse import urlsplit

from .config import REPO_PATTERN

PAGE_INFO = "pageInfo { hasNextPage endCursor }"
IDENTITY = "id number repository { nameWithOwner }"
PR = f"""
  {IDENTITY} title baseRefName headRefName isCrossRepository isDraft
  author {{ login }} milestone {{ title }}
  closingIssuesReferences(first: 30) {{
    nodes {{ {IDENTITY} }}
    totalCount {PAGE_INFO}
  }}
"""
class IncompleteReadError(RuntimeError):
    """GitHub did not provide a complete required result."""


class GitHubHTTPError(IncompleteReadError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def require(condition, detail):
    if not condition:
        raise IncompleteReadError(detail)


def scope(data, *path):
    for key in path:
        require(isinstance(data, dict) and isinstance(data.get(key), dict),
                f"Missing GitHub object: {'.'.join(path)}")
        data = data[key]
    return data


def connection(fetch, *, label, first=None):
    """Read a connection, including a nested first page fetched with its parent."""
    row_ids, cursors, result = set(), set(), []
    cursor = None
    page = first
    expected_total = None
    while True:
        if page is None:
            page = fetch(cursor)
        require(isinstance(page, dict) and isinstance(page.get("nodes"), list),
                f"Missing nodes: {label}")
        info = scope(page, "pageInfo")
        require(type(info.get("hasNextPage")) is bool and "endCursor" in info,
                f"Missing pageInfo: {label}")
        nodes = page["nodes"]
        total = page.get("totalCount")
        require("totalCount" not in page or (type(total) is int and total >= 0),
                f"Invalid totalCount: {label}")
        if total is not None:
            require(expected_total is None or expected_total == total,
                    f"Collection changed during pagination: {label}")
            expected_total = total
        for node in nodes:
            require(isinstance(node, dict) and isinstance(node.get("id"), str)
                    and node["id"] and node["id"] not in row_ids, f"Invalid or repeated node: {label}")
            row_ids.add(node["id"])
            result.append(node)
        if not info["hasNextPage"]:
            require(expected_total is None or len(result) == expected_total, f"Truncated connection: {label}")
            return result
        cursor = info["endCursor"]
        require(nodes and isinstance(cursor, str) and cursor and cursor not in cursors,
                f"Missing or repeated cursor: {label}")
        cursors.add(cursor)
        page = None


class GitHubClient:
    def get(self, endpoint):
        return self._read(endpoint)

    def graphql(self, query, **variables):
        data = self._read("/graphql", query=query, variables=variables)
        require(isinstance(data, dict) and not data.get("errors"),
                f"GitHub GraphQL errors: {str(data.get('errors') if isinstance(data, dict) else data)[:500]}")
        return scope(data, "data")

    def _read(self, endpoint, *, query=None, variables=None):
        # Only relative API paths may reach gh, with no placeholder expansion or host override.
        require(isinstance(endpoint, str) and re.fullmatch(
            r"/?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*(?:\?[A-Za-z0-9_.~%&=+,-]+)?", endpoint
        ), "Unsafe GitHub API endpoint")
        parsed = urlsplit(endpoint)
        require(not {".", ".."}.intersection(parsed.path.split("/")), "Unsafe GitHub API path")
        path = endpoint.removeprefix("/")
        args = ["gh", "api", "--hostname", "github.com"]
        content = None
        if query is None and variables is None:
            require(parsed.path.strip("/").casefold() != "graphql", "Expected a GitHub REST endpoint")
            args += ["--method", "GET"]
        else:
            require(endpoint == "/graphql" and isinstance(variables, dict) and isinstance(query, str)
                    and re.match(r"[ \t\r\n]*(?:query\b|\{)", query, re.ASCII)
                    and not re.search(r"\b(?:mutation|subscription)\b", query, re.ASCII),
                    "Expected a read-only GitHub GraphQL query")
            args += ["--method", "POST", "--input", "-"]
            content = json.dumps({"query": query, "variables": variables}).encode()
        args += ["--include", "--", path]
        try:
            response = subprocess.run(args, input=content, capture_output=True, timeout=90, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise IncompleteReadError(f"GitHub request failed for {parsed.path}: {exc}") from exc
        raw_headers, separator, payload = response.stdout.replace(b"\r\n", b"\n").partition(b"\n\n")
        detail = response.stderr.decode(errors="replace").strip()[:500]
        require(separator and raw_headers, f"GitHub request failed for {parsed.path}: {detail}")
        status, *_ = raw_headers.decode("iso-8859-1").splitlines()
        match = re.match(r"HTTP/\S+ (\d{3})(?: |$)", status)
        require(match, f"GitHub request failed: {status}")
        code = int(match[1])
        if response.returncode or not 200 <= code < 300:
            raise GitHubHTTPError(code, f"GitHub request failed for {parsed.path} ({code}): {detail or status}")
        try:
            return json.loads(payload) if payload.strip() else None
        except (ValueError, UnicodeError) as exc:
            raise IncompleteReadError(f"Invalid response from GitHub: {parsed.path}") from exc

    def node_collection(self, kind, node_id, name, selection, *, first=None):
        def page(cursor):
            query = f"""query ($id: ID!, $cursor: String) {{
              node(id: $id) {{ ... on {kind} {{
                {name}(first: 50, after: $cursor) {{ nodes {{ {selection} }} totalCount {PAGE_INFO} }}
              }} }}
            }}"""
            return scope(self.graphql(query, id=node_id, cursor=cursor), "node", name)

        return connection(page, label=f"{kind}.{name}", first=first)

    def open_prs(self, repo):
        org, name = repo.split("/")

        def page(cursor):
            query = f"""query ($org: String!, $name: String!, $cursor: String) {{
              repository(owner: $org, name: $name) {{
                pullRequests(first: 40, after: $cursor, states: OPEN) {{
                  nodes {{ {PR} }} totalCount {PAGE_INFO}
                }}
              }}
            }}"""
            return scope(self.graphql(query, org=org, name=name, cursor=cursor),
                         "repository", "pullRequests")

        rows = connection(page, label=f"{repo}.pullRequests")
        for pr in rows:
            first = scope(pr, "closingIssuesReferences")
            pr["closing_issues"] = self.node_collection("PullRequest", pr["id"], "closingIssuesReferences",
                                                        IDENTITY, first=first)
        return rows

def key_from_node(node):
    repo = scope(node, "repository").get("nameWithOwner")
    number = node.get("number")
    require(isinstance(repo, str) and re.fullmatch(REPO_PATTERN, repo)
            and type(number) is int and number > 0, "Invalid GitHub issue or PR identity")
    return repo.lower(), number
