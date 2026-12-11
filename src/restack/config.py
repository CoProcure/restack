from __future__ import annotations

import subprocess
import tomllib
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class RestackConfig:
    repo_root: Path
    main_branch: str = "main"
    migration_apps: tuple[str, ...] = ()
    format_command: tuple[str, ...] = ()
    requeue_merge_queue: bool = True

    def __post_init__(self) -> None:
        if len(self.migration_apps) != 1:
            raise ConfigError(
                "[tool.restack] migration_apps must name exactly one app, got"
                f" {list(self.migration_apps)} (in {self.repo_root / 'pyproject.toml'})"
            )

    @classmethod
    def load(cls, start: Path) -> RestackConfig:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=start,
            capture_output=True,
            text=True,
            check=False,
        )
        if top.returncode != 0:
            raise ConfigError(f"{start} is not inside a git repository")
        repo_root = Path(top.stdout.strip())
        pyproject = repo_root / "pyproject.toml"
        self_keys = {
            "main_branch",
            "migration_apps",
            "format_command",
            "requeue_merge_queue",
        }
        table = {}
        if pyproject.exists():
            table = (
                tomllib.loads(pyproject.read_text()).get("tool", {}).get("restack", {})
            )
        unknown = sorted(set(table) - self_keys)
        if unknown:
            raise ConfigError(f"Unknown [tool.restack] keys: {', '.join(unknown)}")
        return cls(
            repo_root=repo_root,
            **{
                key: tuple(value) if isinstance(value, list) else value
                for key, value in table.items()
            },
        )

    @cached_property
    def migration_app(self) -> str:
        return self.migration_apps[0]

    @cached_property
    def migrations_dir(self) -> str:
        return f"{self.migration_app}/migrations"

    @cached_property
    def app_label(self) -> str:
        return Path(self.migration_app).name

    @cached_property
    def renumber_commit_message(self) -> str:
        return f"Renumber migrations after rebasing onto {self.main_branch}"
