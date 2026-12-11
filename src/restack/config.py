from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields
from functools import cached_property
from pathlib import Path

from restack.git import Git


class ConfigError(Exception):
    pass


EXCLUDED_DIRECTORIES = {".venv", "node_modules", "site-packages"}


@dataclass(frozen=True)
class MigrationApp:
    label: str
    path: str

    @property
    def migrations_dir(self) -> str:
        return f"{self.path}/migrations"

    @classmethod
    def from_setting(cls, setting: str | dict[str, str]) -> MigrationApp:
        if isinstance(setting, str):
            return cls(label=Path(setting).name, path=setting)
        if set(setting) != {"label", "path"}:
            raise ConfigError(
                f"[tool.restack] migration_apps tables need exactly label and path, got {setting}"
            )
        return cls(label=setting["label"], path=setting["path"])


@dataclass(frozen=True)
class RestackConfig:
    repo_root: Path
    main_branch: str = "main"
    migration_apps: tuple[str | dict[str, str], ...] = ()
    format_command: tuple[str, ...] = ()
    requeue_merge_queue: bool = True

    def __post_init__(self) -> None:
        for setting in self.migration_apps:
            MigrationApp.from_setting(setting)

    @classmethod
    def load(cls, start: Path) -> RestackConfig:
        try:
            repo_root = Path(Git(start).run("rev-parse", "--show-toplevel"))
        except RuntimeError as error:
            raise ConfigError(f"{start} is not inside a git repository") from error
        pyproject = repo_root / "pyproject.toml"
        table = {}
        if pyproject.exists():
            table = (
                tomllib.loads(pyproject.read_text()).get("tool", {}).get("restack", {})
            )
        unknown = sorted(
            set(table) - {field.name for field in fields(cls)} - {"repo_root"}
        )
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
    def apps(self) -> tuple[MigrationApp, ...]:
        if self.migration_apps:
            return tuple(
                MigrationApp.from_setting(setting) for setting in self.migration_apps
            )
        return self.discovered_apps

    @cached_property
    def discovered_apps(self) -> tuple[MigrationApp, ...]:
        tracked = Git(self.repo_root).run(
            "ls-files", "--", "*/migrations/0001_*.py", check=False
        )
        folders = {
            Path(line).parent.parent
            for line in tracked.splitlines()
            if not EXCLUDED_DIRECTORIES & set(Path(line).parts)
        }
        return tuple(
            MigrationApp(label=folder.name, path=folder.as_posix())
            for folder in sorted(folders)
        )

    @cached_property
    def renumber_commit_message(self) -> str:
        return f"Renumber migrations after rebasing onto {self.main_branch}"
