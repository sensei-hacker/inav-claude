#!/usr/bin/env python3
"""Run one MSP check against a SITL binary; run it on base and PR builds and compare.
usage: pr_base_vs_fix_checks.py {osd,modes,approach,autotune} <SITL.elf>
autotune env: AXES=both|roll|pitch. Needs port 5760 free.
"""
import os, socket, struct, subprocess, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hitl_msp_serial as h


class TcpPort:
    def __init__(self):
        self.s = socket.create_connection(('127.0.0.1', 5760), timeout=1)
        self.s.settimeout(0.2)

    def write(self, b):
        self.s.sendall(b)
        return len(b)

    def read(self, n):
        try:
            d = self.s.recv(n)
        except socket.timeout:
            return b''
        if not d:
            raise ConnectionError('SITL closed the connection')
        return d

    def close(self):
        self.s.close()


def connect():
    for _ in range(100):
        try:
            c = h.MspSerialClient.__new__(h.MspSerialClient)
            c.ser, c.timeout = TcpPort(), 2.0
            c._lock = h.threading.Lock()
            c.api_version()
            return c
        except (OSError, IOError):
            time.sleep(0.2)
    raise RuntimeError('no SITL')


def start(binary, eeprom):
    return subprocess.Popen([binary, '--path=' + eeprom], cwd=os.path.dirname(eeprom),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def err(c, cmd, payload):
    try:
        c.request(cmd, payload, retries=1)
        return 'ACK'
    except IOError as e:
        return str(e)


def osd(p, c):
    print('update position:', err(c, 0x2118, struct.pack('<BH', 0, 0x0821)))
    time.sleep(1)
    print('process exit code after frame (None = alive):', p.poll())


def modes(p, c):
    def slot(i):
        d = c.request(34)
        return list(d[i * 4:i * 4 + 4])
    for name, payload in [('aux=255', (5, 0, 255, 36, 42)), ('start=200', (5, 0, 0, 200, 210)),
                          ('end=49', (5, 0, 0, 32, 49)), ('idx=40', (40, 0, 0, 32, 48)),
                          ('valid', (5, 0, 0, 32, 48)), ('empty slot', (6, 0, 0, 0, 0))]:
        print(name, '->', err(c, 35, bytes(payload)), '| slot5 =', slot(5))


def approach(p, c):
    def setall():
        for i in range(17):
            c.request(0x204B, struct.pack('<BiiBhhB', i, 3000, 0, 0, 90, 270, 0))

    def cleared():
        out = []
        for i in range(17):
            d = c.request(0x204A, bytes([i]))
            if struct.unpack_from('<i', d, 1)[0] == 0:
                out.append(i)
        return out

    def upload(mission_lengths):
        n, total = 1, sum(mission_lengths)
        for length in mission_lengths:
            for k in range(length):
                flag = 0xA5 if k == length - 1 else 0
                c.request(209, struct.pack('<BBiiihhhB', n, 1, 470000000, 85000000, 5000, 0, 0, 0, flag))
                n += 1

    setall()
    for u in range(1, 11):
        upload([2])
        if u in (1, 2, 8, 9, 10):
            print('2-wp mission, upload', u, 'cleared', cleared())
    setall()
    upload([2, 2, 2])
    print('3 missions, cleared', cleared())


def autotune(p, c, eeprom, binary):
    def setting(name, val):
        c.set_setting(name, val)
    setting('platform_type', b'\x01')
    setting('receiver_type', b'\x02')
    c.set_mode_range(0, 0, 0, 1700, 2100)    # ARM on AUX1
    c.set_mode_range(1, 21, 1, 1700, 2100)   # AUTOTUNE on AUX2
    c.save_eeprom()
    try:
        c.send(68)
    except OSError:
        pass
    time.sleep(1)
    p.kill(); p.wait()
    p = start(binary, eeprom)
    c = connect()
    time.sleep(4)

    def pids():
        d = c.request(0x2030)
        return [d[i * 4 + 3] for i in range(3)]

    rc = [1500, 1500, 1000, 1500, 1000, 1000, 1000, 1000]

    def step(gyro):
        pkt = h.build_hitl_v2(h.HITL_ENABLE | h.HITL_HAS_NEW_GPS_DATA, 2, 12, 470000000, 85000000, 5000,
                              0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1000,
                              gyro[0] * 16, gyro[1] * 16, gyro[2] * 16)
        c.simulator(pkt)
        c.send_rc(rc)
        time.sleep(0.01)

    def run(sec, gyro=(0, 0, 0)):
        end = time.time() + sec
        while time.time() < end:
            step(gyro)

    run(3)
    rc[4] = 2000
    run(1)
    print('armed:', bool(c.arming_flags() & h.FLAG_ARMED), 'arming flags 0x%x' % c.arming_flags())
    mode = os.environ.get('AXES', 'both')
    sp = int(os.environ.get('PSIGN', '1'))
    rc[5] = 2000
    if mode in ('both', 'roll'):
        rc[0] = 2000
    if mode in ('both', 'pitch'):
        rc[1] = 2000
    gyro = (int(os.environ.get('RSIGN', '1')) * 100 if rc[0] > 1500 else 0, sp * 100 if rc[1] > 1500 else 0, 0)
    print('t=0 FF roll/pitch/yaw', pids())
    for t in range(1, 41):
        run(0.5, gyro)
        print('t=%.1f' % (t * 0.5), pids()) if t % 4 == 0 else None
    return p


if __name__ == '__main__':
    check, binary = sys.argv[1], os.path.abspath(sys.argv[2])
    with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
        eeprom = os.path.join(d, 'eeprom.bin')
        p = start(binary, eeprom)
        try:
            c = connect()
            if check == 'autotune':
                p = autotune(p, c, eeprom, binary)
            else:
                {'osd': osd, 'modes': modes, 'approach': approach}[check](p, c)
        finally:
            p.kill()
