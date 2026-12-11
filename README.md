# sideledger

A local CLI that gives you a per-turn receipt of what your coding agent changed **outside the repo**: deploys, pushes, database writes and cloud changes.

A clean Git diff can hide a dropped table. File rollback does not undo a deploy. sideledger records each Bash command your agent runs in Claude Code, rates whether it can be undone, and shows you a short note when a turn ran something that cannot be undone. With a pre-commit hook it also stops the commit until you have looked.

![sideledger terminal demo](https://raw.githubusercontent.com/sohaibt/sideledger/main/docs/sideledger-demo.gif)

Every command in the demo really runs, and the lines under it are its real output. [`docs/make_demo.py`](https://github.com/sohaibt/sideledger/blob/main/docs/make_demo.py) builds it.

```
sideledger receipt: session sess-1, turn 1

IRREVERSIBLE (2)
  #2 2026-11-03 02:24  deploy  fly deploy --access-token [REDACTED]
      why: Live to users once it runs. A rollback restores the code, not what happened while it was live.
  #3 2026-11-03 02:24  cloud  terraform apply -auto-approve
      why: Changes real infrastructure and can replace stateful resources. Reapplying old config does not bring data back.
      note: failed, may have partly run

1 local command hidden (--all shows them).

Limits: sideledger reads command text only. A side effect hidden inside a script is rated unknown at best, and nothing here proves a command did only what its text says. Only Bash commands are recorded, so MCP and other tools do not appear.
```

## Install

```sh
pipx install sideledger        # or: uv tool install sideledger
sideledger install
sideledger doctor              # checks that the hooks can run
```

Install it as a tool, as above. Do not use `uvx` or `pipx run` for `sideledger install`: they run from a cache, the hooks would point into it, and recording stops when that cache is cleaned. `sideledger install` warns if it sees this. Python 3.10 or newer, no dependencies. `sideledger install` adds four hooks to `~/.claude/settings.json` and keeps everything else in that file. Use `--settings PATH` for another file. New Claude Code sessions are then recorded.

| Hook | Why |
| --- | --- |
| `PostToolUse` (Bash) | Records each command. |
| `PostToolUseFailure` (Bash) | A deploy that exits non-zero may still have changed something. |
| `UserPromptSubmit` | Marks where a new turn starts. The prompt text is not stored. |
| `Stop` | When a turn ends, shows you a short note if that turn ran something irreversible, or something unknown outside the repo. It prints nothing otherwise, and it never blocks or steers the agent. Leave it out with `sideledger install --no-turn-receipt`. |

`sideledger uninstall` removes them again and leaves everything else in the file alone (your ledger in `~/.sideledger` is kept).

## Usage

```sh
sideledger receipt                          # the latest turn
sideledger receipt --turn 3                 # one turn of the latest session
sideledger receipt --session latest         # a whole session (or pass a session id)
sideledger receipt --all                    # include local commands
sideledger receipt --format markdown        # to paste into a pull request
sideledger receipt --format json            # or sarif

sideledger check                            # exit 1 if this repo has unreviewed irreversible actions
sideledger ack                              # mark them reviewed
sideledger ack --id 12                      # mark one action, of any rating
sideledger retention 30                     # keep 30 days of history (default 90)
sideledger doctor                           # exit 1 if the hooks are missing or cannot run
```

To stop commits while a repo has unreviewed irreversible actions, run this inside the repo:

```sh
sideledger install --pre-commit
```

It adds a Git pre-commit hook that runs `sideledger check`. If the repo already has a pre-commit hook, it leaves that hook alone and tells you the line to add to it: `sideledger check || exit 1`.

To show reviewers what ran, paste `sideledger receipt --session latest --format markdown` into the pull request. The ledger stays on your machine, so a CI job cannot see it. The markdown leaves out folder paths, because they can hold your user name. Read it before you post it: commands are redacted by pattern, and an unusual secret can get through.

`check` and `ack` look only at actions recorded in the current repo. `check` still mentions unreviewed actions in other folders, and `--all` covers every repo. `ack` refuses to run inside a Claude Code session, because a person should do the reviewing. That stops the easy route, but it is not a security boundary: an agent that wants to can edit the database or commit with `--no-verify`.

## Ratings

The ruleset is public: [`sideledger/rules.json`](https://github.com/sohaibt/sideledger/blob/main/sideledger/rules.json). Rules run in order and the first match wins. When a command has several parts, the worst rating is kept.

| Rating | Meaning |
| --- | --- |
| `reversible` | A normal follow-up undoes it, or it only reads. |
| `unknown` | The command text does not say. Scripts, unnamed tools and unclear targets land here. |
| `irreversible` | Data is destroyed or something is public, and a rollback will not fully undo it. |

Categories: `git-push`, `deploy`, `database`, `cloud`, `package-publish`, `network`, `local`. Ratings cover effects outside the repo. Changes inside it are for your Git diff to show.

## What is stored

A SQLite file at `~/.sideledger/ledger.db`, readable only by you. Set `SIDELEDGER_HOME` to move it. Nothing leaves your machine.

Stored: the redacted command, its rating, destinations, session, turn, folder and time. Never stored: prompts and tool output. Request bodies, heredoc bodies and SQL values in the command are removed by pattern, as are secrets, so an unusual form can get through. Inline script text (`python -c`, `mongosh --eval`), `redis-cli SET` values and custom request headers are kept after that redaction. Old history is deleted after the retention period, except unreviewed irreversible actions, which stay until reviewed.

## Limits

- **It reads command text only.** A deploy inside `./ship.sh` shows as `unknown`. It does not watch the network or block anything.
- **Bash only.** A deploy through an MCP tool or another agent tool is not recorded, so a clean receipt only speaks for Bash commands.
- **Anything not in the ruleset** shows on receipts as `local / unknown` ("not in the ruleset") and does **not** fail `check`.
- **Claude Code only** for now.

## How it is different

Audit tools such as Gryph and hooklens log what the agent did. Checkpoint tools such as Reviu and Turnal restore or explain repo state. sideledger answers a narrower question: what did this turn change outside the repo, and can it be undone? It complements those tools. (Based on their public descriptions.)

## Development

```sh
python3 -m unittest discover -s tests -t .
```

The tests include labelled command and secret sets that measure detection, false alarms and secret leakage.

To rebuild the demo GIF after a change to the output: `pip install pillow`, then `python docs/make_demo.py`.

## License

MIT

## Related open-source tools

- [agent-readback](https://github.com/sohaibt/agent-readback) — Verify what an AI agent actually changed in files, SQLite rows, or API records.
- [arabic-pii](https://github.com/sohaibt/arabic-pii) — Mask Saudi/GCC IDs, IBANs, phones, and Arabic names before they reach an LLM (includes a Claude Code hook).
