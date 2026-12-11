# restack

Rebases stacked pull requests after their parent is squash-merged, and renumbers
Django migrations that collide with ones that landed first. It runs as a GitHub
Action on every push to your main branch, or by hand from the command line.

## What it does

- **Stack rebase.** After a pull request merges, it finds the open pull requests
  stacked on it and runs `git rebase --onto <new base> <old base>` on each, so only
  the child's own commits are replayed. It then walks down the stack. It always
  rebases and never creates merge commits.
- **Migration renumbering.** If a rebased branch adds migrations numbered at or
  below the newest one on main, they are renumbered in one extra commit and the
  first is pointed at main's newest migration. Every Django app is handled
  separately, and a dependency from one app's migration on another app's renumbered
  migration is updated to the new name. Migrations are read as text, so Django is
  never imported.
- **Collision sweep.** `restack collisions` renumbers every open pull request
  against main whose migrations collide.
- **Merge queue re-queue.** If the merge queue dropped a pull request and restack
  then renumbered it, the pull request is put back in the queue.

Every push uses `--force-with-lease` pinned to the commit restack started from, so
it never overwrites someone else's push. A rebase conflict pushes nothing and
leaves one comment listing the conflicting files. If one pull request fails, the
others are still processed and the exit code is non-zero.

## Install

Requires Python 3.12 or newer and the [`gh`](https://cli.github.com) command line
tool, authenticated. There are no Python dependencies.

```bash
uvx --from git+https://github.com/CoProcure/restack@<tag> restack --help
```

## Commands

```
restack [--dry-run] merged <pr_number>
restack [--dry-run] branch <branch> [--onto <ref>]
restack [--dry-run] dequeued <branch>
restack [--dry-run] collisions
restack [--dry-run] pushed <before> <after> [--collisions auto|always|never]
```

Run it from inside the repository. `--dry-run` rebases locally but never pushes,
comments, or re-queues. Work happens in a throwaway detached worktree, so your own
worktrees are untouched.

## Configuration

Settings live in the `pyproject.toml` at the top of the git repository restack runs
from, under `[tool.restack]`:

```toml
[tool.restack]
main_branch = "main"
migration_apps = ["shop", "billing", { label = "accounts", path = "src/users" }]
format_command = ["uv", "run", "ruff", "format"]
requeue_merge_queue = true
```

| Key | Default | Meaning |
| --- | --- | --- |
| `main_branch` | `"main"` | Branch that stacked pull requests are rebased onto. |
| `migration_apps` | auto-discovered | The Django apps whose `<path>/migrations/` folders are renumbered. An entry is the app's directory, whose name is used as the app label, or a table `{ label = "...", path = "..." }` for an app whose `AppConfig.label` differs from its directory name. When unset, every `<path>/migrations/` folder tracked in git that holds a `0001_*.py` is used, skipping folders under `.venv`, `node_modules` and `site-packages`. |
| `format_command` | none | Command run on the Python files the renumber commit touches, with their absolute paths appended. It runs with the repository root as its working directory. With no command, nothing is formatted. |
| `requeue_merge_queue` | `true` | Put a renumbered pull request back in the merge queue if the queue dropped it. |

## GitHub Actions

Pushes made with the default `GITHUB_TOKEN` do not start other workflows, so
branches rebased with it would never run your CI. Push with a token from a GitHub
App instead:

1. Create a GitHub App with repository permissions Contents: read and write, and
   Pull requests: read and write.
2. Install it on the repository. Creating the App is not enough; without the
   installation the token step fails with a 404.
3. Store the App's private key as a repository secret and note its client ID.
4. If a ruleset requires extra approval for unattributed changes or restricts who
   can push to pull request branches, allow the App.

The action installs `uv`, runs `gh auth setup-git`, and runs `restack pushed` or
`restack dequeued` for the triggering event. It does not check out the repository
or create a token. Any checkout action works, such as `actions/checkout` or
`useblacksmith/checkout`, as long as it fetches the full history and leaves a token
that git can push with. The action runs `gh auth setup-git` because checkout
actions usually store the token in git config that only the main worktree reads,
and restack pushes from linked worktrees.

Example caller workflow:

```yaml
name: Restack

on:
  push:
    branches: [main]
  pull_request:
    types: [dequeued]
  workflow_dispatch:
    inputs:
      pr:
        description: Merged pull request number to restack the children of
        required: false
        type: string

permissions: {}

jobs:
  restack:
    if: ${{ github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository }}
    runs-on: ubuntu-latest
    # Queue runs instead of cancelling: a run cancelled midway leaves a stack half rebased.
    concurrency:
      group: ${{ github.event_name == 'pull_request' && format('restack-dequeued-{0}', github.event.pull_request.number) || 'restack' }}
      cancel-in-progress: false
    steps:
      - id: app-token
        uses: actions/create-github-app-token@v3.4.0
        with:
          client-id: <your App's client ID>
          private-key: ${{ secrets.RESTACK_APP_PRIVATE_KEY }}
          permission-contents: write
          permission-pull-requests: write
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
          ref: ${{ github.event_name == 'pull_request' && github.event.repository.default_branch || '' }}
          token: ${{ steps.app-token.outputs.token }}
      - uses: CoProcure/restack@<tag>
        with:
          token: ${{ steps.app-token.outputs.token }}
```

Inputs:

| Input | Default | Meaning |
| --- | --- | --- |
| `token` | required | Token the rebased branches are pushed with. |
| `collisions` | `auto` | `auto` runs the collision sweep when the push changed the migrations folder of any app. `always` runs it on every push. `never` skips it. Manual runs sweep unless this is `never`. |
| `python-version` | `3.13` | Python version restack runs on. |

If your `format_command` needs project dependencies (such as `uv run ruff format`),
make them available before the action step.

## Other CI systems

`restack pushed` runs the whole post-merge job, so any CI system (or a person) can
run it:

1. Check out the repository with full history.
2. Export `GH_TOKEN` with a token that can push branches and comment on pull
   requests.
3. Run `gh auth setup-git`.
4. Run `restack pushed "$BEFORE" "$AFTER"`, where the two values are the main
   branch head before and after the push.

The token must be one whose pushes start CI on your platform, or rebased branches
will not be tested. `restack pushed` accepts `--collisions auto|always|never`.

## Optional: a local alias

With [worktrunk](https://worktrunk.dev), add an alias to `.config/wt.toml` so
`wt restack <branch> --dry-run` works:

```toml
[aliases]
restack = "uvx --from git+https://github.com/CoProcure/restack@<tag> restack {{ args }}"
```

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```
