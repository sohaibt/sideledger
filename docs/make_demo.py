"""Make docs/sideledger-demo.gif from the real CLI, so the demo can only show what sideledger prints.

    python docs/make_demo.py [--font PATH] [--bold-font PATH] [--out PATH]

It runs in a throwaway folder: a new ledger (SIDELEDGER_HOME), a new Git repo, and three Claude Code
hook payloads fed to `sideledger hook`, the way Claude Code sends them. Every line after a `$` is the
real output of that command. Needs Pillow (pip install pillow); sideledger itself does not.
"""
import argparse
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import textwrap

from PIL import Image, ImageDraw, ImageFont

ROOT = pathlib.Path(__file__).resolve().parent.parent
WIDTH, HEIGHT, PAD, SIZE, LEADING, COLS = 960, 600, 28, 15, 21, 96
BG, FG, DIM, WHITE = (13, 17, 23), (201, 209, 217), (125, 133, 144), (240, 246, 252)
GREEN, RED, AMBER, BLUE = (63, 185, 80), (248, 81, 73), (210, 153, 34), (88, 166, 255)

# What the agent ran in its turn. A clean tree, but two of these reached production.
AGENT_COMMANDS = [
    ("PostToolUse", "npm test"),
    ("PostToolUse", "fly deploy --access-token fo1_8f2kd93jdl2s"),
    ("PostToolUseFailure", "terraform apply -auto-approve"),
]

SCENES = [
    ("1. The agent's turn ends", [
        "# Claude Code ran: " + ", ".join(c for _, c in AGENT_COMMANDS),
        "git status -s",
    ]),
    ("2. What it changed outside the repo", ["sideledger receipt"]),
    ("3. A pre-commit hook you add once", [
        "printf '#!/bin/sh\\nexec sideledger check\\n' > .git/hooks/pre-commit && chmod +x .git/hooks/pre-commit",
        "git commit -m 'chore: update config'",
    ]),
    ("4. You review, then clear it", ["sideledger ack", "git commit -m 'chore: update config'"]),
]


def default_font(bold=False):
    for name in ("DejaVuSansMono-Bold.ttf" if bold else "DejaVuSansMono.ttf",
                 "LiberationMono-Bold.ttf" if bold else "LiberationMono-Regular.ttf",
                 "Menlo.ttc", "Consolas.ttf"):
        for folder in ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype/liberation",
                       "/System/Library/Fonts", "C:/Windows/Fonts"):
            path = pathlib.Path(folder) / name
            if path.exists():
                return str(path)
    sys.exit("make_demo: no monospace font found, pass --font and --bold-font")


def setup(work):
    """A ledger, a repo with one commit and a staged change, and a `sideledger` on PATH from this checkout."""
    home, repo, bin_dir = work / "ledger", work / "app", work / "bin"
    repo.mkdir()
    bin_dir.mkdir()
    shim = bin_dir / "sideledger"
    shim.write_text("#!/bin/sh\nexec %s -m sideledger \"$@\"\n" % shlex.quote(sys.executable))
    shim.chmod(0o755)
    env = dict(os.environ, SIDELEDGER_HOME=str(home), PYTHONPATH=str(ROOT), PATH="%s:%s" % (bin_dir, os.environ["PATH"]),
               GIT_AUTHOR_NAME="dev", GIT_AUTHOR_EMAIL="dev@example.com",
               GIT_COMMITTER_NAME="dev", GIT_COMMITTER_EMAIL="dev@example.com")
    env.pop("CLAUDECODE", None)  # ack refuses inside an agent session; this demo plays the person.
    for command in ("git init -q", "git commit -q --allow-empty -m init"):
        subprocess.run(shlex.split(command), cwd=repo, env=env, check=True)
    session = "demo"
    events = [dict(hook_event_name="UserPromptSubmit", session_id=session, prompt="ship it")]
    events += [dict(hook_event_name=name, session_id=session, tool_name="Bash", cwd=str(repo),
                    tool_input=dict(command=command)) for name, command in AGENT_COMMANDS]
    for event in events:
        subprocess.run([sys.executable, "-m", "sideledger", "hook"], input=json.dumps(event), text=True,
                       env=env, check=True)
    (repo / "config.yml").write_text("replicas: 2\n")
    subprocess.run(["git", "add", "config.yml"], cwd=repo, env=env, check=True)
    return repo, env


def run(command, repo, env):
    if command.startswith("#"):
        return []
    # One stream, so lines keep the order a terminal shows them in.
    done = subprocess.run(command, shell=True, cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return done.stdout.rstrip("\n").splitlines()


def wrap(line, cols=COLS):
    if len(line) <= cols:
        return [line]
    indent = " " * (len(line) - len(line.lstrip()))
    return textwrap.wrap(line, cols, subsequent_indent=indent + "  ", break_on_hyphens=False) or [line]


def colour(line):
    text = line.strip()
    if text.startswith("sideledger: no unreviewed"):
        return GREEN, True
    if text.startswith("IRREVERSIBLE") or "unreviewed irreversible action" in text and not text.startswith("Also"):
        return RED, True
    if text.startswith(("UNKNOWN", "Also")):
        return AMBER, False
    if text.startswith("sideledger receipt:") or text.startswith("sideledger: marked"):
        return BLUE, True
    if text.startswith(("why:", "note:", "to:", "Limits:", "sideledger reads", "and nothing", "Bash commands")):
        return DIM, False
    if text.startswith("["):
        return GREEN, False
    return FG, False


class Screen:
    def __init__(self, font, bold):
        self.font, self.bold, self.frames, self.durations = font, bold, [], []

    def draw(self, caption, lines, cursor=False):
        image = Image.new("RGB", (WIDTH, HEIGHT), BG)
        pen = ImageDraw.Draw(image)
        pen.rounded_rectangle((8, 8, WIDTH - 8, HEIGHT - 8), 12, outline=(48, 54, 61), width=2)
        for i, dot in enumerate(((255, 95, 86), (255, 189, 46), (39, 201, 63))):
            pen.ellipse((24 + i * 22, 22, 36 + i * 22, 34), fill=dot)
        pen.text((96, 28), "real sideledger output", font=self.font, fill=DIM, anchor="lm")
        box = pen.textbbox((0, 0), caption, font=self.bold)
        x0 = WIDTH - 24 - (box[2] - box[0]) - 20
        pen.rounded_rectangle((x0, 16, WIDTH - 24, 40), 6, fill=GREEN)
        pen.text((x0 + 10, 28), caption, font=self.bold, fill=BG, anchor="lm")
        y = 60
        for kind, line, style in lines[-((HEIGHT - 80) // LEADING):]:
            if kind == "cmd":
                pen.text((PAD, y), "$" if style else " ", font=self.bold, fill=GREEN)
                pen.text((PAD + 18, y), line, font=self.bold, fill=WHITE)
            elif kind == "note":
                pen.text((PAD, y), line, font=self.font, fill=DIM)
            else:
                fill, strong = style
                pen.text((PAD, y), line, font=self.bold if strong else self.font, fill=fill)
            y += LEADING
        if cursor:
            pen.rectangle((PAD + 18, y + 2, PAD + 27, y + 17), fill=FG)
        self.frames.append(image.quantize(colors=32, method=Image.Quantize.MEDIANCUT))

    def hold(self, caption, lines, ms):
        self.draw(caption, lines)
        self.durations.append(ms)

    def type(self, caption, lines, command):
        shown = command if not command.startswith("#") else ""
        step = max(1, len(shown) // 18)
        for end in list(range(0, len(shown), step)) + [len(shown)]:
            parts = wrap(shown[:end], COLS - 2)
            self.draw(caption, lines + [("cmd", part, i == 0) for i, part in enumerate(parts)])
            self.durations.append(45)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--font", default=None)
    parser.add_argument("--bold-font", default=None)
    parser.add_argument("--out", default=str(ROOT / "docs" / "sideledger-demo.gif"))
    args = parser.parse_args()
    font = ImageFont.truetype(args.font or default_font(), SIZE)
    bold = ImageFont.truetype(args.bold_font or default_font(bold=True), SIZE)
    screen = Screen(font, bold)
    with tempfile.TemporaryDirectory() as tmp:
        repo, env = setup(pathlib.Path(tmp))
        for caption, commands in SCENES:
            lines = []
            for command in commands:
                if command.startswith("#"):
                    lines += [("note", part, None) for part in wrap(command)]
                    continue
                screen.type(caption, lines, command)
                lines += [("cmd", part, i == 0) for i, part in enumerate(wrap(command, COLS - 2))]
                for line in run(command, repo, env):
                    lines += [("out", part, colour(line)) for part in wrap(line)]
                lines.append(("out", "", (FG, False)))
                screen.hold(caption, lines, 1400)
            screen.durations[-1] = 3600
    screen.frames[0].save(args.out, save_all=True, append_images=screen.frames[1:], duration=screen.durations,
                          loop=0, optimize=True, disposal=1)
    print("wrote %s (%d frames)" % (args.out, len(screen.frames)))


if __name__ == "__main__":
    main()
