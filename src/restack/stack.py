from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from restack.config import RestackConfig
from restack.git import REMOTE, Git
from restack.github import GitHub, MergeQueueEvent, PullRequest
from restack.migrations import CollidingPullRequests, MigrationRenumbers

logger = logging.getLogger("restack")


@dataclass
class MergeQueueRequeue:
    """GitHub drops a pull request from the merge queue when a colliding migration fails the queue's checks, and does not re-add it after the branch is fixed."""

    git: Git
    github: GitHub
    pull_request: PullRequest
    old_head: str
    new_head: str
    dry_run: bool = False

    @cached_property
    def latest_event(self) -> MergeQueueEvent | None:
        return self.github.latest_merge_queue_event(self.pull_request.number)

    @cached_property
    def removed_since_old_head(self) -> bool:
        event = self.latest_event
        return (
            event is not None
            and event.removed
            and event.created_at > self.git.committed_at(self.old_head)
        )

    def run(self) -> None:
        number = self.pull_request.number
        try:
            if not self.removed_since_old_head:
                logger.info(
                    f"#{number}: not re-enqueuing, it was not removed from the queue"
                )
                return
            if self.dry_run:
                logger.info(f"#{number}: dry run, would re-enqueue")
                return
            self.github.enqueue(number, self.new_head)
            logger.info(f"#{number}: re-enqueued after renumbering")
        except RuntimeError as error:
            logger.warning(f"#{number}: could not re-enqueue: {error}")
            if not self.dry_run:
                self.github.comment(
                    number,
                    "Migrations were renumbered and pushed, but this pull request "
                    "could not be added back to the merge queue automatically. "
                    "It is ready to re-queue.",
                )


@dataclass
class Restack:
    git: Git
    github: GitHub
    config: RestackConfig
    pull_request: PullRequest
    old_base: str
    new_base: str
    dry_run: bool = False
    renumbered: bool = field(default=False, init=False)

    @property
    def branch(self) -> str:
        return self.pull_request.branch

    @cached_property
    def start_sha(self) -> str:
        return self.git.rev_parse(f"{REMOTE}/{self.branch}")

    @cached_property
    def committer_env(self) -> dict[str, str]:
        login = self.pull_request.author_login
        identity = f"{self.github.user_id(login)}+{login}@users.noreply.github.com"
        return {
            "GIT_COMMITTER_NAME": login,
            "GIT_COMMITTER_EMAIL": identity,
            "GIT_AUTHOR_NAME": login,
            "GIT_AUTHOR_EMAIL": identity,
        }

    def run(self) -> str | None:
        logger.info(
            f"{self.branch}: rebasing {self.start_sha[:10]} onto {self.new_base[:10]}"
            f" (old base {self.old_base[:10]})"
        )
        with tempfile.TemporaryDirectory(prefix="restack-") as parent:
            worktree = Path(parent) / "worktree"
            self.git.run("worktree", "add", "--detach", str(worktree), self.start_sha)
            try:
                return self._restack_in(worktree)
            finally:
                self.git.run(
                    "worktree", "remove", "--force", str(worktree), check=False
                )
                self.git.run("worktree", "prune", check=False)

    def _restack_in(self, worktree: Path) -> str | None:
        rebase = self.git.execute(
            "-c",
            "rebase.updateRefs=false",
            "-c",
            "rebase.autoStash=false",
            "rebase",
            "--onto",
            self.new_base,
            self.old_base,
            cwd=worktree,
            env=self.committer_env,
        )
        if rebase.returncode != 0:
            self._abandon_conflicted_rebase(worktree, rebase.stderr)
            return None

        self.renumbered = MigrationRenumbers(
            worktree=worktree,
            base=self.new_base,
            git=self.git,
            config=self.config,
        ).apply(self.committer_env)
        new_head = self.git.run("rev-parse", "HEAD", cwd=worktree)
        if new_head == self.start_sha:
            logger.info(f"{self.branch}: already up to date")
            return new_head
        if self.dry_run:
            logger.info(f"{self.branch}: dry run, would push {new_head[:10]}")
            self._requeue(new_head)
            return new_head
        pushed_head = self._push(worktree, new_head)
        if pushed_head:
            self._requeue(pushed_head)
        return pushed_head

    def _requeue(self, new_head: str) -> None:
        if self.renumbered and self.config.requeue_merge_queue:
            MergeQueueRequeue(
                git=self.git,
                github=self.github,
                pull_request=self.pull_request,
                old_head=self.start_sha,
                new_head=new_head,
                dry_run=self.dry_run,
            ).run()

    def _abandon_conflicted_rebase(self, worktree: Path, rebase_stderr: str) -> None:
        conflicted = self.git.run(
            "diff", "--name-only", "--diff-filter=U", cwd=worktree, check=False
        ).splitlines()
        self.git.run("rebase", "--abort", cwd=worktree, check=False)
        if not conflicted:
            logger.info(
                f"{self.branch}: rebase failed without conflicts: {rebase_stderr.strip()}"
            )
            return
        logger.info(f"{self.branch}: rebase conflicts in {', '.join(conflicted)}")
        if self.dry_run:
            return
        listing = "\n".join(f"- `{path}`" for path in conflicted)
        body = (
            f"Automatic restack stopped on conflicts in:\n\n{listing}\n\n"
            "Nothing was pushed. Rebase this branch manually."
        )
        if self.github.latest_comment_body(self.pull_request.number) != body:
            self.github.comment(self.pull_request.number, body)

    def _push(self, worktree: Path, new_head: str) -> str | None:
        pushed = self.git.execute(
            "push",
            f"--force-with-lease={self.branch}:{self.start_sha}",
            REMOTE,
            f"HEAD:refs/heads/{self.branch}",
            cwd=worktree,
        )
        if pushed.returncode == 0:
            return new_head
        if "[rejected]" not in pushed.stderr:
            raise RuntimeError(f"{self.branch}: push failed: {pushed.stderr.strip()}")
        logger.info(
            f"{self.branch}: push refused because the remote branch moved ({pushed.stderr.strip()})"
        )
        return None


@dataclass(frozen=True)
class DescendantBranches:
    git: Git
    config: RestackConfig
    pull_requests: list[PullRequest]
    old_head: str
    ancestor_heads: tuple[str, ...] = ()

    @cached_property
    def bases(self) -> dict[int, str]:
        bases = {}
        for pr in self.pull_requests:
            head = self._remote_head(pr)
            if head is None or self.git.is_ancestor(head, self.old_head):
                continue
            base = self.git.run("merge-base", self.old_head, head, check=False)
            if base and not any(
                self.git.is_ancestor(base, excluded)
                for excluded in (
                    f"{REMOTE}/{self.config.main_branch}",
                    *self.ancestor_heads,
                )
            ):
                bases[pr.number] = base
        return bases

    @cached_property
    def heads(self) -> dict[int, str]:
        return {
            pr.number: self.git.rev_parse(f"{REMOTE}/{pr.branch}")
            for pr in self.pull_requests
            if pr.number in self.bases
        }

    @cached_property
    def children(self) -> list[PullRequest]:
        return [
            pr
            for pr in self.pull_requests
            if pr.number in self.heads and not self._has_branch_beneath(pr)
        ]

    def _remote_head(self, pr: PullRequest) -> str | None:
        ref = f"{REMOTE}/{pr.branch}"
        return (
            self.git.rev_parse(ref)
            if self.git.succeeds("rev-parse", "--verify", ref)
            else None
        )

    def _has_branch_beneath(self, pull_request: PullRequest) -> bool:
        head = self.heads[pull_request.number]
        return any(
            other.number != pull_request.number
            and other.number in self.heads
            and self.heads[other.number] != head
            and (
                self.git.is_ancestor(self.heads[other.number], head)
                or pull_request.base_branch == other.branch
            )
            for other in self.pull_requests
        )


@dataclass
class StackRestacker:
    git: Git
    github: GitHub
    config: RestackConfig
    dry_run: bool = False
    failed_branches: list[str] = field(default_factory=list)

    @cached_property
    def open_pull_requests(self) -> list[PullRequest]:
        return self.github.open_pull_requests()

    @cached_property
    def merged_head_shas(self) -> list[str]:
        return [
            sha
            for sha in self.github.recently_merged_head_shas()
            if self.git.succeeds("cat-file", "-e", f"{sha}^{{commit}}")
        ]

    def restack_merged(self, pr_number: int) -> None:
        self.git.fetch()
        self._restack_descendants(
            old_head=self.github.final_head_sha(pr_number),
            new_head=self.git.rev_parse(f"{REMOTE}/{self.config.main_branch}"),
            retarget=True,
            skip={pr_number},
            ancestor_heads=(),
        )

    def restack_pushed(self, before: str, after: str, collisions: str = "auto") -> None:
        for sha in self.git.run("rev-list", "--reverse", f"{before}..{after}").split():
            try:
                number = self.github.merged_pull_request_number(sha)
                if number is not None:
                    self.restack_merged(number)
            except Exception:
                logger.exception(f"{sha[:10]}: restack failed")
                self.failed_branches.append(sha)
        if collisions == "always" or (
            collisions == "auto" and self._migrations_changed(before, after)
        ):
            self.restack_collisions()

    def _migrations_changed(self, before: str, after: str) -> bool:
        migrations_dirs = [app.migrations_dir for app in self.config.apps]
        return bool(migrations_dirs) and not self.git.succeeds(
            "diff", "--quiet", before, after, "--", *migrations_dirs
        )

    def restack_collisions(self) -> None:
        self.git.fetch()
        collisions = CollidingPullRequests(
            git=self.git, config=self.config, pull_requests=self.open_pull_requests
        )
        for pull_request in collisions.pull_requests_with_collisions:
            self.restack_branch(pull_request.branch)

    def restack_branch(self, branch: str, onto: str | None = None) -> None:
        self.git.fetch()
        pull_request = self._pull_request_for(branch)
        old_head = self.git.rev_parse(f"{REMOTE}/{branch}")
        open_base = None if onto else self._open_base_branch(pull_request)
        new_base = self.git.rev_parse(
            onto or f"{REMOTE}/{open_base or self.config.main_branch}"
        )
        old_base = (
            self.git.run("merge-base", new_base, old_head)
            if open_base
            else self._old_base_for(old_head, new_base)
        )
        new_head = self._restack(pull_request, old_base, new_base)
        if new_head:
            self._restack_descendants(
                old_head=old_head,
                new_head=new_head,
                retarget=False,
                skip={pull_request.number},
                ancestor_heads=(old_base,),
            )

    def restack_dequeued(self, branch: str) -> None:
        self.git.fetch()
        pull_request = self._open_pull_request(branch)
        if pull_request is None:
            logger.info(f"{branch}: no open pull request, nothing to restack")
            return
        if not self._needs_restack_after_dequeue(pull_request):
            logger.info(
                f"{branch}: not restacking, its migrations do not collide with"
                f" {self.config.main_branch} and it is not stacked on a merged pull request"
            )
            return
        self.restack_branch(branch)

    def _needs_restack_after_dequeue(self, pull_request: PullRequest) -> bool:
        collisions = CollidingPullRequests(
            git=self.git, config=self.config, pull_requests=[pull_request]
        )
        if collisions.pull_requests_with_collisions:
            return True
        head = self.git.rev_parse(f"{REMOTE}/{pull_request.branch}")
        return (
            pull_request.base_branch == self.config.main_branch
            and self._merged_parent_base(head) is not None
        )

    def _open_base_branch(self, pull_request: PullRequest) -> str | None:
        if self._open_pull_request(pull_request.base_branch):
            return pull_request.base_branch
        return None

    def _restack(
        self, pull_request: PullRequest, old_base: str, new_base: str
    ) -> str | None:
        try:
            if self.github.is_in_merge_queue(pull_request.number):
                logger.info(
                    f"{pull_request.branch}: skipped, #{pull_request.number} is in the"
                    " merge queue and a queued branch cannot be updated"
                )
                return None
            return Restack(
                git=self.git,
                github=self.github,
                config=self.config,
                pull_request=pull_request,
                old_base=old_base,
                new_base=new_base,
                dry_run=self.dry_run,
            ).run()
        except Exception:
            logger.exception(f"{pull_request.branch}: restack failed")
            self.failed_branches.append(pull_request.branch)
            return None

    def _open_pull_request(self, branch: str) -> PullRequest | None:
        return next((pr for pr in self.open_pull_requests if pr.branch == branch), None)

    def _pull_request_for(self, branch: str) -> PullRequest:
        pull_request = self._open_pull_request(branch)
        if pull_request is None:
            raise SystemExit(f"No open pull request for branch {branch}")
        return pull_request

    def _old_base_for(self, branch_head: str, new_base: str) -> str:
        return self._merged_parent_base(branch_head) or self.git.run(
            "merge-base", new_base, branch_head
        )

    def _merged_parent_base(self, branch_head: str) -> str | None:
        main = f"{REMOTE}/{self.config.main_branch}"
        bases = []
        for sha in self.merged_head_shas:
            base = self.git.run("merge-base", sha, branch_head, check=False)
            if base and not self.git.is_ancestor(base, main):
                bases.append(base)
        for base in bases:
            if all(self.git.is_ancestor(other, base) for other in bases):
                return base
        return None

    def _restack_descendants(
        self,
        old_head: str,
        new_head: str,
        retarget: bool,
        skip: set[int],
        ancestor_heads: tuple[str, ...],
    ) -> None:
        descendants = DescendantBranches(
            git=self.git,
            config=self.config,
            pull_requests=[
                pr for pr in self.open_pull_requests if pr.number not in skip
            ],
            old_head=old_head,
            ancestor_heads=ancestor_heads,
        )
        for pull_request in descendants.children:
            restacked_head = self._restack(
                pull_request, descendants.bases[pull_request.number], new_head
            )
            if restacked_head is None:
                continue
            if retarget and pull_request.base_branch != self.config.main_branch:
                self._retarget(pull_request)
            self._restack_descendants(
                old_head=descendants.heads[pull_request.number],
                new_head=restacked_head,
                retarget=False,
                skip=skip | {pull_request.number},
                ancestor_heads=(*ancestor_heads, old_head),
            )

    def _retarget(self, pull_request: PullRequest) -> None:
        if self.dry_run:
            logger.info(
                f"#{pull_request.number}: dry run, would retarget to {self.config.main_branch}"
            )
            return
        self.github.retarget(pull_request.number, self.config.main_branch)
