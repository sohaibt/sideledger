"""Turn stored rows into a receipt: text for people, markdown for a pull request, JSON and SARIF for tools."""
import json
import re
import time

from . import __version__

LIMITS = ("sideledger reads command text only. A side effect hidden inside a script is rated unknown at best, "
          "and nothing here proves a command did only what its text says. "
          "Only Bash commands are recorded, so MCP and other tools do not appear.")
LEVELS = dict(irreversible="error", unknown="warning", reversible="note")
SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
HOMEPAGE = "https://github.com/sohaibt/sideledger"


def build(rows, session, turn, show_all=False, unreviewed_elsewhere=0):
    shown = [r for r in rows if show_all or r["categories"] != "local" or r["rating"] != "reversible"]
    actions = [dict(
        id=r["id"],
        time=time.strftime("%Y-%m-%d %H:%M", time.localtime(r["ts"])),
        turn=r["turn"],
        cwd=r["cwd"],
        command=r["command"],
        categories=r["categories"].split(","),
        rating=r["rating"],
        rule=r["rule"],
        why=r["why"],
        destinations=r["destinations"].split(", ") if r["destinations"] else [],
        failed=bool(r["failed"]),
        reviewed=r["acked_at"] is not None,
    ) for r in shown]
    return dict(session=session, turn=turn, total=len(rows), local_hidden=len(rows) - len(shown), actions=actions,
                unreviewed_elsewhere=unreviewed_elsewhere, limits=LIMITS)


def action_lines(action):
    tags = []
    if action["failed"]:
        tags.append("failed, may have partly run")
    if action["reviewed"]:
        tags.append("reviewed")
    head = "  #%d %s  %s  %s" % (action["id"], action["time"], ",".join(action["categories"]), action["command"])
    lines = [head, "      why: " + action["why"]]
    if action["destinations"]:
        lines.append("      to:  " + ", ".join(action["destinations"]))
    if tags:
        lines.append("      note: " + "; ".join(tags))
    return lines


def to_text(data):
    where = "turn %d" % data["turn"] if data["turn"] is not None else "all turns"
    lines = ["sideledger receipt: session %s, %s" % (data["session"], where), ""]
    if not data["actions"]:
        lines += ["No Bash command here reached outside the repo, as far as its text shows.", ""]
    for rating in ("irreversible", "unknown", "reversible"):
        group = [a for a in data["actions"] if a["rating"] == rating]
        if group:
            lines.append("%s (%d)" % (rating.upper(), len(group)))
            for action in group:
                lines += action_lines(action)
            lines.append("")
    if data["local_hidden"]:
        noun = "command" if data["local_hidden"] == 1 else "commands"
        lines += ["%d local %s hidden (--all shows them)." % (data["local_hidden"], noun), ""]
    if data["unreviewed_elsewhere"]:
        lines += ["Also %d unreviewed irreversible action(s) not on this receipt. See: sideledger check --all" % data["unreviewed_elsewhere"], ""]
    lines.append("Limits: " + data["limits"])
    return "\n".join(lines)


def to_json(data):
    return json.dumps(data, indent=2)


def to_sarif(data):
    rule_ids, rules, results = [], [], []
    for action in data["actions"]:
        if action["rule"] not in rule_ids:
            rule_ids.append(action["rule"])
            rules.append(dict(id=action["rule"], shortDescription=dict(text=action["why"])))
        result = dict(
            ruleId=action["rule"],
            ruleIndex=rule_ids.index(action["rule"]),
            level=LEVELS[action["rating"]],
            message=dict(text=action["command"] + ": " + action["why"]),
            locations=[dict(logicalLocations=[dict(fullyQualifiedName="%s/turn-%d" % (data["session"], action["turn"]), kind="module")])],
            properties=dict(rating=action["rating"], categories=action["categories"], destinations=action["destinations"],
                            failed=action["failed"], time=action["time"], cwd=action["cwd"]),
        )
        if action["reviewed"]:
            result["suppressions"] = [dict(kind="external")]
        results.append(result)
    driver = dict(name="sideledger", version=__version__, informationUri=HOMEPAGE, rules=rules)
    run = dict(tool=dict(driver=driver), results=results, properties=dict(limits=data["limits"], unreviewedElsewhere=data["unreviewed_elsewhere"]))
    doc = dict(version="2.1.0", runs=[run])
    doc["$schema"] = SARIF_SCHEMA
    return json.dumps(doc, indent=2)


def _code(text):
    """Inline code that survives backticks in the command."""
    text = " ".join(text.split())
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") or fence != "`" else ""
    return fence + pad + text + pad + fence


def to_markdown(data):
    """For a pull request description. Leaves out the folder, which can hold your user name."""
    where = "turn %d" % data["turn"] if data["turn"] is not None else "all turns"
    lines = ["### sideledger receipt", "", "Session %s, %s. Bash commands an agent ran that may reach outside the repo."
             % (_code(data["session"]), where), ""]
    if not data["actions"]:
        lines += ["No Bash command here reached outside the repo, as far as its text shows.", ""]
    for rating in ("irreversible", "unknown", "reversible"):
        group = [a for a in data["actions"] if a["rating"] == rating]
        if not group:
            continue
        lines.append("**%s (%d)**" % (rating.capitalize(), len(group)))
        lines.append("")
        for action in group:
            line = "- %s (%s): %s" % (_code(action["command"]), ", ".join(action["categories"]), action["why"])
            if action["destinations"]:
                line += " To: " + ", ".join(_code(d) for d in action["destinations"]) + "."
            if action["failed"]:
                line += " Failed, may have partly run."
            if action["reviewed"]:
                line += " Reviewed."
            lines.append(line)
        lines.append("")
    if data["local_hidden"]:
        noun = "command" if data["local_hidden"] == 1 else "commands"
        lines += ["%d local %s not shown." % (data["local_hidden"], noun), ""]
    lines.append("Limits: " + data["limits"])
    return "\n".join(lines)


NOTE_LINES = 5


def turn_note(rows):
    """A short note for the end of a turn, or None when nothing in it needs a look."""
    flagged = [r for r in rows if r["rating"] == "irreversible" or (r["rating"] == "unknown" and r["categories"] != "local")]
    unrated = sum(r["rating"] == "unknown" and r["categories"] == "local" for r in rows)
    if not flagged:
        return None
    irreversible = sum(r["rating"] == "irreversible" for r in flagged)
    counts = []
    if irreversible:
        counts.append("%d irreversible" % irreversible)
    if len(flagged) > irreversible:
        counts.append("%d unknown" % (len(flagged) - irreversible))
    lines = ["sideledger: this turn ran %s command(s) that may reach outside the repo:" % " and ".join(counts)]
    for row in sorted(flagged, key=lambda r: r["rating"] != "irreversible")[:NOTE_LINES]:
        command = " ".join(row["command"].split())
        if len(command) > 100:
            command = command[:97] + "..."
        lines.append("  %s  %s  %s" % (row["rating"], row["categories"], command))
    if len(flagged) > NOTE_LINES:
        lines.append("  and %d more" % (len(flagged) - NOTE_LINES))
    if unrated:
        lines.append("Also %d local command(s) it could not rate." % unrated)
    lines.append("Full receipt: sideledger receipt")
    return "\n".join(lines)


FORMATS = dict(text=to_text, json=to_json, sarif=to_sarif, markdown=to_markdown)
