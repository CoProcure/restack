from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class PullRequest:
    number: int
    branch: str
    base_branch: str
    author_login: str


@dataclass(frozen=True)
class MergeQueueEvent:
    removed: bool
    created_at: datetime


class GitHub:
    def _gh(self, *args: str) -> str:
        result = subprocess.run(
            ["gh", *args], capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            raise RuntimeError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
        return result.stdout

    def open_pull_requests(self) -> list[PullRequest]:
        rows = json.loads(
            self._gh(
                "pr",
                "list",
                "--state",
                "open",
                "--limit",
                "300",
                "--json",
                "number,headRefName,baseRefName,author",
            )
        )
        return [
            PullRequest(
                number=row["number"],
                branch=row["headRefName"],
                base_branch=row["baseRefName"],
                author_login=row["author"]["login"],
            )
            for row in rows
        ]

    def final_head_sha(self, pr_number: int) -> str:
        return json.loads(
            self._gh("pr", "view", str(pr_number), "--json", "headRefOid")
        )["headRefOid"]

    def recently_merged_head_shas(self) -> list[str]:
        rows = json.loads(
            self._gh(
                "pr",
                "list",
                "--state",
                "merged",
                "--search",
                "sort:updated-desc",
                "--limit",
                "100",
                "--json",
                "headRefOid",
            )
        )
        return [row["headRefOid"] for row in rows]

    def merged_pull_request_number(self, sha: str) -> int | None:
        output = self._gh(
            "api",
            f"repos/{{owner}}/{{repo}}/commits/{sha}/pulls",
            "--jq",
            "[.[] | select(.merged_at != null)][0].number // empty",
        ).strip()
        return int(output) if output else None

    def user_id(self, login: str) -> int:
        return int(self._gh("api", f"users/{login}", "--jq", ".id").strip())

    def latest_comment_body(self, pr_number: int) -> str:
        return self._gh(
            "pr",
            "view",
            str(pr_number),
            "--json",
            "comments",
            "--jq",
            '.comments[-1].body // ""',
        ).strip()

    def comment(self, pr_number: int, body: str) -> None:
        self._gh("pr", "comment", str(pr_number), "--body", body)

    def retarget(self, pr_number: int, base_branch: str) -> None:
        self._gh("pr", "edit", str(pr_number), "--base", base_branch)

    def _graphql(self, query: str, **variables: str | int) -> dict:
        arguments = ["api", "graphql", "-f", f"query={query}"]
        for name, value in variables.items():
            arguments += ["-F", f"{name}={value}"]
        return json.loads(self._gh(*arguments))["data"]

    def latest_merge_queue_event(self, pr_number: int) -> MergeQueueEvent | None:
        data = self._graphql(
            """
            query($owner: String!, $repo: String!, $number: Int!) {
              repository(owner: $owner, name: $repo) {
                pullRequest(number: $number) {
                  timelineItems(
                    last: 1
                    itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]
                  ) {
                    nodes {
                      __typename
                      ... on AddedToMergeQueueEvent { createdAt }
                      ... on RemovedFromMergeQueueEvent { createdAt }
                    }
                  }
                }
              }
            }
            """,
            owner="{owner}",
            repo="{repo}",
            number=pr_number,
        )
        nodes = data["repository"]["pullRequest"]["timelineItems"]["nodes"]
        if not nodes:
            return None
        return MergeQueueEvent(
            removed=nodes[0]["__typename"] == "RemovedFromMergeQueueEvent",
            created_at=datetime.fromisoformat(nodes[0]["createdAt"]),
        )

    def is_in_merge_queue(self, pr_number: int) -> bool:
        data = self._graphql(
            """
            query($owner: String!, $repo: String!, $number: Int!) {
              repository(owner: $owner, name: $repo) {
                pullRequest(number: $number) { isInMergeQueue }
              }
            }
            """,
            owner="{owner}",
            repo="{repo}",
            number=pr_number,
        )
        return data["repository"]["pullRequest"]["isInMergeQueue"]

    def enqueue(self, pr_number: int, head_sha: str) -> None:
        data = self._graphql(
            """
            query($owner: String!, $repo: String!, $number: Int!) {
              repository(owner: $owner, name: $repo) {
                pullRequest(number: $number) { id }
              }
            }
            """,
            owner="{owner}",
            repo="{repo}",
            number=pr_number,
        )
        self._graphql(
            """
            mutation($id: ID!, $head: GitObjectID!) {
              enqueuePullRequest(input: {pullRequestId: $id, expectedHeadOid: $head}) {
                clientMutationId
              }
            }
            """,
            id=data["repository"]["pullRequest"]["id"],
            head=head_sha,
        )
