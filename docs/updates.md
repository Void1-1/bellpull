# Updates of pull requests

`/bellpull automate-updates` adds the `auto update` label to a pull request. While it has that, Bellpull merges its base branch in whenever that branch moves. `/bellpull stop-updates`, or taking the label off, ends it.

## Set it up

Uncomment the `update` job in [the workflow](../templates/workflow.yml). If you copied the workflow before it had one, copy the job from there, with the `push` trigger, the `push` parts of `concurrency` and of the `if` of `check`. Without the `push` trigger, updates only happen once a day.

List every branch that pull requests are for under `push`. If an Actions policy applies to the workflow, it has to list `push`, `schedule`, and `workflow_dispatch` too.

| Permission | What for |
| --- | --- |
| `contents: write`, `pull-requests: write` | updating branches. GitHub needs both |
| `actions: write` | starting CI after an update. Leave it out to do that by hand, or if you use an app |

## CI

GitHub holds the CI of a commit that a workflow made until someone with write access clicks **Approve workflows to run**. There are two ways to not have to:

- **Bellpull approves it**, with `actions: write`. This needs nothing else, and is what the job in the workflow does.
- **A GitHub App makes the update.** GitHub then starts CI by itself.

Bellpull only approves the CI of an update when all of these are true. Otherwise, it's left to a maintainer:

- CI had really run on the commit before the update, so it was never held, or was approved.
- The new commit has that commit and the base branch as its parents, and nobody pushed since.
- Doing the same merge again gives exactly the same content. The author and signature of a commit aren't enough, as a workflow in someone's fork can make one with both.
- The workflow also ran on the commit before. One that the update brings in is left to a maintainer.

If GitHub doesn't let Bellpull approve something, it says so once on the pull request.

### With a GitHub App

The app needs read and write access to **Contents** and **Pull requests**, and has to be installed on the repository. To update forks with changes to workflows, it also needs **Workflows**. Save its client ID as a variable and a private key as a secret, and change the job to:

```yaml
  update:
    if: github.event_name == 'push' || github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'
    runs-on: ubuntu-latest
    timeout-minutes: 15
    permissions:
      contents: read
    steps:
      - uses: actions/create-github-app-token@v3
        id: app
        with:
          client-id: ${{ vars.BELLPULL_CLIENT_ID }}
          private-key: ${{ secrets.BELLPULL_PRIVATE_KEY }}
      - uses: Void1-1/bellpull@v1
        with:
          job: update
          token: ${{ steps.app.outputs.token }}
```

What an app does starts every workflow that listens for it, not only CI.

## What to know

- Each update runs CI again, for each pull request with the label. On a private repository, that uses your Actions minutes.
- If your rules dismiss approvals when there are new commits, an update can do that too.
- An update merges and never rebases, so no commit is rewritten and signatures stay valid.
- GitHub only allows updating a fork if its author ticked **Allow edits by maintainers**, which a fork of an organization can't.
- GitHub doesn't let a workflow's token bring changes to `.github/workflows/` into a fork.
- When GitHub refuses an update, the author is told once. It's tried again after a new commit, when the author changes who can edit, or when a maintainer writes the command again.
- Updates don't count as activity, so a pull request can still become stale.
