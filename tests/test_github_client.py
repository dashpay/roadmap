
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from dash_roadmap.github_client import (
    API,
    GitHubClient,
    IncompleteReadError,
    connection,
    next_link,
)


def page(*ids, more=False, cursor=None, total=None):
    result = {"nodes": [{"id": value} for value in ids],
              "pageInfo": {"hasNextPage": more, "endCursor": cursor}}
    if total is not None:
        result["totalCount"] = total
    return result


def test_rest_follows_github_links_until_exhausted():
    client = GitHubClient()
    next_page = f"{API}/repositories/1/milestones?page=2"
    client.request = Mock(side_effect=[
        ([{"number": 1}], [f'<{next_page}>; rel="next", <{next_page}>; rel="last"']),
        ([{"number": 2}], [f'<{API}/repositories/1/milestones>; rel="prev"']),
    ])
    assert client.milestones("dashpay/platform") == [{"number": 1}, {"number": 2}]
    assert client.request.call_args.args == ("GET", next_page)


@pytest.mark.parametrize("headers", [['broken'], ['<https://example.invalid>; rel="next", '
                                              '<https://example.invalid>; rel="next"']])
def test_invalid_rest_link(headers):
    with pytest.raises(IncompleteReadError):
        next_link(headers)


def test_rest_fails_closed_on_truncation_repeated_or_untrusted_next():
    client = GitHubClient()
    original_request = client.request
    client.request = Mock(return_value=([], [f'<{API}/items>; rel="next"']))
    with pytest.raises(IncompleteReadError, match="Repeated"):
        client.rest_list("items")
    client.request = Mock(side_effect=[([], [f'<{API}/items?page=2>; rel="next"']), (None, [])])
    with pytest.raises(IncompleteReadError, match="Incomplete"):
        client.rest_list("items")
    client.request = original_request
    with pytest.raises(IncompleteReadError, match="Unsafe"):
        client.request("GET", "https://example.invalid/items")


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
    client.request = Mock(return_value=({"data": {"complete": "looking"}, "errors": [{"message": "partial"}]}, []))
    with pytest.raises(IncompleteReadError, match="partial"):
        client.graphql("query { complete }")


def test_read_only_transport_blocks_mutation_methods():
    client = GitHubClient()
    client.request = Mock()
    with pytest.raises(IncompleteReadError, match="disabled"):
        client.graphql("mutation { archiveProjectV2Item }")
    with pytest.raises(IncompleteReadError, match="disabled"):
        client.rest_write("POST", "repos/o/r/issues", {})
    client.request.assert_not_called()


@pytest.mark.parametrize(("status", "allowed"), [(204, True), (404, False), (200, None), (403, None)])
def test_can_assign_checks_rest_status(monkeypatch, status, allowed):
    command = Mock(return_value=CompletedProcess([], int(status >= 400),
                                                 f"HTTP/2.0 {status}\r\n\r\n".encode(), b""))
    monkeypatch.setattr("dash_roadmap.github_client.subprocess.run", command)
    client = GitHubClient()
    if allowed is None:
        with pytest.raises(IncompleteReadError, match=str(status)):
            client.can_assign("dashpay/platform", "Alice")
    else:
        assert client.can_assign("dashpay/platform", "Alice") is allowed
    assert command.call_args.args[0] == ["gh", "api", "--hostname", "github.com", "--method", "GET", "--include",
                                         "--", "repos/dashpay/platform/assignees/Alice"]
