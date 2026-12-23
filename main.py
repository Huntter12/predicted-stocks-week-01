#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-stocks-week-01.

The make.fun grader runs this file offline, twice, and expects a
byte-identical /output/PREDICTED.json each time.  That file is the
bind-by-receipt proof linking this repository to the live predicted.gg
agent that trades the five NYSE sessions of the week race.

Rules honoured here:
  * read PREDICTED.json from the bot directory (MAKEFUN_BOT_DIR, default
    /bot; fall back to this script's own directory for local runs),
  * write it, unchanged, into the output directory
    (MAKEFUN_OUTPUT_DIR, default /output),
  * clean only the *contents* of the output directory, never the
    directory itself (in the grader /output is a root-owned mount point;
    removing it fails with EACCES),
  * standard library only, no network, no secrets.
"""

import os
import shutil
import sys


def find_source():
    """Locate PREDICTED.json: bot dir first, then beside this script."""
    candidates = []
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "/bot")
    candidates.append(os.path.join(bot_dir, "PREDICTED.json"))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, "PREDICTED.json"))
    candidates.append(os.path.join(os.getcwd(), "PREDICTED.json"))
    for path in candidates:
        if os.path.isfile(path):
            return path
    raise FileNotFoundError("PREDICTED.json not found in %r" % (candidates,))


def clean_contents(directory):
    """Remove everything inside *directory* but keep the directory."""
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.remove(path)
            except OSError:
                pass


def main():
    source = find_source()
    with open(source, "rb") as fh:
        payload = fh.read()
    if not payload:
        raise ValueError("PREDICTED.json is empty")

    output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    os.makedirs(output_dir, exist_ok=True)
    clean_contents(output_dir)

    destination = os.path.join(output_dir, "PREDICTED.json")
    with open(destination, "wb") as fh:
        fh.write(payload)
    try:
        os.chmod(destination, 0o644)
    except OSError:
        pass
    print("wrote %s (%d bytes)" % (destination, len(payload)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
