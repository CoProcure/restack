from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from restack.config import MigrationApp, RestackConfig
from restack.git import REMOTE, Git
from restack.github import PullRequest


@dataclass
class MigrationRenumber:
    worktree: Path
    base: str
    git: Git
    config: RestackConfig
    app: MigrationApp

    @cached_property
    def dependency_pattern(self) -> re.Pattern[str]:
        return re.compile(
            rf"\(\s*[\"']{re.escape(self.app.label)}[\"']\s*,\s*[\"'](\d+_[^\"']+)[\"']\s*,?\s*\)"
        )

    @cached_property
    def base_names(self) -> list[str]:
        listing = self.git.run(
            "ls-tree",
            "--name-only",
            self.base,
            f"{self.app.migrations_dir}/",
            cwd=self.worktree,
        )
        return [
            Path(line).stem for line in listing.splitlines() if self.is_migration(line)
        ]

    @cached_property
    def base_leaf(self) -> str:
        return max(self.base_names, key=self.number)

    @cached_property
    def added_names(self) -> list[str]:
        listing = self.git.run(
            "diff",
            "--name-only",
            "--diff-filter=A",
            self.base,
            "HEAD",
            "--",
            self.app.migrations_dir,
            cwd=self.worktree,
        )
        return [
            Path(line).stem for line in listing.splitlines() if self.is_migration(line)
        ]

    @cached_property
    def dependencies_by_name(self) -> dict[str, list[str]]:
        return {name: self._app_dependencies(name) for name in self.added_names}

    @cached_property
    def ordered_names(self) -> list[str]:
        ordered: list[str] = []
        remaining = set(self.added_names)
        while remaining:
            ready = sorted(
                name
                for name in remaining
                if not set(self.dependencies_by_name[name]) & remaining
            )
            if not ready:
                raise RuntimeError(
                    f"Migration dependency cycle among {sorted(remaining)}"
                )
            ordered.append(ready[0])
            remaining.discard(ready[0])
        return ordered

    @cached_property
    def needs_renumbering(self) -> bool:
        return (
            bool(self.base_names)
            and bool(self.added_names)
            and min(self.number(name) for name in self.added_names)
            <= self.number(self.base_leaf)
        )

    @cached_property
    def new_names(self) -> dict[str, str]:
        first_number = self.number(self.base_leaf) + 1
        return {
            name: f"{first_number + offset:04d}_{name.partition('_')[2]}"
            for offset, name in enumerate(self.ordered_names)
        }

    def renumber(self) -> list[str]:
        if not self.needs_renumbering:
            return []

        self._rewrite_dependencies()
        self._rename_files()
        touched = self._replace_names_elsewhere()
        touched += [
            f"{self.app.migrations_dir}/{new}.py" for new in self.new_names.values()
        ]
        return touched

    def is_migration(self, path: str) -> bool:
        return path.endswith(".py") and Path(path).stem.partition("_")[0].isdigit()

    def number(self, name: str) -> int:
        return int(name.partition("_")[0])

    def _path(self, name: str) -> Path:
        return self.worktree / self.app.migrations_dir / f"{name}.py"

    def _app_dependencies(self, name: str) -> list[str]:
        return self.dependency_pattern.findall(self._path(name).read_text())

    def _rewrite_dependencies(self) -> None:
        first = self.ordered_names[0]
        replacements = dict(self.new_names)
        for dependency in self.dependencies_by_name[first]:
            if dependency not in replacements:
                replacements[dependency] = self.base_leaf
        for name in self.ordered_names:
            path = self._path(name)

            def replace(match: re.Match[str], name: str = name) -> str:
                dependency = match.group(1)
                if name != first and dependency not in self.new_names:
                    return match.group(0)
                return match.group(0).replace(dependency, replacements[dependency])

            path.write_text(self.dependency_pattern.sub(replace, path.read_text()))

    def _rename_files(self) -> None:
        for old in self.new_names:
            self.git.run(
                "mv",
                f"{self.app.migrations_dir}/{old}.py",
                f"{self.app.migrations_dir}/{old}.py.renaming",
                cwd=self.worktree,
            )
        for old, new in self.new_names.items():
            self.git.run(
                "mv",
                f"{self.app.migrations_dir}/{old}.py.renaming",
                f"{self.app.migrations_dir}/{new}.py",
                cwd=self.worktree,
            )

    @cached_property
    def other_migrations_dirs(self) -> tuple[str, ...]:
        return tuple(
            f"{app.migrations_dir}/" for app in self.config.apps if app != self.app
        )

    def _replace_names_elsewhere(self) -> list[str]:
        name_pattern = re.compile(
            rf"(?<!\w)(?:{'|'.join(re.escape(old) for old in self.new_names)})(?!\w)"
        )
        matches = self.git.run(
            "grep",
            "-l",
            "-I",
            "-F",
            *(argument for old in self.new_names for argument in ("-e", old)),
            cwd=self.worktree,
            check=False,
        ).splitlines()
        touched = []
        for relative in matches:
            if relative.startswith(f"{self.app.migrations_dir}/"):
                continue
            path = self.worktree / relative
            text = path.read_text()
            if relative.startswith(self.other_migrations_dirs):
                updated = self.dependency_pattern.sub(self._renamed_dependency, text)
            else:
                updated = name_pattern.sub(lambda m: self.new_names[m.group(0)], text)
            if updated != text:
                path.write_text(updated)
                touched.append(relative)
        return touched

    def _renamed_dependency(self, match: re.Match[str]) -> str:
        name = match.group(1)
        return match.group(0).replace(name, self.new_names.get(name, name))


@dataclass
class MigrationRenumbers:
    worktree: Path
    base: str
    git: Git
    config: RestackConfig

    @cached_property
    def app_renumbers(self) -> list[MigrationRenumber]:
        return [
            MigrationRenumber(
                worktree=self.worktree,
                base=self.base,
                git=self.git,
                config=self.config,
                app=app,
            )
            for app in self.config.apps
        ]

    def apply(self, committer_env: dict[str, str]) -> bool:
        touched = []
        for app_renumber in self.app_renumbers:
            touched += app_renumber.renumber()
        if not touched:
            return False

        self._format(list(dict.fromkeys(touched)))
        self.git.run("add", "--all", cwd=self.worktree)
        self.git.run(
            "commit",
            "--no-verify",
            "-m",
            self.config.renumber_commit_message,
            cwd=self.worktree,
            env=committer_env,
        )
        return True

    def _format(self, relative_paths: list[str]) -> None:
        if not self.config.format_command:
            return
        python_files = [
            str(self.worktree / path) for path in relative_paths if path.endswith(".py")
        ]
        subprocess.run(
            [*self.config.format_command, *python_files],
            cwd=self.config.repo_root,
            check=True,
            capture_output=True,
        )


@dataclass(frozen=True)
class CollidingPullRequests:
    git: Git
    config: RestackConfig
    pull_requests: list[PullRequest]

    @cached_property
    def main_migrations(self) -> list[MigrationRenumber]:
        renumbers = MigrationRenumbers(
            worktree=self.git.repo,
            base=f"{REMOTE}/{self.config.main_branch}",
            git=self.git,
            config=self.config,
        )
        return [main for main in renumbers.app_renumbers if main.base_names]

    @cached_property
    def pull_requests_with_collisions(self) -> list[PullRequest]:
        return [
            pr
            for pr in self.pull_requests
            if pr.base_branch == self.config.main_branch and self._collides(pr)
        ]

    def _collides(self, pull_request: PullRequest) -> bool:
        head = f"{REMOTE}/{pull_request.branch}"
        if not self.git.succeeds("rev-parse", "--verify", head):
            return False
        return any(self._collides_in_app(main, head) for main in self.main_migrations)

    def _collides_in_app(self, main: MigrationRenumber, head: str) -> bool:
        added = self.git.run(
            "diff",
            "--name-only",
            "--diff-filter=A",
            self.git.run("merge-base", main.base, head),
            head,
            "--",
            main.app.migrations_dir,
        ).splitlines()
        base_number = main.number(main.base_leaf)
        return any(
            main.is_migration(path) and main.number(Path(path).stem) <= base_number
            for path in added
        )
