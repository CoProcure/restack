from __future__ import annotations

import argparse
import logging
from pathlib import Path

from restack.config import ConfigError, RestackConfig
from restack.git import Git
from restack.github import GitHub
from restack.stack import StackRestacker

DESCRIPTION = (
    "Rebase stacked pull requests after their parent squash-merges, and renumber"
    " colliding Django migrations."
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Rebase locally but never push or comment",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    merged = subcommands.add_parser(
        "merged", help="Restack the children of a merged pull request"
    )
    merged.add_argument("pr_number", type=int)
    branch = subcommands.add_parser(
        "branch", help="Restack one branch and the branches stacked on it"
    )
    branch.add_argument("branch")
    branch.add_argument("--onto", help="Ref to rebase onto, defaulting to origin/main")
    dequeued = subcommands.add_parser(
        "dequeued",
        help="Restack a branch the merge queue dropped, if a restack could fix it",
    )
    dequeued.add_argument("branch")
    pushed = subcommands.add_parser(
        "pushed",
        help="Run the whole post-merge job for commits that landed on the main branch",
    )
    pushed.add_argument("before", help="Main branch head before the push")
    pushed.add_argument("after", help="Main branch head after the push")
    pushed.add_argument(
        "--collisions",
        choices=["auto", "always", "never"],
        default="auto",
        help="Run the collision sweep when migrations changed in the range (auto),"
        " every time (always), or not at all (never)",
    )
    subcommands.add_parser(
        "collisions",
        help="Restack open pull requests whose new migrations collide with main",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        config = RestackConfig.load(Path.cwd())
    except ConfigError as error:
        raise SystemExit(f"restack: {error}") from error
    restacker = StackRestacker(
        git=Git(config.repo_root),
        github=GitHub(),
        config=config,
        dry_run=args.dry_run,
    )
    if args.command == "merged":
        restacker.restack_merged(args.pr_number)
    elif args.command == "dequeued":
        restacker.restack_dequeued(args.branch)
    elif args.command == "pushed":
        restacker.restack_pushed(args.before, args.after, args.collisions)
    elif args.command == "collisions":
        restacker.restack_collisions()
    else:
        restacker.restack_branch(args.branch, onto=args.onto)
    return 1 if restacker.failed_branches else 0
