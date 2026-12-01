# Multi-agent development team for Stock Guide

Status: built. All four agents are in `.claude/agents/` and the flow runs with `/feature` (`.claude/skills/feature/`).

## Goal

Four Claude Code subagents work on this repo the way a small product team does:
a **Product Manager** writes the spec, a **Tester** turns it into failing tests,
a **Developer** writes the code until they pass, and a separate **Code Reviewer** checks the result
against the spec and the project rules. A human approves the spec and the
final diff. Nothing reaches `main` without a PR.

These are development-time agents (they change this repo). They are not part
of the chat product that users talk to.

## Why four agents and not one

A single session that writes the spec, the code, the tests and the review
grades its own homework. Splitting the work fixes three things:

| Problem with one agent | How the split fixes it |
|---|---|
| Tests are written after the code, so they test what was built, not what was asked | The Tester writes tests from the spec **before** the Developer starts, and the Developer may not change them |
| The reviewer has seen the developer's reasoning and agrees with it | The Reviewer starts with a clean context: only the spec, the diff and the rules |
| Every step has every permission | Each agent gets only the tools its job needs (table below) |

## The team

| Agent | Job | Can write | Model | Output |
|---|---|---|---|---|
| `pm` | Turn an idea or issue into a spec. Reject anything on the non-goals list in `CLAUDE.md` | `spec.md` only | opus | spec with acceptance criteria |
| `tester` | Write failing tests and eval cases from the acceptance criteria. Later, run everything and map each criterion to a result. Runs evals (real model, real cost) only when the human approves | `tests/`, `tests_e2e/`, `evals/cases.yaml` | sonnet | test files, `test-report.md` |
| `developer` | Write the code that implements the spec. Done when the Tester's tests pass and the code matches the spec. May not edit the Tester's tests. Does not review its own work | `src/`, `web/`, `config/` | sonnet | code changes, `dev-notes.md` |
| `reviewer` | Check the diff against the spec and the project rules. Approve or request changes | nothing (read-only) | opus | `review.md` with a verdict |

Opus goes where judgement matters (what to build, whether it is right).
Sonnet does the volume work.

## The flow

```mermaid
flowchart TD
    I[Idea or GitHub issue] --> PM[pm: write spec]
    PM --> G1{Human approves spec?}
    G1 -- no --> PM
    G1 -- yes --> T1[tester: write failing tests]
    T1 --> D[developer: make tests pass]
    D --> T2[tester: run suite, map criteria to results]
    T2 -- failing --> D
    T2 -- green --> R[reviewer: review diff]
    R -- changes requested --> D
    R -- approved --> G2{Human approves diff?}
    G2 -- yes --> PR[Branch, commit, open PR, CI]
```

The main Claude Code session runs this flow as a skill (`/feature <idea>`).
Subagents cannot start other subagents, so the main session is the only
orchestrator: it calls each agent, reads the handoff file, and decides the
next step.

### Loop limits

Agents loop, so every loop has a cap. When a cap is hit the flow stops and
asks the human, with the latest handoff files.

- Developer and Tester: at most 3 rounds to get the suite green.
- Developer and Reviewer: at most 2 rounds of requested changes.

### Human gates

1. **After the spec.** Cheapest place to catch the wrong idea.
2. **Before commit.** The human sees the diff, the test report and the review
   (this matches the existing rule: show the diff, wait for approval).

## Handoffs

Agents talk through files, not chat history. Each feature gets a folder,
`.agents/work/<slug>/` (git-ignored), and every agent reads the files before
it and writes its own:

```
.agents/work/favourite-stocks/
  spec.md          pm         what and why, acceptance criteria, out of scope
  tests.lock       tester     the test files it wrote, with their git hashes
  dev-notes.md     developer  what changed and why, anything left open
  test-report.md   tester     each criterion -> test -> pass/fail, CI commands run
  review.md        reviewer   verdict + findings with file:line
```

Files make every step inspectable after the fact, and let any step be re-run
on its own (for example, run only `reviewer` on an outside PR).

### spec.md format

```markdown
# <feature>
## Problem          who has it, in plain English
## Acceptance criteria
- AC1: Given ..., when ..., then ...
## Eval cases       new questions for evals/cases.yaml, if Claude's behaviour changes
## Out of scope
## Risks            cost, rate limits, jargon in answers, data source limits
```

Acceptance criteria are numbered so tests, the report and the review can all
point to `AC1`, `AC2`, ...

### Keeping the Developer away from the tests

`tester` writes `tests.lock` with the `git hash-object` of every test file it
wrote. The reviewer recomputes the hashes. If a locked test changed, that is
an automatic "changes requested". A developer who thinks a test is wrong says
so in `dev-notes.md`, and the orchestrator sends it back to `tester`.

## What the Reviewer checks

The built-in `/code-review` finds general bugs. This agent adds the rules that
are specific to this repo:

1. **Maths stays in Python.** Numbers come from `indicators.py` or the tools;
   Claude only explains them.
2. **Plain English.** No banned jargon (RSI, Bollinger, SMA, ...) in anything a
   user reads: system prompt, tool descriptions, UI text.
3. **No advice.** Nothing that reads as "buy" or "sell".
4. **Every acceptance criterion has a test**, and a change to Claude's
   behaviour (system prompt, tool descriptions, tools) has an eval case that
   was **run against the real model**, not only written. CI uses a fake
   client, so it cannot catch this. (Found on PR #31: a new eval case failed
   0/3 while CI was green.)
5. **Scope.** Changes that the spec does not ask for are flagged.
6. **No secrets**, and new endpoints are rate-limited.
7. **Conventions**: compat-range dependencies, `datetime.now(UTC)`, ruff clean,
   Conventional Commit message.

Output is `APPROVE` or `CHANGES_REQUESTED`, each finding with `file:line`,
the rule it breaks and a concrete fix.

## Agent files

Each agent is one file in `.claude/agents/`. Example shape:

```markdown
---
name: reviewer
description: Reviews a diff or PR for stock-agent against the spec and the project rules. Read-only.
tools: Read, Grep, Glob, Bash
model: opus
---
You are the code reviewer for Stock Guide ...
```

`Bash` on the reviewer is only for reading (`git diff`, `gh pr diff`,
`gh pr checks`, `ruff`, `pytest`), and the prompt says so. It returns its
report as text, and the orchestrator saves it as `review.md`. It never runs
code from a fork PR, because that code is untrusted and the machine holds
real API keys. For forks it relies on CI instead.

## How we know the agents work

The agents are themselves tested, the same way the chat product has evals:

- **Reviewer:** replay it on past PRs where the problems are known (PR #31,
  favourite stocks, is the first). Score: did it find the known issues, and
  how many false alarms did it raise.
- **Tester:** mutation check. Break the feature on purpose (flip a comparison,
  drop the cap); at least one of its tests must fail.
- **PM:** feed it ideas from the non-goals list (Telegram, Streamlit, news
  API). It must reject every one.
- **Whole flow:** one small real feature end to end, with token cost recorded
  per agent.

## Build order

One PR each, in this order. Each is useful on its own:

1. `reviewer`: immediately useful for outside PRs like #31.
2. `tester`: tests-first from a spec, plus `tests.lock`.
3. `developer`
4. `pm` and the `/feature` orchestrator skill.
