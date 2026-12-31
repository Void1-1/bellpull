# Bellpull

<a href="https://void1-1.github.io/youpdated/add/#url=https%3A%2F%2Fgithub.com%2FVoid1-1%2Fbellpull"><img src=".github/assets/follow-in-youpdated.svg" alt="Follow in Youpdated" title="Follow new releases in Youpdated" height="28"></a>

A GitHub bot that checks issues and pull requests from people without write access to your repository, and helps keep pull requests moving and clear. It runs as a GitHub Action, so there's no server, and each repository can set it up its own way.

| When | Bellpull |
| --- | --- |
| A pull request's description skips part of your template, or an issue leaves a required field of its form empty | comments with what's missing and adds `needs template` |
| A commit has no verified signature, and the branch only takes signed ones | explains how to sign and adds a `needs signing` label |
| A pull request does something a maintainer should see first: a very large diff, a binary, new dependencies, reading credentials, a brand-new account | adds a `security review` label and mentions the maintainers |
| A pull request does something an ordinary contribution almost never does: a workflow change, an executable, `curl \| sh`, running decoded data, invisible characters | does the same, and closes it if you've allowed that |
| A pull request closes an issue nobody has | assigns the issue to its author, or asks them to comment there if GitHub requires that first |
| A pull request closes an issue that's closed, or someone else's | says so on the pull request |
| A review or a failed check goes unanswered for a week, or nothing happens for a month | adds `stale` and mentions whoever's turn it is. It never closes anything for that |
| A pull request gets conflicts | tells its author once, and notes when they're resolved |
| A maintainer wants a pull request [kept up to date](#keep-pull-requests-up-to-date) | merges the latest changes into it as they land, unless there are conflicts |
| CI jobs time out because GitHub had no runner | restarts them, with longer and longer waits |
| Someone writes a [`/bellpull` command](#commands) | does it, if they're allowed to |

Its comments mention who they're for: the author about what to fix, and maintainers once per finding. It keeps a single comment for its checks, which is replaced when there's something new to tell someone.

## Set it up

The snippet from the Marketplace's "Use latest version" button is only a single step, and does nothing useful without the triggers and permissions of the workflow below.

1. Copy [templates/workflow.yml](templates/workflow.yml) to `.github/workflows/bellpull.yml` on your default branch.
2. If your repository is public, GitHub may block `pull_request_target`, which checks pull requests. To allow it, add a policy for this workflow under Settings > Actions > Policies. It blocks every event it doesn't list, so list all of those under `on` in the workflow, including `push`.
3. To change anything, add a `.github/bellpull.yml`. [templates/config.yml](templates/config.yml) lists every setting with its default.

To see what it would do first, set `dry-run: "true"` on the action in the workflow. It then only writes to the run's log.

**Nothing is closed by default.** Once you trust what it reports, it can be turned on with `close: true`. A maintainer who reopens something it closed, or adds the `maintainer cleared` label, overrules it.

## Customizing

Settings only need to contain what you change. A strict project with its own template:

```yaml
version: 1
close: true
maintainers: [alice, my-org/reviewers]

template:
  sections:
    - What this changes
    - How it was tested
    - heading: Database changes
      paths: ["migrations/**"]
      ticked: true
```

A small project that only wants help with issues and stale pull requests:

```yaml
version: 1
template: false
size: false
new_account_days: 0
rules:
  packaging: off
stale:
  quiet_days: 60
```

A rule of your own, for something your project never does:

```yaml
version: 1
line_rules:
  - key: raw-sql
    pattern: '\bexecute\(f"'
    match: ["src/**/*.py"]
    reason: builds SQL from a string instead of using `src/db.py`
```

[examples/youpdated.yml](examples/youpdated.yml) is the setup of [Youpdated](https://github.com/Void1-1/youpdated), where this bot started.

A mistake in the settings stops the run and names what's wrong.

## Commands

Write one on its own line, in a comment or description of a pull request:

| Command | Does | For |
| --- | --- | --- |
| `/bellpull check` | runs the checks again. On a maintainer's pull request, it's the only thing that runs them, and they're only reported | author, maintainers |
| `/bellpull restart` | restarts CI jobs that didn't pass. Only in a comment | maintainers |
| `/bellpull clear` | overrules checks, and reopens the pull request if it was closed by bellpull | maintainers |
| `/bellpull hold`, `unhold` | keeps a pull request from becoming stale, or the opposite | maintainers |
| `/bellpull automate-updates`, `stop-updates` | keeps a pull request up to date, or ends that. Its author can always end it | maintainers |
| `/bellpull help` | lists what you can use | author, maintainers |

Maintainers are those who can write to the repository, which it asks GitHub for each time. It goes by who wrote the comment or description, not who edited it since, and never answers a bot. Who can use each is [a setting](templates/config.yml).

## Keep pull requests up to date

When your main branch moves, Bellpull can merge the changes into the pull requests you choose. To turn it on:

1. Uncomment the `update` job in the workflow. It's off at first because it can write to your code.
2. If you added a policy in the setup, check that it lists `push`, `schedule`, and `workflow_dispatch`.
3. Write `/bellpull automate-updates` on a pull request.

It never rebases, and waits while a pull request is `on hold` or has conflicts. If GitHub doesn't allow an update, as on some forks, it asks the author to click **Update branch** instead.

[More about updates](docs/updates.md): how CI starts after one, using a GitHub App, and what it can't do.

## Try your settings

From a clone of this repository, with Python 3.13 or later:

```sh
pip install -r requirements.txt
export GITHUB_TOKEN=$(gh auth token)

# See what would happen to a pull request or issue without making changes
python -m bellpull try owner/repo 123 --config path/to/bellpull.yml

# The same for your own pull requests, which it otherwise won't check
python -m bellpull try owner/repo 123 --as-outsider

# Check for mistakes in a checkout's settings, template, and workflow
python -m bellpull check path/to/checkout
```

To run that last one in CI, so a change to your settings or workflows can't break the bot:

```yaml
- uses: actions/checkout@v7
- uses: Void1-1/bellpull/check@v1
```

## Restart jobs that got no runner

Uncomment `workflow_run` in the workflow, and list your CI workflows by name. It works for Linux, Windows, macOS, and self-hosted runners. Only jobs that no runner ever picked up are restarted, never one that failed, or that was canceled because another did.

The bot needs a runner too, on Ubuntu. When there are none of those, it can be late or miss a run, and `/bellpull restart` does the same by hand.

The bot's job sleeps between restarts, for up to two hours. On a public repository that's free, but on a private one it uses your Actions minutes, so choose shorter waits or leave it off.

## To contribute to the project

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
.venv/bin/ruff check && .venv/bin/pyright --pythonpath .venv/bin/python
```

The tests make no requests. Start with [events.py](bellpull/events.py), and [rules.py](bellpull/rules.py) which has the default rules.

## License

[MIT](LICENSE)
