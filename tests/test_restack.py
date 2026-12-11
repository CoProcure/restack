import json
import subprocess
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

import restack
import restack.cli

AUTHOR_LOGIN = "octocat"
AUTHOR_ID = 4242
NOREPLY_EMAIL = f"{AUTHOR_ID}+{AUTHOR_LOGIN}@users.noreply.github.com"
BILLING_MIGRATION_TEMPLATE = """from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "{billing_dependency}"),
        ("shop", "{shop_dependency}"),
    ]
    operations = []
"""
MIGRATION_TEMPLATE = """from django.db import migrations


def touch_suppliers(apps, schema_editor):
    apps.get_model("shop", "Product")


class Migration(migrations.Migration):
    dependencies = [
        (
            "shop",
            "{dependency}",
        ),
    ]
    operations = []
"""


@dataclass
class FakeGitHub:
    pull_requests: list = field(default_factory=list)
    final_heads: dict = field(default_factory=dict)
    comments: list = field(default_factory=list)
    retargeted: list = field(default_factory=list)
    queue_events: dict = field(default_factory=dict)
    enqueued: list = field(default_factory=list)
    enqueue_error: str | None = None
    queued: set = field(default_factory=set)
    merged_numbers: dict = field(default_factory=dict)

    def open_pull_requests(self):
        return self.pull_requests

    def merged_pull_request_number(self, sha):
        return self.merged_numbers.get(sha)

    def final_head_sha(self, pr_number):
        return self.final_heads[pr_number]

    def recently_merged_head_shas(self):
        return list(self.final_heads.values())

    def user_id(self, login):
        return AUTHOR_ID

    def latest_comment_body(self, pr_number):
        bodies = [body for number, body in self.comments if number == pr_number]
        return bodies[-1] if bodies else ""

    def comment(self, pr_number, body):
        self.comments.append((pr_number, body))

    def retarget(self, pr_number, base_branch):
        self.retargeted.append((pr_number, base_branch))

    def latest_merge_queue_event(self, pr_number):
        return self.queue_events.get(pr_number)

    def is_in_merge_queue(self, pr_number):
        return pr_number in self.queued

    def enqueue(self, pr_number, head_sha):
        if self.enqueue_error:
            raise RuntimeError(self.enqueue_error)
        self.enqueued.append((pr_number, head_sha))


@dataclass
class StackRepo:
    root: Path
    github: FakeGitHub = field(default_factory=FakeGitHub)
    next_number: int = 1

    def __post_init__(self):
        self.remote = self.root / "remote.git"
        self.clone = self.root / "clone"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", self.remote],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "clone", self.remote, self.clone], check=True, capture_output=True
        )
        self.git("checkout", "-b", "main")
        self.commit("README", "base", "base commit")
        self.git("push", "origin", "main")

    @property
    def config(self):
        return restack.RestackConfig(repo_root=self.clone, migration_apps=())

    def git(self, *args, cwd=None):
        result = subprocess.run(
            ["git", *args],
            cwd=cwd or self.clone,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def commit(self, path, content, message):
        target = self.clone / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        self.git("add", path)
        self.git("commit", "-m", message)

    def open_pr(self, branch, parent=None):
        self.git("checkout", "-b", branch, parent or "main")
        number = self.next_number
        self.next_number += 1
        self.github.pull_requests.append(
            restack.PullRequest(
                number=number,
                branch=branch,
                base_branch=parent or "main",
                author_login=AUTHOR_LOGIN,
            )
        )
        return number

    def push(self, branch):
        self.git("push", "origin", branch)

    def advance_main(self):
        self.git("checkout", "main")
        self.commit("main.txt", "main", "main moved on")
        self.push("main")

    def retarget_to_main(self, branch):
        self.github.pull_requests = [
            replace(pr, base_branch="main") if pr.branch == branch else pr
            for pr in self.github.pull_requests
        ]

    def squash_merge(self, branch, pr_number, message):
        self.github.final_heads[pr_number] = self.git("rev-parse", branch)
        self.git("checkout", "main")
        self.git("merge", "--squash", branch)
        self.git("commit", "-m", message)
        self.git("push", "origin", "main")
        self.git("push", "origin", "--delete", branch)
        self.github.pull_requests = [
            p for p in self.github.pull_requests if p.number != pr_number
        ]

    def restacker(self):
        return restack.StackRestacker(
            git=restack.Git(self.clone), github=self.github, config=self.config
        )

    def remote_subjects(self, branch):
        return self.git(
            "log", "--format=%s", f"main..{branch}", cwd=self.remote
        ).splitlines()

    def remote_head(self, branch):
        return self.git("rev-parse", branch, cwd=self.remote)

    def remote_files(self, branch, directory):
        listing = self.git(
            "ls-tree", "--name-only", branch, f"{directory}/", cwd=self.remote
        )
        return sorted(Path(line).name for line in listing.splitlines())

    def remote_file(self, branch, path):
        return self.git("show", f"{branch}:{path}", cwd=self.remote)


@pytest.fixture(autouse=True)
def git_identity(monkeypatch):
    for key, value in {
        "GIT_AUTHOR_NAME": "Original Author",
        "GIT_AUTHOR_EMAIL": "author@example.com",
        "GIT_COMMITTER_NAME": "Original Author",
        "GIT_COMMITTER_EMAIL": "author@example.com",
    }.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def stack_repo(tmp_path):
    return StackRepo(root=tmp_path)


def build_parent_and_child(stack_repo):
    parent = stack_repo.open_pr("parent")
    stack_repo.commit("parent.txt", "parent", "parent work")
    stack_repo.push("parent")
    stack_repo.open_pr("child", parent="parent")
    stack_repo.commit("child.txt", "child", "child work")
    stack_repo.push("child")
    return parent


def test_restack_merged_replays_each_stacked_branch_without_merge_commits(stack_repo):
    parent = build_parent_and_child(stack_repo)
    stack_repo.open_pr("grandchild", parent="child")
    stack_repo.commit("grandchild.txt", "grandchild", "grandchild work")
    stack_repo.push("grandchild")
    stack_repo.squash_merge("parent", parent, "parent squashed")

    stack_repo.restacker().restack_merged(parent)

    assert stack_repo.remote_subjects("child") == ["child work"]
    assert stack_repo.remote_subjects("grandchild") == ["grandchild work", "child work"]
    assert (
        stack_repo.git(
            "log", "--merges", "--format=%h", "main..grandchild", cwd=stack_repo.remote
        )
        == ""
    )
    assert (
        stack_repo.git("log", "-1", "--format=%ce", "child", cwd=stack_repo.remote)
        == NOREPLY_EMAIL
    )
    assert (
        stack_repo.git("log", "-1", "--format=%ae", "child", cwd=stack_repo.remote)
        == "author@example.com"
    )
    assert stack_repo.github.retargeted == [(2, "main")]


def test_restack_merged_finds_child_cut_before_parent_got_more_commits(stack_repo):
    parent = build_parent_and_child(stack_repo)
    stack_repo.git("checkout", "parent")
    stack_repo.commit("parent_late.txt", "late", "parent review fix")
    stack_repo.push("parent")
    stack_repo.squash_merge("parent", parent, "parent squashed")

    stack_repo.restacker().restack_merged(parent)

    assert stack_repo.remote_subjects("child") == ["child work"]
    assert stack_repo.github.retargeted == [(2, "main")]


def test_restack_branch_replays_only_own_commits_when_parent_already_squash_merged(
    stack_repo,
):
    parent = build_parent_and_child(stack_repo)
    stack_repo.squash_merge("parent", parent, "parent squashed")
    stack_repo.retarget_to_main("child")

    stack_repo.restacker().restack_branch("child")

    assert stack_repo.remote_subjects("child") == ["child work"]
    assert stack_repo.github.retargeted == []


def test_restack_conflict_pushes_nothing_and_comments_once_with_files(stack_repo):
    stack_repo.commit("shared.txt", "original", "add shared file")
    stack_repo.push("main")
    parent = build_parent_and_child(stack_repo)
    stack_repo.git("checkout", "child")
    stack_repo.commit("shared.txt", "child edit", "child edits shared")
    stack_repo.push("child")
    child_head_before = stack_repo.remote_head("child")
    stack_repo.squash_merge("parent", parent, "parent squashed")
    stack_repo.commit("shared.txt", "main edit", "main edits shared")
    stack_repo.push("main")

    stack_repo.restacker().restack_merged(parent)
    stack_repo.restacker().restack_merged(parent)

    assert stack_repo.remote_head("child") == child_head_before
    assert len(stack_repo.github.comments) == 1
    assert "shared.txt" in stack_repo.github.comments[0][1]
    assert stack_repo.git("worktree", "list", "--porcelain").count("worktree ") == 1


def test_restack_continues_past_a_failing_branch_and_records_it(
    stack_repo, monkeypatch
):
    parent = build_parent_and_child(stack_repo)
    stack_repo.open_pr("sibling", parent="parent")
    stack_repo.commit("sibling.txt", "sibling", "sibling work")
    stack_repo.push("sibling")
    stack_repo.squash_merge("parent", parent, "parent squashed")
    original_run = restack.Restack.run

    def run_unless_child(self):
        if self.branch == "child":
            raise RuntimeError("Migration dependency cycle")
        return original_run(self)

    monkeypatch.setattr(restack.Restack, "run", run_unless_child)
    restacker = stack_repo.restacker()

    restacker.restack_merged(parent)

    assert restacker.failed_branches == ["child"]
    assert stack_repo.remote_subjects("sibling") == ["sibling work"]


def add_migrations_pr(stack_repo, branch):
    stack_repo.open_pr(branch)
    stack_repo.commit(
        "shop/migrations/0003_first.py",
        MIGRATION_TEMPLATE.format(dependency="0002_base"),
        "add first migration",
    )
    stack_repo.commit(
        "shop/migrations/0004_second.py",
        MIGRATION_TEMPLATE.format(dependency="0003_first"),
        "add second migration",
    )
    stack_repo.commit(
        "config/settings.py",
        'MIGRATION_LINTER_OPTIONS = {"ignore_name": ["0004_second"]}\n',
        "ignore second migration",
    )
    stack_repo.push(branch)


@pytest.fixture
def migration_repo(stack_repo):
    for app in ("shop", "billing"):
        stack_repo.commit(f"{app}/migrations/__init__.py", "", "migrations package")
        stack_repo.commit(
            f"{app}/migrations/0001_initial.py",
            MIGRATION_TEMPLATE.format(dependency="0000_none"),
            "initial migration",
        )
        stack_repo.commit(
            f"{app}/migrations/0002_base.py",
            MIGRATION_TEMPLATE.format(dependency="0001_initial"),
            "base migration",
        )
    stack_repo.push("main")
    return stack_repo


def test_restack_branch_renumbers_colliding_migrations_and_keeps_internal_dependency(
    migration_repo,
):
    add_migrations_pr(migration_repo, "feature")
    migration_repo.git("checkout", "main")
    migration_repo.commit(
        "shop/migrations/0003_landed.py",
        MIGRATION_TEMPLATE.format(dependency="0002_base"),
        "landed migration",
    )
    migration_repo.push("main")

    migration_repo.restacker().restack_branch("feature")

    assert migration_repo.remote_files("feature", "shop/migrations") == [
        "0001_initial.py",
        "0002_base.py",
        "0003_landed.py",
        "0004_first.py",
        "0005_second.py",
        "__init__.py",
    ]
    assert '"0003_landed"' in migration_repo.remote_file(
        "feature", "shop/migrations/0004_first.py"
    )
    assert 'get_model("shop", "Product")' in migration_repo.remote_file(
        "feature", "shop/migrations/0004_first.py"
    )
    assert '"0004_first"' in migration_repo.remote_file(
        "feature", "shop/migrations/0005_second.py"
    )
    assert '"0005_second"' in migration_repo.remote_file(
        "feature", "config/settings.py"
    )
    assert (
        migration_repo.remote_subjects("feature")[0]
        == migration_repo.config.renumber_commit_message
    )


def test_restack_branch_renumbers_added_migrations_that_share_a_suffix(migration_repo):
    migration_repo.open_pr("feature")
    migration_repo.commit(
        "shop/migrations/0003_alter_thing.py",
        MIGRATION_TEMPLATE.format(dependency="0002_base"),
        "add first migration",
    )
    migration_repo.commit(
        "shop/migrations/0004_alter_thing.py",
        MIGRATION_TEMPLATE.format(dependency="0003_alter_thing"),
        "add second migration",
    )
    migration_repo.push("feature")
    migration_repo.git("checkout", "main")
    migration_repo.commit(
        "shop/migrations/0003_landed.py",
        MIGRATION_TEMPLATE.format(dependency="0002_base"),
        "landed migration",
    )
    migration_repo.push("main")

    migration_repo.restacker().restack_branch("feature")

    assert migration_repo.remote_files("feature", "shop/migrations") == [
        "0001_initial.py",
        "0002_base.py",
        "0003_landed.py",
        "0004_alter_thing.py",
        "0005_alter_thing.py",
        "__init__.py",
    ]
    assert '"0004_alter_thing"' in migration_repo.remote_file(
        "feature", "shop/migrations/0005_alter_thing.py"
    )


def test_restack_branch_leaves_non_colliding_migrations_alone(migration_repo):
    add_migrations_pr(migration_repo, "feature")
    migration_repo.git("checkout", "main")
    migration_repo.commit("unrelated.txt", "unrelated", "unrelated change")
    migration_repo.push("main")

    migration_repo.restacker().restack_branch("feature")

    assert migration_repo.remote_files("feature", "shop/migrations") == [
        "0001_initial.py",
        "0002_base.py",
        "0003_first.py",
        "0004_second.py",
        "__init__.py",
    ]
    assert (
        migration_repo.config.renumber_commit_message
        not in migration_repo.remote_subjects("feature")
    )


def test_restack_collisions_renumbers_only_pull_requests_with_colliding_migrations(
    migration_repo,
):
    add_migrations_pr(migration_repo, "colliding")
    migration_repo.git("checkout", "main")
    migration_repo.open_pr("billing_colliding")
    migration_repo.commit(
        "billing/migrations/0003_extra.py",
        BILLING_MIGRATION_TEMPLATE.format(
            billing_dependency="0002_base", shop_dependency="0002_base"
        ),
        "add billing migration",
    )
    migration_repo.push("billing_colliding")
    migration_repo.git("checkout", "main")
    migration_repo.open_pr("bystander")
    migration_repo.commit("bystander.txt", "bystander", "bystander change")
    migration_repo.push("bystander")
    migration_repo.git("checkout", "main")
    migration_repo.commit(
        "shop/migrations/0003_landed.py",
        MIGRATION_TEMPLATE.format(dependency="0002_base"),
        "landed migration",
    )
    migration_repo.commit(
        "billing/migrations/0003_landed.py",
        BILLING_MIGRATION_TEMPLATE.format(
            billing_dependency="0002_base", shop_dependency="0002_base"
        ),
        "landed billing migration",
    )
    migration_repo.push("main")
    bystander_head = migration_repo.remote_head("bystander")

    migration_repo.restacker().restack_collisions()

    assert "0004_first.py" in migration_repo.remote_files(
        "colliding", "shop/migrations"
    )
    assert "0004_extra.py" in migration_repo.remote_files(
        "billing_colliding", "billing/migrations"
    )
    assert migration_repo.remote_head("bystander") == bystander_head


def test_restack_branch_renumbers_every_app_and_points_cross_app_dependency_at_new_name(
    migration_repo,
):
    migration_repo.open_pr("feature")
    migration_repo.commit(
        "shop/migrations/0003_shop_change.py",
        MIGRATION_TEMPLATE.format(dependency="0002_base"),
        "add shop migration",
    )
    migration_repo.commit(
        "billing/migrations/0003_billing_change.py",
        BILLING_MIGRATION_TEMPLATE.format(
            billing_dependency="0002_base", shop_dependency="0003_shop_change"
        ),
        "add billing migration",
    )
    migration_repo.push("feature")
    migration_repo.git("checkout", "main")
    migration_repo.commit(
        "shop/migrations/0003_landed.py",
        MIGRATION_TEMPLATE.format(dependency="0002_base"),
        "landed shop migration",
    )
    migration_repo.commit(
        "billing/migrations/0003_landed.py",
        BILLING_MIGRATION_TEMPLATE.format(
            billing_dependency="0002_base", shop_dependency="0002_base"
        ),
        "landed billing migration",
    )
    migration_repo.push("main")

    migration_repo.restacker().restack_branch("feature")

    assert migration_repo.remote_files("feature", "shop/migrations") == [
        "0001_initial.py",
        "0002_base.py",
        "0003_landed.py",
        "0004_shop_change.py",
        "__init__.py",
    ]
    assert migration_repo.remote_files("feature", "billing/migrations") == [
        "0001_initial.py",
        "0002_base.py",
        "0003_landed.py",
        "0004_billing_change.py",
        "__init__.py",
    ]
    billing_change = migration_repo.remote_file(
        "feature", "billing/migrations/0004_billing_change.py"
    )
    assert '("shop", "0004_shop_change")' in billing_change
    assert '("billing", "0003_landed")' in billing_change
    assert (
        migration_repo.remote_subjects("feature").count(
            migration_repo.config.renumber_commit_message
        )
        == 1
    )


def test_discovery_finds_every_app_with_migrations_and_skips_vendored_folders(
    migration_repo,
):
    migration_repo.commit(
        ".venv/lib/site-packages/thirdparty/migrations/0001_initial.py",
        "",
        "vendored migrations",
    )

    assert [app.label for app in migration_repo.config.apps] == ["billing", "shop"]


def test_restack_refuses_push_when_remote_branch_moved_after_start(stack_repo, caplog):
    parent = build_parent_and_child(stack_repo)
    stack_repo.squash_merge("parent", parent, "parent squashed")
    git = restack.Git(stack_repo.clone)
    git.fetch()
    operation = restack.Restack(
        git=git,
        github=stack_repo.github,
        config=stack_repo.config,
        pull_request=stack_repo.github.pull_requests[0],
        old_base=stack_repo.github.final_heads[parent],
        new_base=git.rev_parse("origin/main"),
    )
    assert operation.start_sha == stack_repo.remote_head("child")
    stack_repo.git("checkout", "child")
    stack_repo.commit("late.txt", "late", "late push from the author")
    stack_repo.push("child")
    late_head = stack_repo.remote_head("child")

    with caplog.at_level("INFO"):
        result = operation.run()

    assert result is None
    assert stack_repo.remote_head("child") == late_head
    assert "remote branch moved" in caplog.text


BEFORE_ANY_COMMIT = datetime(2000, 1, 1, tzinfo=UTC)
AFTER_ANY_COMMIT = datetime(2999, 1, 1, tzinfo=UTC)


def collide_with_main(migration_repo, branch):
    add_migrations_pr(migration_repo, branch)
    migration_repo.git("checkout", "main")
    migration_repo.commit(
        "shop/migrations/0003_landed.py",
        MIGRATION_TEMPLATE.format(dependency="0002_base"),
        "landed migration",
    )
    migration_repo.push("main")


@pytest.mark.parametrize(
    "event, expect_enqueue",
    [
        (restack.MergeQueueEvent(removed=True, created_at=AFTER_ANY_COMMIT), True),
        (restack.MergeQueueEvent(removed=True, created_at=BEFORE_ANY_COMMIT), False),
        (restack.MergeQueueEvent(removed=False, created_at=AFTER_ANY_COMMIT), False),
        (None, False),
    ],
    ids=["removed-after-head", "removed-before-head", "re-added", "never-queued"],
)
def test_restack_collisions_re_enqueues_only_when_queue_removed_the_current_head(
    migration_repo, event, expect_enqueue
):
    collide_with_main(migration_repo, "colliding")
    number = migration_repo.github.pull_requests[0].number
    migration_repo.github.queue_events[number] = event

    migration_repo.restacker().restack_collisions()

    expected = (
        [(number, migration_repo.remote_head("colliding"))] if expect_enqueue else []
    )
    assert migration_repo.github.enqueued == expected


def test_restack_collisions_comments_when_enqueue_fails_and_continues(migration_repo):
    collide_with_main(migration_repo, "colliding")
    number = migration_repo.github.pull_requests[0].number
    migration_repo.github.queue_events[number] = restack.MergeQueueEvent(
        removed=True, created_at=AFTER_ANY_COMMIT
    )
    migration_repo.github.enqueue_error = "approval required"
    restacker = migration_repo.restacker()

    restacker.restack_collisions()

    assert restacker.failed_branches == []
    assert "ready to re-queue" in migration_repo.github.latest_comment_body(number)


def test_restack_merged_fails_the_branch_when_push_errors(stack_repo, caplog):
    parent = build_parent_and_child(stack_repo)
    stack_repo.squash_merge("parent", parent, "parent squashed")
    stack_repo.git(
        "remote", "set-url", "--push", "origin", str(stack_repo.root / "missing.git")
    )
    restacker = stack_repo.restacker()

    with caplog.at_level("INFO"):
        restacker.restack_merged(parent)

    assert restacker.failed_branches == ["child"]
    assert "push failed" in caplog.text
    assert "remote branch moved" not in caplog.text


class StaleLsRemoteGit(restack.Git):
    def execute(self, *args, **kwargs):
        result = super().execute(*args, **kwargs)
        if args[0] == "ls-remote":
            result.stdout = f"{'0' * 40}\trefs/heads/stale\n"
        return result


def test_restack_branch_reports_a_successful_push_and_restacks_the_child(stack_repo):
    build_parent_and_child(stack_repo)
    stack_repo.advance_main()
    restacker = restack.StackRestacker(
        git=StaleLsRemoteGit(stack_repo.clone),
        github=stack_repo.github,
        config=stack_repo.config,
    )

    restacker.restack_branch("parent")

    assert restacker.failed_branches == []
    assert stack_repo.remote_subjects("parent") == ["parent work"]
    assert stack_repo.remote_subjects("child") == ["child work", "parent work"]
    stack_repo.git(
        "merge-base", "--is-ancestor", "main", "child", cwd=stack_repo.remote
    )


def test_restack_merged_skips_a_queued_child_without_failing(stack_repo):
    parent = build_parent_and_child(stack_repo)
    stack_repo.squash_merge("parent", parent, "parent squashed")
    child = stack_repo.github.pull_requests[0]
    stack_repo.github.queued.add(child.number)
    child_head = stack_repo.remote_head("child")
    restacker = stack_repo.restacker()

    restacker.restack_merged(parent)

    assert restacker.failed_branches == []
    assert stack_repo.remote_head("child") == child_head


def test_restack_branch_rebases_a_child_of_an_open_parent_onto_the_parent_head(
    stack_repo,
):
    build_parent_and_child(stack_repo)
    stack_repo.git("checkout", "parent")
    stack_repo.commit("parent_late.txt", "late", "parent review fix")
    stack_repo.push("parent")
    stack_repo.advance_main()

    stack_repo.restacker().restack_branch("child")

    assert stack_repo.git(
        "log", "--format=%s", "parent..child", cwd=stack_repo.remote
    ).splitlines() == ["child work"]


def test_restack_dequeued_renumbers_a_colliding_branch_and_re_enqueues_it(
    migration_repo,
):
    collide_with_main(migration_repo, "colliding")
    number = migration_repo.github.pull_requests[0].number
    migration_repo.github.queue_events[number] = restack.MergeQueueEvent(
        removed=True, created_at=AFTER_ANY_COMMIT
    )

    migration_repo.restacker().restack_dequeued("colliding")

    assert "0004_first.py" in migration_repo.remote_files(
        "colliding", "shop/migrations"
    )
    assert migration_repo.github.enqueued == [
        (number, migration_repo.remote_head("colliding"))
    ]


def test_restack_dequeued_leaves_a_branch_without_collisions_untouched(
    migration_repo,
):
    migration_repo.open_pr("plain")
    migration_repo.commit("plain.txt", "plain", "plain change")
    migration_repo.push("plain")
    migration_repo.advance_main()
    plain_head = migration_repo.remote_head("plain")

    migration_repo.restacker().restack_dequeued("plain")

    assert migration_repo.remote_head("plain") == plain_head


def test_restack_dequeued_restacks_a_branch_whose_parent_merged(migration_repo):
    parent = build_parent_and_child(migration_repo)
    migration_repo.squash_merge("parent", parent, "parent squashed")
    migration_repo.retarget_to_main("child")

    migration_repo.restacker().restack_dequeued("child")

    assert migration_repo.remote_subjects("child") == ["child work"]


def test_cli_formats_renumbered_files_with_the_format_command_from_pyproject(
    migration_repo, monkeypatch
):
    collide_with_main(migration_repo, "colliding")
    formatter = 'for path in "$@"; do echo "# formatted" >> "$path"; done'
    command = json.dumps(["sh", "-c", formatter, "formatter"])
    (migration_repo.clone / "pyproject.toml").write_text(
        f'[tool.restack]\nmigration_apps = ["shop"]\nformat_command = {command}\n'
    )
    monkeypatch.chdir(migration_repo.clone)
    monkeypatch.setattr(restack.cli, "GitHub", lambda: migration_repo.github)

    exit_code = restack.cli.main(["branch", "colliding"])

    assert exit_code == 0
    assert migration_repo.remote_file(
        "colliding", "shop/migrations/0004_first.py"
    ).endswith("# formatted")


def test_restack_pushed_restacks_children_of_each_pull_request_merged_in_the_range(
    stack_repo,
):
    parent = build_parent_and_child(stack_repo)
    before = stack_repo.git("rev-parse", "main")
    stack_repo.squash_merge("parent", parent, "parent squashed")
    after = stack_repo.git("rev-parse", "main")
    stack_repo.github.merged_numbers[after] = parent
    restacker = stack_repo.restacker()

    restacker.restack_pushed(before, after, collisions="never")

    assert restacker.failed_branches == []
    assert stack_repo.remote_subjects("child") == ["child work"]
