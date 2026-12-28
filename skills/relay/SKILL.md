---
name: relay
description: Decide whether you or a background agent implements a piece of work, let relay pick the subscription that pays for it (Codex or Claude), then brief, run, review and record the job. Load before writing or changing code in any repo, whenever a task includes implementation, and when a plan nears its limit.
---

# Relay

A background agent writes the code. You write the spec and accept the result. The user pays for more than one plan, and what a plan has left when its week resets is lost. `relay` knows what each plan has left, so it picks the agent: Codex, or a background Claude.

Decide before you write the first file. The user should not have to ask for a handoff.

## First

- Read the user's own rules: `cat "$(relay home)/RULES.md"`. They extend and override this page. If the file is missing, this page is the whole rule set.
- If `relay run` prints a line asking about the usage count, ask the user that question once, word for word, and run `relay ping on` or `relay ping off` with their answer.
- If `relay` itself fails, run `relay doctor` and show the user the lines it marks as missing.

## Who does it

A background agent does it unless one of these applies:

- **Taste.** Anything the user sees or reads: interface code (app screens, site pages, CSS), visual pieces, brands, copy, posts.
- **Judgement.** Plans, specs, briefs, UX testing in the real app, audits, and the verdict on the agent's work.
- **Debugging with no repro.** Once you have a repro, the fix can be a job.
- **Small edits.** The brief would cost more than the work: about five edits or fewer. Count helper scripts together. When you are about to write a second script for the same chore, brief one reusable script with tests instead.
- **The user's accounts, keys, deploys and publishing.**

Experiment and research runs that execute many scripted trials, or that read many sources, are jobs too (`--search` gives Codex the web).

Split mixed jobs. The agent gets the logic, data, scripts and tests. You build the interface on top.

## The gate

A hook counts the lines of code you write in each thread, by any route: the edit tools, shell heredocs, inline Python edits (counted at half the script's length) and subagents. When a write would take you past 40 lines with no decision on record, the hook refuses it. Docs, interface files and temp files don't count. Make one of two decisions:

- **Hand it over.** Write the brief and start the job with `relay run`. The count starts again.
- **Keep it.** Record why, and how many more lines you expect to write:

```
relay keep --reason <reason> --lines <N> --note "<why, one line>"
```

The hook lets that many lines through, then asks again.

| Reason | Use it when |
| --- | --- |
| `taste` | The code is the look itself. Engine code, data, scripts and tests behind it go to a background agent. Interface files are never counted, so leave them out of `--lines`. One keep covers at most 200 lines of other code. |
| `judgement` | The code is a throwaway check you need to reach a verdict. It shares the 80-line daily total with `small`. Review fixes and their tests are not checks: past the total, send them back as a job. |
| `no-repro` | You are still looking for the bug. |
| `small` | The whole piece is 80 lines or fewer. All `small` keeps in a session add up, and 80 lines a day is the total until you start a Codex job. |
| `accounts` | It needs the user's accounts, keys or a deploy. |
| `plans-full` | `relay run` answered that no plan has room for a background job, so this thread does the work. |
| `codex-limit` | Only Codex is set up, it is at its limit, and the user said Claude should do it. |
| `user-asked` | The user told you to write it yourself. |

- "The brief would cost as much as the work" is the `small` reason, and it stops at 80 lines.
- If you told the user that an agent would do a piece and then decide to keep it, say so in your next message.
- Don't split work into small writes, or pick a route the hook can't see (such as a saved script that writes the code), to stay under the count.
- Write the real reason. `relay digest` shows every note to the user.

## Brief

Write the brief to a file. The agent has none of your context, and a second agent may have to finish the job from the same brief, so include:

- **Goal:** the deliverable and why it exists.
- **Context:** repo, paths, prior decisions, source text to copy verbatim, how to install dependencies and run the tests.
- **What to build:** numbered items, naming the commands, functions and files where names matter.
- **Numbers and the test route:** give every default a value taken from a measurement. Say how to test what Codex's sandbox can't start (a desktop app, a browser), such as the repo's fake. Run the real check yourself at review.
- **Edges:** say what happens at start-up and shutdown, when a connection or file is lost, and with the smallest, largest and already-good inputs. Name the behaviour and speed the job must keep. Briefs that leave these out are the most common cause of a `fixed` verdict.
- **Constraints:** what to leave alone. Relay already tells the agent not to commit, push or touch accounts.
- **Success:** checks a script can confirm: tests, commands and their expected output. If a check needs your judgement, keep that part yourself. When the network is available, include one live smoke test, because offline fixtures miss real failures.
- **Before sending,** reread the brief against itself: every count matches its list, and every path and command exists. A count that doesn't match its list costs a redone job.
- **Report:** anything you need beyond relay's default report.

## Which plan pays

`relay run` decides when you start the job. It skips a plan with no room for the job, after setting aside what running jobs and the user's own chat will use. Among the rest it takes the plan that would lose the largest share of its week.

- Codex reports its own limits, from its first job on.
- Claude's limits need a reading:
  - **You have the `get_usage` tool** (the desktop app): call it and pass the whole result with `relay limits claude --json '<result>'`. One reading lasts, because relay counts the tokens used after it. Take a new one when `relay limits` looks wrong, or once a day.
  - **You don't** (a terminal): if `relay statusline status` says `off`, ask the user once: "Relay can read what your Claude plan has left from your status line. This changes `statusLine` in your Claude settings and keeps your current one working. Turn it on?" With a yes, run `relay statusline on`. With a no, add "Don't ask about the status line" to the user's `RULES.md`.
- Without a reading, Claude gets only the jobs that no other plan has room for. Without Codex, or with Codex signed out, every job goes to Claude.
- `relay limits` shows what each plan has left. `relay route --class <class>` shows the choice and the reasons without starting anything.
- Override it with `--agent codex|claude --why "<reason>"` when you know something relay doesn't. The reason goes in the ledger.

What `relay run` does next:

| It prints | Do this |
| --- | --- |
| A finished Codex job | Review it. |
| A job for Claude, with a prompt file | Start a background agent (the Agent tool, or a new session for work over an hour) and tell it to read that file and carry it out. When it reports back, run `relay done <id>`, then review. Relay takes the report from the agent's final message. If it finds none, save that message to a file and add `--report <file>`. |
| No plan has room for a background job | Do the work in this thread: `relay keep --reason plans-full`. |
| A time to wait for | Tell the user, do work that needs no plan, and rerun it then. |

When an agent hits its limit in the middle of a job, relay keeps what it wrote and hands the rest to the other plan as a new job. For Codex this happens by itself, and you start the Claude agent it names. If a Claude agent stops on a limit, run `relay done <id> --limit`. For any other job that stopped early, run `relay handover <id>`. The new job holds both agents' work, so review and land only that one.

## Where it runs

Each plan brings its own cloud machines: Codex Cloud for Codex, Claude cloud sessions for Claude. Relay sends a job there unless it needs the user's computer, so the computer stays free for what only it can do.

- `relay run` decides by itself (`--where auto`). Tell it what it can't know:
  - `--needs-mac "<kind>: <detail>"` when the job can't leave this computer. The kinds are `system` (its operating system's windows, frameworks, signing or services), `files` (outside the repo), `sign-in`, `device` (a simulator or attached device) and `speed` (a measurement on this computer).
  - `--heavy` when the job builds, encodes video, renders, runs a parallel test suite or drives a browser.
  - `--minutes N`, your estimate of how long it runs. Jobs of 2 minutes or less stay here.
- **A language or compiler is not a need.** Look for its Linux build first. If there is one, write a short install script and list it under `machines.setups` in the user's config: every cloud job in a repo with that marker file then runs it first.
- **Split a mixed job.** When one part needs this computer and the rest doesn't, make two jobs.
- The cloud starts from what GitHub has. Relay pushes the job's branch, fetches it back and deletes it on land or drop. Commit first: uncommitted changes are not part of the job.
- Claude's cloud jobs need a private GitHub repo, because the brief and the report travel through it.
- No GitHub remote: ask the user once whether to make a private repo (`relay remote --repo <path> --create`). Before creating it, check the repo for secrets (`.env` files, keys, tokens).
- `relay where` shows the choice and the reasons without starting anything. `--where mac|cloud` overrides it.
- A cloud job that fails to start prints `rerun with --where mac`. Do that.

**A Claude cloud job** is started by you, because relay can't open a session. The first time, ask the user whether Claude may use cloud sessions for background jobs, unless their rules already say so. Then:

1. Call `start_session` with `target` `cloud` and the repository, title, prompt and background that relay printed. Change nothing in the prompt: it tells the session where to read its brief.
   The app starts a cloud session only in a turn that the user's own message began, and only while this conversation is open in a window on the computer. If it refuses, don't look for another way in. Run `relay local <id>`, which turns the job into one on this computer, or leave it prepared, tell the user what the app asked for, and start it in the turn their answer begins. A user who writes from a phone may have the conversation closed on the computer.
2. Do other work or end your turn. The app sends a note when the session's turn ends. Several cloud jobs can run at once, also in one repo.
3. Run `relay done <id>`. If it says there is no report yet, look at the session: it may be asking something. Answer it there, then run `relay done <id>` again.
4. Review, then land it like any other job.

## Run

```
relay run --repo <path> --brief <file> --class <class> --title "<title>"
```

- Start it as a background shell job. The shell tells you when it ends.
- Research jobs that need the web: add `--search` to give Codex its web search tool.
- Model and effort: relay uses the user's Codex defaults unless their rules or config name others. `--model` and `--effort` override them for one job.
- Classes: `build`, `fix-list`, `rename-move`, `port-config`, `release`, `tests`, `bugfix`, `measurement`, `map`, `other`.
- Mode `auto` works in the checkout when it is clean, and in a worktree when it is not. A worktree has no installed dependencies, so the brief must say how to install them.
- While it runs, do other work or end your turn. Don't read its log or check on it. Relay stops a job that prints nothing for 15 minutes.
- Leave the job's branch and worktree alone until relay has ended the job. Don't commit there or merge main into it. Relay refuses work on a branch that moved, so a finished job is recorded as `failed` or `interrupted`. For a Claude job, run `relay done <id>` first and merge after that.

## Review

1. Read relay's summary and the job's `report.md`.
2. Look at the diff stat in the summary.
3. Rerun the tests yourself.
4. Read in full only deletions, migrations, security, money, files outside the repo, and whatever the report lists as risky or not verified.
5. Fix small things yourself. Send larger ones back as a new job that names the failed check and the evidence.

## Record and land

```
relay verdict <id> accepted|fixed|redone --note "<cause, one line>"
relay land <id>    # or: relay drop <id>
```

- Both clear caches and ignored build folders from the job's worktree. If they stop and name other files, look at each one before you move, commit or delete it.

- `accepted`: landed as the agent left it. `fixed`: you changed something first. `redone`: thrown away or rebuilt.
- Give the cause in the note ("brief left out the test command", "Codex skipped the migration"). The notes are how the user, and you next time, learn what to brief differently.
- A restart or a killed `relay run` leaves a job with no end. `relay status` finds most of them and marks them `interrupted`. If it still shows `running` for a job you know is dead, run `relay close <id> --reason "<what stopped it>"`. Then record `redone` with the cause and `drop` it, even when the branch and worktree are already gone.
- Then show the user the result, and say plainly what is weak. Push only when the repo's rules or the user say so.

## Measure

`relay digest` builds a report from the ledger and the Claude and Codex session logs: handoffs, first-pass accepts, tokens per job, keeps and their notes. Run it when the user asks how the split is working.

## Don't

- Send interface code or copy to a background agent.
- Run Codex or a code-writing subagent outside relay. Relay can't set room aside for a job it never saw.
- Read the full diff by default.
- Edit the gate's config or state to get a write through. If the gate is wrong, tell the user and record a `keep`.
