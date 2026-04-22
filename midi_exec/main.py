#!/usr/bin/env python3
"""
midi-exec - Run shell commands in response to MIDI input.

Usage:
    midi-exec --alsa CONFIG
    midi-exec --jack CONFIG
    midi-exec --alsa CONFIG --connect "Launchpad Mini"

Config format:
    # one trigger per line:
    channel=0 note=22 echo button 22 pressed
    channel=0 cc=7   echo volume changed

    # notes trigger on press only (note-on, velocity>0)
    # ccs trigger on every value change
    # everything after the channel/note|cc spec is the shell command

Notes:
    Shell commands are run via /bin/sh -c in the background (fire-and-forget).
    Multiple triggers for the same event fire in parallel.
    Logs every incoming message and every command spawned to stdout.
"""
import argparse
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import mido

# --- Config ---
class Trigger:
    def __init__(self, channel, kind, number, command):
        self.channel = channel  # int, 0-15
        self.kind    = kind     # "note" or "cc"
        self.number  = number   # int, 0-127
        self.command = command  # shell string

    def __repr__(self):
        return f"<Trigger ch={self.channel} {self.kind}={self.number} cmd={self.command!r}>"

SPEC_RE = re.compile(r"^(channel|note|cc)=(\d+)$")

def parse_line(line, lineno):
    line = line.split("#", 1)[0].strip()
    if not line:
        return None
    tokens = line.split(None)  # split on whitespace, but only to find the spec
    # Consume leading key=value tokens; the first non-spec token starts the command.
    channel = None
    kind    = None
    number  = None
    i = 0
    while i < len(tokens):
        m = SPEC_RE.match(tokens[i])
        if not m:
            break
        key, val = m.group(1), int(m.group(2))
        if key == "channel":
            if not 0 <= val <= 15:
                raise ValueError(f"line {lineno}: channel must be 0-15, got {val}")
            channel = val
        elif key == "note":
            if kind is not None:
                raise ValueError(f"line {lineno}: can't specify both note and cc")
            if not 0 <= val <= 127:
                raise ValueError(f"line {lineno}: note must be 0-127, got {val}")
            kind, number = "note", val
        elif key == "cc":
            if kind is not None:
                raise ValueError(f"line {lineno}: can't specify both note and cc")
            if not 0 <= val <= 127:
                raise ValueError(f"line {lineno}: cc must be 0-127, got {val}")
            kind, number = "cc", val
        i += 1
    if channel is None:
        raise ValueError(f"line {lineno}: missing channel=N")
    if kind is None:
        raise ValueError(f"line {lineno}: need note=N or cc=N")
    # Reconstruct the command from the rest of the original line.
    # We split tokens[:i] and rejoin with spaces, then find that substring in line
    # and take everything after it — this preserves original whitespace in the command.
    spec_part = " ".join(tokens[:i])
    idx = line.index(tokens[i - 1]) + len(tokens[i - 1])
    command = line[idx:].strip()
    if not command:
        raise ValueError(f"line {lineno}: missing command")
    return Trigger(channel, kind, number, command)

def load_config(path):
    triggers = []
    with open(path) as f:
        for i, line in enumerate(f, 1):
            try:
                t = parse_line(line, i)
                if t:
                    triggers.append(t)
            except ValueError as e:
                print(f"[midi-exec] Config error: {e}", file=sys.stderr)
                sys.exit(1)
    return triggers

# --- Command execution ---
def spawn(command):
    """Fire-and-forget shell command. Output inherits our stdout/stderr."""
    try:
        subprocess.Popen(
            ["/bin/sh", "-c", command],
            stdin=subprocess.DEVNULL,
            # stdout/stderr inherit, so user sees the output
            start_new_session=True,  # don't die if we get SIGINT
        )
        print(f"[midi-exec] spawned: {command}")
    except Exception as e:
        print(f"[midi-exec] Failed to spawn {command!r}: {e}", file=sys.stderr)

# --- MIDI handling ---
def matches(trigger, msg):
    if msg.channel != trigger.channel:
        return False
    if trigger.kind == "note":
        return msg.type == "note_on" and msg.note == trigger.number and msg.velocity > 0
    if trigger.kind == "cc":
        return msg.type == "control_change" and msg.control == trigger.number
    return False

def format_msg(msg):
    if msg.type == "note_on":
        return f"note_on ch={msg.channel} note={msg.note} vel={msg.velocity}"
    if msg.type == "note_off":
        return f"note_off ch={msg.channel} note={msg.note} vel={msg.velocity}"
    if msg.type == "control_change":
        return f"cc ch={msg.channel} cc={msg.control} val={msg.value}"
    return f"{msg.type}"

# --- Port opening ---
def open_input_port(backend, connect_name):
    """Open a MIDI input port.

    If connect_name is given, open that specific port (substring match, case-insensitive).
    Otherwise, create a virtual port named 'midi-exec' that external tools can connect to.
    """
    if connect_name:
        ports = mido.get_input_names()
        matches = [p for p in ports if connect_name.lower() in p.lower()]
        if not matches:
            print(f"[midi-exec] No MIDI input port matching {connect_name!r}", file=sys.stderr)
            print(f"[midi-exec] Available ports: {ports}", file=sys.stderr)
            sys.exit(1)
        if len(matches) > 1:
            print(f"[midi-exec] Multiple ports matched {connect_name!r}: {matches}", file=sys.stderr)
            print(f"[midi-exec] Using first match: {matches[0]}", file=sys.stderr)
        port_name = matches[0]
        print(f"[midi-exec] Opening port: {port_name}")
        return mido.open_input(port_name)
    else:
        print(f"[midi-exec] Creating virtual port 'midi-exec' (connect with aconnect or similar)")
        try:
            return mido.open_input("midi-exec", virtual=True)
        except (NotImplementedError, OSError) as e:
            print(f"[midi-exec] Could not create virtual port: {e}", file=sys.stderr)
            print(f"[midi-exec] Try --connect NAME to attach to an existing port.", file=sys.stderr)
            sys.exit(1)

# --- Main loop ---
def run(config_path, backend, connect_name):
    # Set mido backend. ALSA and JACK both go through rtmidi; the difference is
    # which API rtmidi uses. We select via env var.
    if backend == "alsa":
        os.environ["MIDO_BACKEND"] = "mido.backends.rtmidi/LINUX_ALSA"
    elif backend == "jack":
        os.environ["MIDO_BACKEND"] = "mido.backends.rtmidi/UNIX_JACK"

    triggers = load_config(config_path)
    print(f"[midi-exec] Loaded {len(triggers)} triggers from {config_path}")
    for t in triggers:
        print(f"  {t}")

    port = open_input_port(backend, connect_name)

    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))

    print(f"[midi-exec] Listening for MIDI. Ctrl-C to stop.")
    try:
        for msg in port:
            if msg.type not in ("note_on", "note_off", "control_change"):
                continue
            print(f"[midi-exec] rx: {format_msg(msg)}")
            for t in triggers:
                if matches(t, msg):
                    spawn(t.command)
    except KeyboardInterrupt:
        print("\n[midi-exec] Stopping...")
        try:
            port.close()
        except Exception:
            pass
        sys.exit(0)

# --- CLI ---
def main():
    parser = argparse.ArgumentParser(
        description="Run shell commands in response to MIDI input",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    backend = parser.add_mutually_exclusive_group(required=True)
    backend.add_argument("--alsa", action="store_true", help="Use the ALSA MIDI backend (Linux)")
    backend.add_argument("--jack", action="store_true", help="Use the JACK MIDI backend")
    parser.add_argument("config", help="Path to trigger config file")
    parser.add_argument("--connect", metavar="NAME",
                        help="Connect to a specific MIDI input port (substring match). "
                             "If omitted, create a virtual 'midi-exec' port.")
    args = parser.parse_args()

    if not os.path.exists(args.config):
        print(f"[midi-exec] Config not found: {args.config}", file=sys.stderr)
        sys.exit(1)

    backend = "alsa" if args.alsa else "jack"
    run(args.config, backend, args.connect)

if __name__ == "__main__":
    main()