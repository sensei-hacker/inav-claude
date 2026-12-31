#!/usr/bin/env python3
"""Check that SITL's 'dump all' output restores cleanly and saves.

Usage: sitl_dump_restore.py [--port 5760] [--dump FILE] [--setup CMD ...]

Resets SITL to defaults, runs any --setup commands and saves, captures 'dump all',
resets to defaults again, replays the dump line by line, then saves and compares a
second 'dump all' with the first. Exits 1 on any rejected line, refused save or
difference. Overwrites the SITL's eeprom: never point it at a real flight controller.
"""
import argparse
import socket
import sys
import time

ERROR_MARKS = ('### ERROR', 'Parse error', 'Invalid', 'not between', 'Unknown command', 'PLEASE FIX', 'ERRORS WERE')


class Cli:
    def __init__(self, port):
        self.port = port
        self.sock = None

    def connect(self):
        for _ in range(40):
            try:
                self.sock = socket.create_connection(('127.0.0.1', self.port), timeout=5)
                self.sock.sendall(b'#\n')
                out = self.read()
                if 'CLI' in out or out.endswith('# '):
                    return
                self.sock.close()
            except OSError:
                pass
            time.sleep(0.5)
        sys.exit('no CLI prompt from SITL')

    def read(self, quiet=1.0, prompt=False, limit=60):
        data = b''
        end = time.time() + limit
        self.sock.settimeout(quiet)
        while time.time() < end:
            try:
                chunk = self.sock.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
            if prompt and data.endswith(b'\n# '):
                break
        return data.decode(errors='replace')

    def run(self, line, **kwargs):
        self.sock.sendall(line.encode() + b'\n')
        return self.read(**kwargs)

    def reboot(self, line):
        """Run a command that restarts SITL, then reconnect."""
        out = self.run(line, quiet=2.0)
        if 'Rebooting' in out:
            self.sock.close()
            time.sleep(3)
            self.connect()
        return out


def config_lines(dump):
    return [l.strip() for l in dump.splitlines() if l.strip() and not l.startswith('#') and l.strip() != 'dump all']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=5760)
    parser.add_argument('--dump', help='write the first dump to this file')
    parser.add_argument('--setup', nargs='*', default=[])
    args = parser.parse_args()

    cli = Cli(args.port)
    cli.connect()
    cli.reboot('defaults')
    for command in args.setup:
        print(cli.run(command, prompt=True))
    if args.setup:
        cli.reboot('save')
    first = config_lines(cli.run('dump all', quiet=3.0, limit=120))
    if args.dump:
        with open(args.dump, 'w') as f:
            f.write('\n'.join(first) + '\n')
    cli.reboot('defaults')

    errors = []
    saved = False
    for line in first:
        if line == 'save':
            continue
        out = cli.run(line, prompt=True, quiet=3.0)
        if any(mark in out for mark in ERROR_MARKS):
            errors.append((line, out.strip()))
    out = cli.reboot('save')
    saved = 'Rebooting' in out
    print('dump lines: %d, rejected: %d, first save: %s' % (len(first), len(errors), 'ok' if saved else 'REFUSED'))
    for line, out in errors[:5]:
        print('  %r -> %r' % (line, out[-200:]))

    if not saved:
        cli.reboot('save')
    second = config_lines(cli.run('dump all', quiet=3.0, limit=120))
    diff = sorted(set(first) ^ set(second))
    print('dump differences after restore: %d' % len(diff))
    for line in diff[:20]:
        print('  ' + line)
    cli.run('exit')
    sys.exit(1 if errors or not saved or diff else 0)


if __name__ == '__main__':
    main()
