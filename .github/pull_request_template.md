<!--
Commit message and PR title convention (aligned with .gitmessage):

  <type>(<scope>): <English summary <= 72 chars, imperative verb, no trailing period>

  type   : feat | fix | refactor | perf | test | docs | chore | build | ci | style
  scope  : chat | persona | memory | llm | db | deploy | tests | docs | config | proactive | summary
  summary: imperative mood, lowercase, no trailing period, <= 72 characters

  Do not put internal schedule numbers in the title; describe only the change itself.
  Add `!` after type for breaking changes, and include `BREAKING CHANGE: <impact and migration>` in the body.

The five sections below are the sections of AGENTS.md, "Commits and pull requests".
The repository is public. Write for a reader who does not know this project: AGENTS.md, "Write for a public reader".
`python ops/check_pr_body.py --pr <number>` must pass before the merge.
-->

## Why

<!-- Start with 1 to 3 sentences: what changes for her or for the owner, and why. A reader can stop here.
     Then the evidence: a log line, a count, a test name. Anti-pattern: "General cleanup". -->

## What

<!-- The decisions and the parts that a reviewer must look at: a trade-off, a value that you chose, a change
     of behavior, a part that is not obvious. Do not list each changed file or function: the diff has them. -->

## Reproduction

<!-- The command that shows the behavior, and its output on the code before the change and after it.
     For a reply: python tests/eval/nami_cli.py say "..." --json (AGENTS.md, "See what she does, with no suite run").
     If no command can show the change (for example a document), write "Not applicable: <reason>". -->

## Verification

<!-- The SUMMARY lines, not just "tests pass". Put long output in <details><summary>…</summary> … </details>:
     - Local: python tests/run_all.py -k <suite> -j 1 -> SUMMARY pass=N fail=M skip=K, for each suite that the change touches
     - The failed run of each new test on the code before the change
     - Production: read-only verification conclusion, or state "not deployed to prod" -->

## Uncertainty

<!-- What you did not examine, did not run, or are not sure of. Each fact refers to a line, a test or a command output. -->

Fixes #

<!-- `Fixes #<issue>` closes the task issue at the merge. Use `Refs #<issue>` if the task continues. -->
