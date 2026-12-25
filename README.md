# Relay Machine

Claude writes the spec and judges the result. A background agent writes the code, on whichever of your plans has room: Codex, or Claude itself.

Relay Machine is a Claude Code plugin for people who pay for both Claude and ChatGPT. It has four parts:

- **A skill** tells Claude which work to hand over, and how to brief, review and merge it.
- **A chooser** reads what each plan has left and gives the job to the plan that would otherwise waste the most. When a plan hits its limit in the middle of a job, the other plan continues from the partial work.
- **A hook** makes the handoff happen. It counts the lines of code Claude writes in a session. Past 40 lines, Claude must either start a background job or record why it keeps the work.
- **A ledger** records every job, every verdict and the tokens each side spent.

It also places each job on your computer or on its plan's own cloud machines (Codex Cloud, or a Claude cloud session), so your computer stays free for work that needs it.

## Install

```
claude plugin marketplace add shomoD9/relay-machine
claude plugin install relay-machine@relay-machine
```

Relay Machine needs Claude Code, Python 3.9 or later, and git. It runs on macOS and Linux.

Install the [Codex CLI](https://github.com/openai/codex) and sign in with your ChatGPT plan to use both. Without it, every job goes to Claude.

Ask Claude to run `relay doctor` to check your setup.

### In a terminal

In the Claude desktop app, Claude can look up what your plan has left. In a terminal it can't, but Claude Code passes the numbers to your status line. Ask Claude to run `relay statusline on`, and Relay Machine reads them there. Your own status line stays as it is. `relay statusline off` undoes it.

## How a job goes

1. You ask Claude for something that needs code.
2. Claude writes a brief: the goal, the context, what to build, how to test it and what success looks like.
3. `relay run` gives the job a branch of its own, on your computer or in the cloud, and a background agent (Codex or Claude) does it.
4. Claude reads the agent's report, reruns the tests, and records a verdict: `accepted`, `fixed` or `redone`.
5. `relay land` merges the branch, or `relay drop` discards it.

You only do the first step. Claude runs the commands.

Claude keeps work where its judgement is the product:
- interface code and copy;
- plans, specs and reviews;
- debugging before there is a repro;
- edits too small to brief.

The hook asks Claude to say which of these applies each time.

## Your rules

Put your own rules in `~/.relay-machine/RULES.md`. Claude reads them before the skill's defaults. Examples: which models Codex should use, which folders count as interface code, which repos may go to the cloud.

Settings go in `~/.relay-machine/config.json`. The defaults are in [`config/relay.json`](config/relay.json).

## What it measured for me

I built Relay Machine for my own work. Between 2 and 25 December 2026, Claude handed over 103 jobs. Of the 101 that got a verdict:
- 60 were accepted as the agent left them;
- 31 were accepted after fixes;
- 10 were thrown away or redone.

Before the hook, the skill alone did not make Claude hand work over: five rewrites of its wording had not helped. The hook went in on 11 December. From 12 to 16 December, all 11 sessions with code to write handed some of it over, 10 of them without being asked.

`relay digest` shows you the same numbers for your own sessions.

## Usage count

On first use, Claude asks whether Relay Machine may count anonymous weekly use. If you say yes, it sends one message a week: a random install ID, the name `relay-machine`, the version and the date. Nothing about your code or your sessions is ever sent. Change your answer with `relay ping on` or `relay ping off`. `DO_NOT_TRACK=1` turns it off. The counts are public at [shomo.dev/numbers](https://shomo.dev/numbers).

## Licence

MIT. Made by [Shomo](https://shomo.dev).
