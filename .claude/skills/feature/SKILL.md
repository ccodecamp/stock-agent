---
name: feature
description: Build a change to stock-agent with the four-agent team (pm, tester, developer, reviewer), from an idea, a GitHub issue or an existing spec, with two human approval gates. Run only when the user types /feature.
argument-hint: <idea in plain words> | #<issue number> | <slug of an existing spec>
disable-model-invocation: true
---

# /feature: run the agent team

You are the orchestrator. You call the agents in order, read the files they
leave in `.agents/work/<slug>/`, and decide the next step. You do not write
the spec, the tests or the code yourself: if a step's output is wrong, send it
back to the agent that owns it. The design is in `docs/multi-agent-design.md`.

Input: $ARGUMENTS

## 0. Set up

1. Work out the input:
   - a slug whose `.agents/work/<slug>/spec.md` exists: skip to the spec gate
     (step 2) with that spec;
   - `#<n>`: a GitHub issue, passed to `pm` as is;
   - anything else: an idea, passed to `pm` as is.
2. Check the working tree is clean (`git status --short`). If it is not, stop
   and ask: the developer's diff must contain only this feature.
3. Create a branch from the latest main:
   `git fetch origin && git switch -c <type>/<slug> origin/main`, where
   `<type>` is `feat` or `fix`. Never work on `main`.

Keep a running log for the final report: each agent call, its verdict, and
its token count from the task result.

**Token budget: 200,000 tokens for the whole run**, all agents added up. After
every agent call, add its tokens to the running total and show the total in
one line. If the total passes 160,000 (80%), say so. If it passes 200,000, stop
before the next call and ask the user: continue (with a new limit they name),
or stop. Never keep going on your own. Fewer rounds is the main way to stay
under: a small spec, tests only for what the spec asks, and no repeat calls
that don't change anything.

## 1. Spec: `pm`

Call the `pm` agent with the idea (or issue) and a slug.

- `REJECT`: show the reason and the allowed part, and stop. Delete the
  branch you created.
- `NEEDS_INPUT`: show the questions and stop. When the user answers, call
  `pm` again with the idea plus the answers.
- `SPEC`: go on.

## 2. Gate 1: the human approves the spec

Show `spec.md` in full and ask: approve, change, or stop. This is the
cheapest place to catch the wrong idea. Don't continue without a clear yes.
If the user asks for changes, call `pm` again with their words, then ask
again.

## 3. Tests first: `tester` (mode "write")

Call `tester` with: `mode write, slug <slug>`.

- `Spec problems` not "none": send them to `pm` to fix the spec, then go back
  to gate 1 with the new spec.
- Check the tests really fail before any code exists: run `pytest -q` on the
  files in `tests.lock`. If one passes, send it back to `tester`.
- Save the tester's report as `.agents/work/<slug>/test-plan.md`.
- **At most 2 tester write rounds** (the first write plus one fix). If the
  tests are still wrong after that, stop and ask the user.

## 4. Code: `developer`, then `tester` (mode "verify")

Call `developer` with the slug, and paste the tester's "Needs from developer"
into the prompt. Save its reply as `dev-notes.md`.

If `Test concerns` is not "none", send those concerns to `tester` (mode write)
before going on. The tester either fixes its own test and rewrites the lock,
or explains why the test is right, and you pass that answer to `developer`.

Then call `tester` with `mode verify, slug <slug>`. Add "evals approved" only
if the user has said so in this run (see step 5). Save the reply as
`test-report.md`.

- `GREEN`: go to review.
- `RED`: pass each failure to its owner (developer, tester or environment)
  and verify again. **At most 3 developer–tester rounds.** After the third
  RED, stop and show the user the latest report.
- `Lock: CHANGED`: stop. That is a broken rule, not a failing test.

## 5. Evals (real model, real cost)

If the spec has eval cases, or `dev-notes.md` lists evals to run, ask the
user before running them. Say which cases and that each runs 3 times against
the real model. On a yes, call `tester` in verify mode with "evals approved".
On a no, the verdict stays RED, and the PR says the evals were not run.

## 6. Review: `reviewer`

Call `reviewer` with: `review the current branch, slug <slug>`. It reads the
spec and recomputes `tests.lock` itself. Save the reply as `review.md`.

- `APPROVE`: go to gate 2.
- `CHANGES_REQUESTED`: send the blockers and should-fixes to `developer`, then
  `tester` verify, then `reviewer` again. **At most 2 review rounds.** After
  that, stop and show the user the findings.

Nits don't block. Put them in the PR description.

## 7. Gate 2: the human approves the diff

Show, in this order:
1. `git diff --stat` and the full `git diff`
2. each AC with its test and PASS/FAIL (from `test-report.md`)
3. the review verdict and every finding
4. evals run, with pass rates, or "not run"
5. the run log: agent calls, rounds, tokens per agent

Then ask: commit and open a PR, change something, or stop. Wait for a clear
yes. Don't commit on any other signal.

## 8. Commit and open the PR

On a yes:
1. Stage only the files in the diff you showed (`git add <paths>`), never
   `git add -A`. The `.agents/` folder is git-ignored and stays local.
2. Commit with a Conventional Commit message (`feat(<area>): ...` or
   `fix(<area>): ...`). No Co-Authored-By line, and no "Generated with"
   footer.
3. `git push -u origin <branch>`, then
   `/opt/homebrew/bin/gh pr create --base main` (gh is not on PATH). The
   description has: the problem from the spec, the ACs with their tests, the
   test-report verdict, the review verdict with any nits, evals with pass
   rates or "not run", and a line saying the change was built with `/feature`.
4. Give the user the PR link. Never merge it.

## Rules for the whole run

- Agents talk through files in `.agents/work/<slug>/`, not through your
  memory of earlier steps. Before each call, check the file the agent needs
  exists.
- Check agent claims before you repeat them to the user: a passing test,
  an unchanged lock, a file:line. Run the command or open the file.
- Never edit the spec, the tests or the code yourself to get past a step.
- When any cap is hit (including the token budget), or an agent's answer
  doesn't fit its report format, stop and ask the user. Show the latest
  handoff files.
