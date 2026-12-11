"""sideledger command line."""
import argparse
import json
import os
import pathlib
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time

from . import __version__, receipt, store

HOOK_SUFFIX = " -m sideledger hook"
# PostToolUseFailure matters: a deploy that exits non-zero may still have changed something.
HOOK_EVENTS = (("UserPromptSubmit", None), ("PostToolUse", "Bash"), ("PostToolUseFailure", "Bash"))
# Optional: shows a short note when a turn ends, if that turn ran something irreversible or unknown outside the repo.
TURN_END = ("Stop", None)
PRE_COMMIT_MARK = "# Added by sideledger install --pre-commit"
DEFAULT_SETTINGS = str(pathlib.Path.home() / ".claude" / "settings.json")
# uvx and pipx run start sideledger from a cache. A hook that points there stops working, without a word,
# the day that cache is cleaned.
TEMPORARY_INTERPRETER = re.compile(r"[/\\]uv[/\\](?:cache[/\\])?(?:archive|environments|builds)-v\d+[/\\]"
                                   r"|[/\\]pipx[/\\]\.cache[/\\]", re.I)
INSTALL_HINT = "Install it as a tool instead (pipx install sideledger, or uv tool install sideledger), then run sideledger install again."


def _temporary_interpreter(path):
    cache = os.environ.get("UV_CACHE_DIR")
    # abspath, not realpath: the venv's python links out of the cache, and the link is what the hook runs.
    if cache and os.path.abspath(path).startswith(os.path.abspath(cache).rstrip(os.sep) + os.sep):
        return True
    return bool(TEMPORARY_INTERPRETER.search(path))


def _log_hook_error(exc):
    # The type name only: an exception message could quote the payload.
    try:
        os.makedirs(store.home(), mode=0o700, exist_ok=True)
        with open(store.home() / "hook-errors.log", "a") as log:
            log.write(time.strftime("%Y-%m-%d %H:%M") + " " + type(exc).__name__ + "\n")
    except OSError:
        pass


def cmd_hook(_args):
    """Called by Claude Code. Always exits 0 and never blocks or steers the agent.

    It prints nothing, except at the end of a turn that ran something irreversible or unknown outside the repo.
    Then it prints a systemMessage, which Claude Code shows to the person and does not give to the agent.
    """
    try:
        event = json.load(sys.stdin)
        name, session = event.get("hook_event_name"), event.get("session_id") or "unknown"
        if name == "UserPromptSubmit":
            conn = store.connect()
            store.next_turn(conn, session)
            conn.close()
        elif name in ("PostToolUse", "PostToolUseFailure") and event.get("tool_name") == "Bash":
            command = (event.get("tool_input") or dict()).get("command")
            if command:
                conn = store.connect()
                cwd = os.path.realpath(event.get("cwd") or os.getcwd())
                store.record(conn, session, cwd, command, name == "PostToolUseFailure")
                conn.close()
        elif name == "Stop":
            conn = store.connect()
            turn = store.current_turn(conn, session)
            note = receipt.turn_note(store.actions(conn, session, turn)) if turn is not None else None
            conn.close()
            if note:
                print(json.dumps(dict(systemMessage=note)))
    except Exception as exc:
        _log_hook_error(exc)
    return 0


def _load_settings(path):
    if not path.exists():
        return dict()
    settings = json.loads(path.read_text())
    if not isinstance(settings, dict) or not isinstance(settings.get("hooks", dict()), dict):
        raise ValueError("expected an object with a hooks object")
    for entries in settings.get("hooks", dict()).values():
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise ValueError("expected each hook event to hold a list of objects")
    return settings


def _is_ours(hook):
    return isinstance(hook, dict) and str(hook.get("command", "")).endswith(HOOK_SUFFIX)


def _without_ours(entries):
    kept = []
    for entry in entries:
        hooks = entry.get("hooks")
        if isinstance(hooks, list) and any(_is_ours(h) for h in hooks):
            entry = dict(entry, hooks=[h for h in hooks if not _is_ours(h)])
            if not entry["hooks"]:
                continue
        kept.append(entry)
    return kept


def _git_hooks_dir():
    found = subprocess.run(["git", "rev-parse", "--git-path", "hooks"], capture_output=True, text=True)
    if found.returncode != 0 or not found.stdout.strip():
        return None
    return pathlib.Path(found.stdout.strip()).resolve()


def install_pre_commit():
    """Add a Git pre-commit hook to this repo. Never changes a hook that someone else wrote."""
    try:
        hooks = _git_hooks_dir()
    except OSError:
        hooks = None
    if hooks is None:
        print("sideledger: this folder is not in a Git repo, so no pre-commit hook was added.", file=sys.stderr)
        return 2
    path = hooks / "pre-commit"
    if path.exists():
        text = path.read_text(errors="replace")
        if "sideledger check" in text:
            print("sideledger: %s already runs sideledger check." % path)
            return 0
        print("sideledger: %s already exists, so it was not changed. Add this line to it: sideledger check || exit 1" % path,
              file=sys.stderr)
        return 1
    hooks.mkdir(parents=True, exist_ok=True)
    # The full interpreter path, like the Claude Code hooks: Git may run this with another PATH.
    path.write_text("#!/bin/sh\n%s\nexec %s -m sideledger check\n" % (PRE_COMMIT_MARK, shlex.quote(sys.executable)))
    path.chmod(0o755)
    print("sideledger: added %s. Commits in this repo now stop while it has unreviewed irreversible actions." % path)
    return 0


def cmd_install(args):
    if getattr(args, "pre_commit", False):
        return install_pre_commit()
    # realpath: settings files are often symlinks into a dotfiles repo, and replacing the link would break that.
    path = pathlib.Path(os.path.realpath(args.settings))
    try:
        settings = _load_settings(path)
    except ValueError as exc:
        print("sideledger: did not change %s, it is not valid settings JSON: %s" % (args.settings, exc), file=sys.stderr)
        return 2
    # The full interpreter path, because Claude Code may not have this venv on its PATH.
    command = shlex.quote(sys.executable) + HOOK_SUFFIX
    hooks = settings.setdefault("hooks", dict())
    # Take all of ours out first, so a hook that is no longer wanted (such as the turn note) does not stay behind.
    for event in list(hooks):
        hooks[event] = _without_ours(hooks[event])
        if not hooks[event]:
            del hooks[event]
    wanted = () if args.remove else HOOK_EVENTS + ((TURN_END,) if args.turn_receipt else ())
    for event, matcher in wanted:
        entry = dict(hooks=[dict(type="command", command=command)])
        if matcher:
            entry["matcher"] = matcher
        hooks.setdefault(event, []).append(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".settings-")
    with os.fdopen(fd, "w") as out:
        json.dump(settings, out, indent=2)
        out.write("\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    if args.remove:
        print("sideledger: hooks removed from %s. Your ledger is kept in ~/.sideledger." % args.settings)
    else:
        print("sideledger: hooks added to %s. New Claude Code sessions will be recorded." % args.settings)
        if _temporary_interpreter(sys.executable):
            print("sideledger: warning: the hooks point to %s, which is in a temporary cache (uvx or pipx run). "
                  "Recording stops when that cache is cleaned. %s" % (sys.executable, INSTALL_HINT), file=sys.stderr)
    return 0


def _our_interpreters(settings_path):
    """The interpreters our hooks run, by event. None if the settings file cannot be read."""
    try:
        settings = _load_settings(pathlib.Path(os.path.realpath(settings_path)))
    except (OSError, ValueError):
        return None
    found = dict()
    for event, entries in settings.get("hooks", dict()).items():
        for entry in entries:
            for hook in entry.get("hooks") or []:
                if _is_ours(hook):
                    try:
                        found[event] = shlex.split(hook["command"])[0]
                    except (ValueError, IndexError):
                        found[event] = hook["command"]
    return found


def _broken_hooks(settings_path):
    """Our hooks whose interpreter is gone. Claude Code then fails them, and nothing gets recorded."""
    found = _our_interpreters(settings_path) or dict()
    return sorted({path for path in found.values() if not os.access(path, os.X_OK)})


def cmd_doctor(args):
    problems, notes = [], []
    found = _our_interpreters(args.settings)
    if found is None:
        problems.append("%s is not valid settings JSON." % args.settings)
        found = dict()
    missing = [event for event, _ in HOOK_EVENTS if event not in found]
    if missing:
        problems.append("No sideledger hook for %s in %s. Run: sideledger install" % (", ".join(missing), args.settings))
    for path in sorted(set(found.values())):
        if not os.access(path, os.X_OK):
            problems.append("The hooks run %s, which no longer exists, so nothing is recorded. %s" % (path, INSTALL_HINT))
        elif _temporary_interpreter(path):
            problems.append("The hooks run %s, from a temporary cache. Recording stops when that cache is cleaned. %s"
                            % (path, INSTALL_HINT))
        else:
            notes.append("Hooks run %s." % path)
    errors = store.home() / "hook-errors.log"
    if errors.exists():
        problems.append("Some commands may not have been recorded. See %s, and delete it once you have looked." % errors)
    store.connect().close()
    notes.append("Ledger: %s" % (store.home() / "ledger.db"))
    if TURN_END[0] in found:
        notes.append("A short note shows at the end of a turn that needs a look.")
    else:
        notes.append("No note at the end of a turn (sideledger install adds it).")
    for line in notes:
        print("sideledger: ok: " + line)
    for line in problems:
        print("sideledger: problem: " + line)
    if not problems:
        print("sideledger: all good. New Claude Code sessions are recorded.")
    return 1 if problems else 0


def cmd_receipt(args):
    conn = store.connect()
    session = args.session
    if session is None or session == "latest":
        session = store.latest_session(conn, _scope()) or store.latest_session(conn)
    if session is None:
        print("No commands recorded yet.")
        return 0
    # No selection at all means the latest turn. Naming a session means all of it, unless a turn is named too.
    turn = args.turn
    if args.session is None and turn is None:
        turn = store.latest_turn(conn, session)
    rows = store.actions(conn, session, turn)
    if not rows:
        print("sideledger: nothing recorded for that session or turn.", file=sys.stderr)
        return 2
    shown = {r["id"] for r in rows}
    elsewhere = sum(r["id"] not in shown for r in store.unreviewed(conn))
    print(receipt.FORMATS[args.format](receipt.build(rows, session, turn, args.all, elsewhere)))
    return 0


def _scope():
    """The repo this command runs in: only that repo's actions should stop its commits."""
    try:
        found = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        if found.returncode == 0 and found.stdout.strip():
            return os.path.realpath(found.stdout.strip())
    except OSError:
        pass
    return os.path.realpath(os.getcwd())


def _short(row):
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["ts"]))
    return "  #%d %s  %s  %s" % (row["id"], when, row["categories"], row["command"])


def cmd_check(args):
    conn = store.connect()
    root = None if args.all else _scope()
    errors = store.home() / "hook-errors.log"
    if errors.exists():
        print("sideledger: warning: some commands may not have been recorded. See %s, and delete it once you have looked." % errors, file=sys.stderr)
    # A passing check means little if the hooks cannot run, so say so here, where people look.
    for path in _broken_hooks(args.settings):
        print("sideledger: warning: the hooks run %s, which no longer exists, so nothing is being recorded. "
              "See: sideledger doctor" % path, file=sys.stderr)
    rows = store.unreviewed(conn, root)
    unknown = len(store.unreviewed(conn, root, "unknown"))
    if rows:
        print("sideledger: %d unreviewed irreversible action(s):" % len(rows))
        for row in rows:
            print(_short(row))
            print("      why: " + row["why"])
        print("Look at them, then run: sideledger ack")
    else:
        print("sideledger: no unreviewed irreversible actions.")
    others = len(store.unreviewed(conn)) - len(rows)
    if others:
        print("Also %d unreviewed irreversible action(s) in other folders, which do not fail this check. See: sideledger check --all" % others)
    if unknown:
        print("Also %d unknown action(s), which do not fail this check. See: sideledger receipt --session latest" % unknown)
    print(receipt.LIMITS)
    return 1 if rows else 0


def cmd_ack(args):
    # Not a security boundary (an agent could edit the database), but it stops the easy way of clearing its own warning.
    if os.environ.get("CLAUDECODE"):
        print("sideledger: refused. This is running inside an agent session, and a person should review these actions.", file=sys.stderr)
        return 1
    conn = store.connect()
    if args.id:
        if store.ack(conn, args.id) != len(args.id):
            print("sideledger: an id was not found or was already reviewed.", file=sys.stderr)
            return 2
        print("sideledger: marked %d action(s) as reviewed." % len(args.id))
        return 0
    rows = store.unreviewed(conn, None if args.all else _scope())
    if not rows:
        print("sideledger: Nothing to review.")
        return 0
    store.ack(conn, [r["id"] for r in rows])
    print("sideledger: marked %d action(s) as reviewed:" % len(rows))
    for row in rows:
        print(_short(row))
    return 0


def cmd_retention(args):
    conn = store.connect()
    if args.days is not None:
        try:
            store.set_retention_days(conn, args.days)
        except ValueError as exc:
            print("sideledger: %s" % exc, file=sys.stderr)
            return 2
    print("sideledger: history is kept for %d days. Unreviewed irreversible actions stay until reviewed." % store.retention_days(conn))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="sideledger", description="A per-turn receipt of what a coding agent changed outside the repo.")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("hook", help="called by Claude Code, reads a hook payload on stdin").set_defaults(run=cmd_hook)
    install = sub.add_parser("install", help="add the hooks to Claude Code settings")
    install.add_argument("--settings", default=DEFAULT_SETTINGS)
    install.add_argument("--no-turn-receipt", dest="turn_receipt", action="store_false",
                         help="do not show a short note at the end of a turn that ran something irreversible or unknown")
    install.add_argument("--pre-commit", action="store_true",
                         help="instead, add a Git pre-commit hook that runs sideledger check to the repo you are in")
    install.set_defaults(run=cmd_install, remove=False)
    uninstall = sub.add_parser("uninstall", help="remove the hooks from Claude Code settings")
    uninstall.add_argument("--settings", default=DEFAULT_SETTINGS)
    uninstall.set_defaults(run=cmd_install, remove=True)
    doctor = sub.add_parser("doctor", help="check that the hooks are installed and can run")
    doctor.add_argument("--settings", default=DEFAULT_SETTINGS)
    doctor.set_defaults(run=cmd_doctor)
    show = sub.add_parser("receipt", help="print the receipt for a turn or session (default: the latest turn)")
    show.add_argument("--session", help="a session id, or latest. Without --turn, shows the whole session")
    show.add_argument("--turn", type=int)
    show.add_argument("--format", choices=sorted(receipt.FORMATS), default="text")
    show.add_argument("--all", action="store_true", help="also show local commands")
    show.set_defaults(run=cmd_receipt)
    check = sub.add_parser("check", help="exit 1 if this repo has unreviewed irreversible actions (for pre-commit)")
    check.add_argument("--all", action="store_true", help="look at every repo, not just this one")
    check.add_argument("--settings", default=DEFAULT_SETTINGS, help="the Claude Code settings whose hooks to check")
    check.set_defaults(run=cmd_check)
    ack = sub.add_parser("ack", help="mark unreviewed irreversible actions in this repo as reviewed")
    ack.add_argument("--all", action="store_true", help="every repo, not just this one")
    ack.add_argument("--id", type=int, action="append", help="only this action (any rating). Repeatable")
    ack.set_defaults(run=cmd_ack)
    retention = sub.add_parser("retention", help="show or set how many days of history to keep")
    retention.add_argument("days", type=int, nargs="?")
    retention.set_defaults(run=cmd_retention)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.run(args)
    except sqlite3.Error as exc:
        print("sideledger: cannot read the ledger in %s: %s" % (store.home(), exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
