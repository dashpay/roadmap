
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from dash_roadmap.github_client import (
    GitHubClient,
    IncompleteReadError,
    connection,
)


def page(*ids, more=False, cursor=None, total=None):
    result = {"nodes": [{"id": value} for value in ids],
              "pageInfo": {"hasNextPage": more, "endCursor": cursor}}
    if total is not None:
        result["totalCount"] = total
    return result


def test_graphql_top_level_and_nested_connections_paginate():
    client = GitHubClient()
    first = page("pr1", more=True, cursor="top", total=2)
    first["nodes"][0]["closingIssuesReferences"] = page("ref1", more=True, cursor="nested")
    second = page("pr2", total=2)
    second["nodes"][0]["closingIssuesReferences"] = page("ref3")
    queries = []

    def respond(query, **variables):
        queries.append((query, variables))
        if "pullRequests" in query:
            return {"repository": {"pullRequests": second if variables["cursor"] else first}}
        return {"node": {"closingIssuesReferences": page("ref2")}}

    client.graphql = respond
    result = client.open_prs("dashpay/platform")
    assert [[row["id"] for row in pr["closing_issues"]] for pr in result] == [["ref1", "ref2"], ["ref3"]]
    assert [variables["cursor"] for _, variables in queries] == [None, "top", "nested"]
    assert all("hasNextPage endCursor" in query for query, _ in queries)
    assert queries[-1][1]["id"] == "pr1"


@pytest.mark.parametrize("pages", [
    [{"nodes": [], "pageInfo": {"hasNextPage": False}}],
    [page("one", more=True)],
    [page("one", more=True, cursor="again"), page("two", more=True, cursor="again")],
    [page("one", total=2)],
    [page("one", more=True, cursor="next", total=1), page("two", total=2)],
    [page("one", more=True, cursor="next"), page("one")],
    [page("one") | {"nodes": [None]}],
])
def test_graphql_incomplete_connection_aborts(pages):
    with pytest.raises(IncompleteReadError):
        connection(Mock(side_effect=pages), label="test")


def test_graphql_partial_errors_abort_even_with_data():
    client = GitHubClient()
    client._read = Mock(return_value={"data": {"complete": "looking"}, "errors": [{"message": "partial"}]})
    with pytest.raises(IncompleteReadError, match="partial"):
        client.graphql("query { complete }")


def test_transport_passes_only_read_shapes_to_gh(monkeypatch):
    import json

    runner = Mock(return_value=CompletedProcess(
        [], 0, b'HTTP/2.0 200 OK\r\n\r\n{"login":"dev","data":{"viewer":{}}}', b""))
    monkeypatch.setattr("dash_roadmap.github_client.subprocess.run", runner)
    client = GitHubClient()
    assert client.get("/user")["login"] == "dev"
    rest, gql = ["gh", "api", "--hostname", "github.com"], "query { viewer { login } }"
    assert runner.call_args.args == (rest + ["--method", "GET", "--include", "--", "user"],)
    assert runner.call_args.kwargs["input"] is None
    assert client.graphql(gql, first=1) == {"viewer": {}}
    assert runner.call_args.args == (rest + ["--method", "POST", "--input", "-", "--include", "--", "graphql"],)
    assert json.loads(runner.call_args.kwargs["input"]) == {"query": gql, "variables": {"first": 1}}
