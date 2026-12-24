
"""GitHub transport and complete, cursor-based Project and repository reads."""

import json
import re
import subprocess
from urllib.parse import urlsplit

from .config import REPO_PATTERN

API = "https://api.github.com"
PAGE_INFO = "pageInfo { hasNextPage endCursor }"
OPTION = "id name color description"
FIELDS = f"""
  __typename
  ... on ProjectV2FieldCommon {{ id name dataType }}
  ... on ProjectV2SingleSelectField {{ options {{ {OPTION} }} }}
"""
IDENTITY = "id number repository { nameWithOwner }"
ISSUE = f"{IDENTITY} title body authorAssociation"
VALUE = """
  __typename
  ... on ProjectV2ItemFieldSingleSelectValue { name optionId }
  ... on ProjectV2ItemFieldTextValue { text }
"""
ITEM = """
  id isArchived type
  content { __typename ... on DraftIssue { title } ... on Issue { id title } }
"""
PR = f"""
  {IDENTITY} title body baseRefName headRefName isCrossRepository isDraft mergeable reviewDecision
  author {{ login }} milestone {{ title }}
  closingIssuesReferences(first: 30) {{
    nodes {{ {IDENTITY} }}
    totalCount {PAGE_INFO}
  }}
"""
LINK = re.compile(r'<([^<>]+)>\s*((?:;\s*[^,]+)*)')
REL = re.compile(r'(?:^|;)\s*rel\s*=\s*(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)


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


def next_link(headers):
    matches = []
    for value in headers:
        position = 0
        for entry in LINK.finditer(value):
            delimiter = value[position:entry.start()].strip()
            require(delimiter == ("," if position else ""), "Malformed GitHub Link header")
            url, params = entry.groups()
            position = entry.end()
            if any("next" in (quoted or bare).split() for quoted, bare in REL.findall(params)):
                matches.append(url)
        require(not value[position:].strip(), "Malformed GitHub Link header")
    require(len(matches) <= 1, "Multiple GitHub next links")
    return matches[0] if matches else None


class GitHubClient:
    def __init__(self, *, allow_writes=False):
        self.allow_writes = allow_writes

    def request(self, method, url, body=None, *, expected_status=None):
        parsed = urlsplit(url)
        require(parsed.scheme == "https" and parsed.netloc == "api.github.com"
                and parsed.path.startswith("/") and not parsed.fragment, "Unsafe GitHub API URL")
        path = parsed.path.removeprefix("/") + (f"?{parsed.query}" if parsed.query else "")
        args = ["gh", "api", "--hostname", "github.com", "--method", method, "--include", "--", path]
        content = None
        if body is not None:
            args[-2:-2] = ["--input", "-"]
            content = json.dumps(body).encode()
        try:
            response = subprocess.run(args, input=content, capture_output=True, timeout=90, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise IncompleteReadError(f"GitHub request failed for {parsed.path}: {exc}") from exc
        raw_headers, separator, payload = response.stdout.replace(b"\r\n", b"\n").partition(b"\n\n")
        detail = response.stderr.decode(errors="replace").strip()[:500]
        require(separator and raw_headers, f"GitHub request failed for {parsed.path}: {detail}")
        status, *headers = raw_headers.decode("iso-8859-1").splitlines()
        match = re.match(r"HTTP/\S+ (\d{3})(?: |$)", status)
        require(match, f"GitHub request failed: {status}")
        code = int(match[1])
        if response.returncode or not 200 <= code < 300 or (expected_status is not None and code != expected_status):
            raise GitHubHTTPError(code, f"GitHub request failed for {parsed.path} ({code}): {detail or status}")
        links = [line.partition(":")[2].strip() for line in headers if line.lower().startswith("link:")]
        try:
            return json.loads(payload) if payload.strip() else None, links
        except (ValueError, UnicodeError) as exc:
            raise IncompleteReadError(f"Invalid response from GitHub: {parsed.path}") from exc

    def graphql(self, query, **variables):
        require(self.allow_writes or re.match(r"\s*(?:query\b|\{)", query),
                "GitHub GraphQL writes are disabled")
        data, _ = self.request("POST", f"{API}/graphql", {"query": query, "variables": variables})
        require(isinstance(data, dict) and not data.get("errors"),
                f"GitHub GraphQL errors: {str(data.get('errors') if isinstance(data, dict) else data)[:500]}")
        return scope(data, "data")

    def rest_list(self, endpoint):
        result, visited = [], set()
        url = f"{API}/{endpoint}"
        while url:
            require(url not in visited, "Repeated GitHub REST pagination link")
            visited.add(url)
            page, links = self.request("GET", url)
            require(isinstance(page, list) and all(isinstance(row, dict) for row in page),
                    f"Incomplete GitHub REST collection: {endpoint}")
            result.extend(page)
            url = next_link(links)
        return result

    def rest_write(self, method, endpoint, body):
        require(self.allow_writes and method in {"POST", "PATCH"}, "GitHub REST writes are disabled")
        result, _ = self.request(method, f"{API}/{endpoint}", body)
        require(isinstance(result, dict), "Missing GitHub mutation result")
        return result

    def mutate(self, name, input_, selection):
        require(self.allow_writes, "GitHub GraphQL writes are disabled")
        type_name = name[0].upper() + name[1:] + "Input"
        query = f"mutation ($input: {type_name}!) {{ {name}(input: $input) {{ {selection} }} }}"
        return scope(self.graphql(query, input=input_), name)

    def project(self, org, number):
        query = """query ($org: String!, $number: Int!) {
          organization(login: $org) { id projectV2(number: $number) { id url } }
        }"""
        organization = scope(self.graphql(query, org=org, number=number), "organization")
        return scope(organization, "projectV2") | {"org_id": organization["id"]}

    def node(self, kind, node_id, selection):
        query = f"query ($id: ID!) {{ node(id: $id) {{ __typename ... on {kind} {{ {selection} }} }} }}"
        result = self.graphql(query, id=node_id)
        require("node" in result, f"Missing GitHub node for {kind}")
        node = result["node"]
        if node is not None:
            require(isinstance(node, dict) and node.get("__typename") == kind,
                    f"Unexpected GitHub node type for {kind}")
        return node

    def node_collection(self, kind, node_id, name, selection, *, first=None):
        def page(cursor):
            query = f"""query ($id: ID!, $cursor: String) {{
              node(id: $id) {{ ... on {kind} {{
                {name}(first: 50, after: $cursor) {{ nodes {{ {selection} }} totalCount {PAGE_INFO} }}
              }} }}
            }}"""
            return scope(self.graphql(query, id=node_id, cursor=cursor), "node", name)

        return connection(page, label=f"{kind}.{name}", first=first)

    def fields(self, project_id):
        return self.node_collection("ProjectV2", project_id, "fields", FIELDS)

    def project_items(self, project_id, names):
        # A direct field lookup is singular, so there are no per-item field-value pages.
        values = item_values(names)

        def page(cursor):
            query = f"""query ($id: ID!, $cursor: String) {{
              node(id: $id) {{ ... on ProjectV2 {{
                items(first: 50, after: $cursor, archivedStates: [ARCHIVED, NOT_ARCHIVED]) {{
                  nodes {{ {ITEM} {values} }}
                  totalCount {PAGE_INFO}
                }}
              }} }}
            }}"""
            return scope(self.graphql(query, id=project_id, cursor=cursor), "node", "items")

        return connection(page, label="ProjectV2.items")

    def project_item(self, item_id, names):
        return self.node("ProjectV2Item", item_id, f"{ITEM} project {{ id }} {item_values(names)}")

    def issue_project_items(self, issue_id):
        return self.node_collection("Issue", issue_id, "projectItems", "id project { id }")

    def field(self, field_id):
        return self.node("ProjectV2SingleSelectField", field_id, FIELDS)

    def repository(self, repo):
        org, name = repo.split("/")
        query = "query ($org: String!, $name: String!) { repository(owner: $org, name: $name) { id } }"
        return scope(self.graphql(query, org=org, name=name), "repository")

    def issues(self, repo):
        org, name = repo.split("/")

        def page(cursor):
            query = f"""query ($org: String!, $name: String!, $cursor: String) {{
              repository(owner: $org, name: $name) {{
                issues(first: 100, after: $cursor) {{ nodes {{ {ISSUE} }} totalCount {PAGE_INFO} }}
              }}
            }}"""
            return scope(self.graphql(query, org=org, name=name, cursor=cursor), "repository", "issues")

        return connection(page, label=f"{repo}.issues")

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

    def subissues(self, issue_id):
        return self.node_collection("Issue", issue_id, "subIssues", IDENTITY)

    def milestones(self, repo):
        return self.rest_list(f"repos/{repo}/milestones?state=all&per_page=100")

    def label(self, repo, name):
        labels = self.rest_list(f"repos/{repo}/labels?per_page=100")
        return next((label for label in labels if label["name"].casefold() == name.casefold()), None)

    def can_assign(self, repo, login):
        try:
            self.request("GET", f"{API}/repos/{repo}/assignees/{login}", expected_status=204)
        except GitHubHTTPError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def issue_types(self, organization_id):
        return self.node_collection("Organization", organization_id, "issueTypes", "id name isEnabled")

    def supports_option_ids(self):
        query = '{ __type(name: "ProjectV2SingleSelectFieldOptionInput") { inputFields { name } } }'
        fields = scope(self.graphql(query), "__type").get("inputFields")
        require(isinstance(fields, list), "Cannot verify GitHub single-select option schema")
        return any(field.get("name") == "id" for field in fields)

    def find_users(self, logins):
        query = "query { " + " ".join(
            f"u{i}: user(login: {json.dumps(login)}) {{ id login }}" for i, login in enumerate(logins)
        ) + " }"
        data = self.graphql(query)
        return {login.casefold(): scope(data, f"u{i}")["id"] for i, login in enumerate(logins)}

    def create_issue(self, details):
        return scope(self.mutate("createIssue", details, "issue { id number }"), "issue")

    def update_item(self, project_id, item_id, field_id, value):
        self.mutate("updateProjectV2ItemFieldValue", {
            "projectId": project_id, "itemId": item_id, "fieldId": field_id, "value": value,
        }, "projectV2Item { id }")


def item_values(names):
    return " ".join(f"{alias}: fieldValueByName(name: {json.dumps(name, ensure_ascii=False)}) {{ {VALUE} }}"
                    for alias, name in names.items())


def key_from_node(node):
    repo = scope(node, "repository").get("nameWithOwner")
    number = node.get("number")
    require(isinstance(repo, str) and re.fullmatch(REPO_PATTERN, repo)
            and type(number) is int and number > 0, "Invalid GitHub issue or PR identity")
    return repo.lower(), number
