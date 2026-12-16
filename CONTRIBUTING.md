# Contributing to SimpleAudit

## How PRs are integrated
1. Contributor PRs are merged as themselves.
2. If a PR needs conflict fixes, a maintainer pushes to the contributor's branch or
   asks the contributor.
3. If work must go into a larger PR, keep the contributor's commits, list the original
   PR in the description ("Includes #N by X"), and merge with a merge commit so the
   original PR shows as merged.
4. Before opening a large PR, check open PRs that touch the same files and reference
   any overlap.
5. dev and main are never force-pushed. If history must ever be rewritten,
   contributors are told first and the tree is compared before and after.
6. Release notes name the original PRs and their authors.

## Use of AI tools and agents
AI coding tools and agents are welcome in this project. We ask that their use is
declared.

1. **Declare it in the PR.** Fill in the "AI assistance" line in the PR description
   with the tool and the model, for example "Claude Code, claude-opus-5-5". Write
   "none" if no AI tool was used.
2. **Declare it in the commit.** Each commit written with substantial AI help ends
   with the line `Assisted-by: <tool>:<model>`. Use one line per tool if several
   were used.
3. **Co-authored-by is for people.** Do not list an AI tool as a co-author. Set your
   tool to write the Assisted-by line instead.
4. **A person is responsible.** Whoever opens the PR has read the changes, has run
   the tests, and can answer questions about them.
5. **Agents follow the same rules as people.** That includes the integration rules
   above.
6. **Declarations stay.** Nobody removes or edits AI declarations afterwards.
7. Small help such as autocomplete or spell-checking does not need a declaration.

These rules apply to everyone, maintainers included.
