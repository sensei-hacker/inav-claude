#!/usr/bin/env python3
"""Run several CLI commands in one FC session (port /dev/ttyACM0).
Usage: fc-cli-session.py [--save] CMD...   Ends with exit (or save); both reboot the FC.
Use it for multi-command jobs, e.g. restoring a 'diff all'; fc-cli.py sends one command.
A SerialException while printing the final exit/save output is the reboot, not a failure."""
import sys, time, serial

def read(s, idle=1.0, limit=60):
    out, start, last = b'', time.time(), time.time()
    while time.time() - start < limit:
        d = s.read(4096)
        if d:
            out += d; last = time.time()
        elif time.time() - last > idle:
            break
    return out.decode(errors='replace')

args = sys.argv[1:]
end = 'save' if args[:1] == ['--save'] else 'exit'
if end == 'save':
    args = args[1:]
s = serial.Serial('/dev/ttyACM0', 115200, timeout=0.1)
s.write(b'####\r\n')
banner = read(s)
if 'CLI' not in banner:
    sys.exit('no CLI prompt: %r' % banner)
for c in args + [end]:
    s.write((c + '\n').encode())
    print(read(s), flush=True)
