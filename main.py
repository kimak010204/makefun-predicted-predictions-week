#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json to the output directory.

Offline and deterministic: no network, no clock, no randomness. The source
file sits beside this script; the destination is /output/PREDICTED.json,
falling back to $MAKEFUN_OUTPUT_DIR or ./output when /output is not
writable.
"""

import os
import sys


def writable_dir(path):
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return None
    return path if os.access(path, os.W_OK) else None


def output_dirs():
    """Primary destination first, then any distinct fallback/mirror dirs.

    /output is the primary destination; $MAKEFUN_OUTPUT_DIR is used as the
    fallback when /output is not writable, and mirrored to when set so both
    output conventions see the file. ./output is the last resort.
    """
    dirs = []
    primary = writable_dir("/output")
    env_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip()
    env_writable = writable_dir(env_dir) if env_dir else None
    if primary:
        dirs.append(primary)
        if env_writable and os.path.abspath(env_writable) != os.path.abspath(primary):
            dirs.append(env_writable)
    elif env_writable:
        dirs.append(env_writable)
    if not dirs:
        fallback = writable_dir(os.path.join(os.getcwd(), "output"))
        if fallback:
            dirs.append(fallback)
    return dirs


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    source = os.path.join(here, "PREDICTED.json")
    if not os.path.isfile(source):
        print(f"PREDICTED.json not found beside main.py: {source}", file=sys.stderr)
        return 1
    dirs = output_dirs()
    if not dirs:
        print("no writable output directory found", file=sys.stderr)
        return 1
    with open(source, "rb") as handle:
        payload = handle.read()
    for directory in dirs:
        destination = os.path.join(directory, "PREDICTED.json")
        # Write atomically via a temp file in the same directory so a
        # reader never sees a partially copied PREDICTED.json.
        tmp_path = destination + ".tmp"
        with open(tmp_path, "wb") as handle:
            handle.write(payload)
        os.replace(tmp_path, destination)
        with open(destination, "rb") as handle:
            if handle.read() != payload:
                print(f"copy verification failed: {destination}", file=sys.stderr)
                return 1
        print(f"copied {source} -> {destination} ({len(payload)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
