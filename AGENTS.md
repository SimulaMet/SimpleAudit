# Instructions for AI agents

These rules apply to every AI coding tool or agent that works in this repository.
They are the same rules people follow. The full text is in
[CONTRIBUTING.md](CONTRIBUTING.md).

## Declaring AI assistance
- End every commit you write with the line `Assisted-by: <tool>:<model>`, for
  example `Assisted-by: Claude Code:claude-opus-5-5`. Use one line per tool.
- Never add a `Co-authored-by` line for an AI tool. That line is for people. If
  your tool adds one by default, leave it out.
- In a PR description, fill in the line "AI assistance (tool and model, or none):".
- Never remove or edit an AI declaration that is already in a commit or a PR.

## Integrating work
- PRs go into `dev`. `main` takes PRs from `dev` only.
- Never force-push `dev` or `main`, and never rewrite their history.
- A contributor's PR is merged as itself. If it needs conflict fixes, the fix goes
  on the contributor's branch, and only when a maintainer asks for it.
- Before you start a larger change, list the open PRs that touch the same files
  (`gh pr list --state open`, then `gh pr diff <number> --name-only`). Tell the
  person you work for about any overlap, and reference it in the PR.
- If someone else's work must go into a larger PR, keep their commits, list the
  original PR in the description ("Includes #N by X"), and merge with a merge
  commit so the original PR shows as merged.
- Release notes name the original PRs and their authors.

## Responsibility
A person opens every PR, has read the changes, has run the tests, and answers
questions about them. Report test results as they are.
