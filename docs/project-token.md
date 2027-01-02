# A token for your user-owned GitHub Project

A repo's GitHub Actions can't reach a Project that belongs to a user account with `GITHUB_TOKEN`, a GitHub App (the agent's identity included) or a fine-grained token. It takes a **classic personal access token** with the `project` scope. [`scripts/project-token.sh`](../scripts/project-token.sh) puts one where a workflow on `main` can use it. You run it; Claude sessions don't.

> **Not proven yet:** that `project` alone is enough for a public repo. [GitHub's Actions guide](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/automating-projects-using-actions) asks for `project` and `repo`. If a run fails for lack of permission, don't just add `repo`: it gives write access to every repository you have. Decide that deliberately.

## Set it up, or rotate it

In your own terminal, signed in to `gh` as the repo's owner, from an up-to-date checkout of this repo that no session has edited:

```
scripts/project-token.sh set <owner>/<repo>
```

It tells you how to [create the token](https://github.com/settings/tokens/new) (classic, scope `project` only, with an expiry), and asks you to paste it; nothing shows. It refuses a token with other scopes or no expiry. Then it:

1. creates the environment `project-board`, which only `main` can deploy to;
2. sets the token there as the secret `PROJECT_TOKEN`;
3. keeps a copy in your keyring (service `agent-identity-owner`, account `project-token:<owner>/<repo>`), so `check` can test it.

To **rotate**, run `set` again with a new token, then delete the old one at <https://github.com/settings/tokens>.

## Check it

```
scripts/project-token.sh check <owner>/<repo>
```

It fails if the environment lets anything but `main` deploy, the secret is missing, the keyring copy no longer works, or the secret was changed some other way since `set` (GitHub never shows a secret's value, so the copy is all that can be tested). It says when fewer than 14 days are left. Passing does not prove the workflow works.

## In the workflow

```yaml
jobs:
  board:
    environment: project-board
    steps:
      - env:
          PROJECT_TOKEN: ${{ secrets.PROJECT_TOKEN }}
        run: ...
```

Give the token only to the step that writes the board.

## What protects the token, and what doesn't

**Claude sessions are never handed it.** It isn't in their environment, no `agent-identity.sh` subcommand returns it, and `project-token.sh` refuses to run in a session or for anyone but the repo's owner.

**But sessions that run as your Linux user can still take it if they set out to.** The refusals stop mistakes, not intent:

| The keyring does protect against | It does not protect against |
|---|---|
| The token sitting in a file, your shell history, or a process's arguments or environment | Any process running as your user reading it while the keyring is unlocked: `secret-tool lookup service agent-identity-owner ...` is all it takes |
| Other users on the machine | A session unsetting the variables that mark it as a session |
| Someone with the powered-off disk, if your keyring is encrypted with your login password | A session editing the script, your shell's startup files or anything on your `PATH` before you next run it, and catching the token as you paste it |

The same is true of the App keys, and of your own `gh` login, which can do far more than this token. To really keep sessions out, run them as a different Linux user (or in a container) that can't reach your keyring. If you'd rather keep no copy on this machine at all, delete it after `set` (`secret-tool clear service agent-identity-owner account project-token:<owner>/<repo>`); `check` then can't test the token's validity.

**On GitHub:**

- The scope isn't limited to one board: the token can read and change every project you can, organizations' included.
- Anything merged to `main` can use it. The environment keeps other branches and PRs out, so `main` must require your review; both commands warn if it doesn't. If that is a code-owner review only, CODEOWNERS must cover `.github/` and the code those workflows run. Review a change to any workflow that names `project-board` as carefully as the token itself, and never let such a workflow run code from a PR (for example under `pull_request_target` or `workflow_run`).

A private repo needs a paid GitHub plan for environments.
