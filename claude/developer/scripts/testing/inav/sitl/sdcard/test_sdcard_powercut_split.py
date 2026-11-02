#!/usr/bin/env python3
"""Power-cut sweep for the SD log split / freefile refill of PR #12060 (works for any afatfs variant).

Needs a SITL built with sitl_powercut_inject.patch (SD_TRACE / SD_CUT_AFTER_WRITES env vars) and, for #12060,
USE_BLACKBOX_SDCARD_SPLIT defined in the SITL target (it is gated on MCU_FLASH_SIZE and is otherwise OFF in SITL).

Geometry: 64 MB image, 512 B clusters (mkfs -s 1), so a supercluster (128 clusters) is 64 KB and a few seconds of
SITL logging (about 71 KB/s) cross the interesting boundaries.

Cases (each is a crafted card, then ONE armed flight of --dur seconds):
  split   freefile 6 SC (384 KB), free block 5 SC elsewhere  -> the log outgrows the freefile and splits into the block
  extend  freefile 2 SC, free clusters directly after it     -> the freefile is extended in place
  move    freefile 1 SC, free block 5 SC elsewhere           -> the freefile is moved to the block (boot / after close)

Procedure per case: one traced flight lists every SD block write; then for chosen write numbers k (all metadata
writes, decimated, plus every Nth data write) the flight is repeated on a fresh copy of the card with the process
killed right after write k. After each cut: check.py invariants (no cluster claimed twice, freefile does not overlap
a file, chains terminate, reserved FAT entries) and fsck.vfat -n. Every flagged cut, and every 4th, is then recovered
with two more flights, which are checked again and must create new LOG files if the card has room.

Usage: test_sdcard_powercut_split.py --elf SITL.elf --eeprom-elf SITL-base.elf --workdir DIR --case split [--port 5800]
       [--dur 8] [--max-meta 60] [--data-step 25]
Output: DIR/<case>.json (one record per cut) and a summary on stdout.
"""
import argparse, importlib.util, json, os, shutil, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, '..', '..', 'blackbox'))
import sdcard_wraparound_lib as lib
import craft_card

spec = importlib.util.spec_from_file_location('fatcheck', os.path.join(HERE, 'fat_check.py'))
chk = importlib.util.module_from_spec(spec); spec.loader.exec_module(chk)

SC, CS = 128, 512


def L(n, start, chain):
    return (n, start, chain, int(chain * CS * 0.8))


def layouts():
    low = [L(5, 128, 256), L(6, 384, 256)]
    return {
        # name: (logs, freefile (start, bytes), stale_from, free blocks to carve [(first, count)])
        'split': (low + [L(1, 1408, 256), L(2, 1664, 256)], (640, 6 * SC * CS), 1920, [(2560, 5 * SC)]),
        'extend': (low + [L(1, 1664, 256)], (640, 2 * SC * CS), 1920, [(896, 1664 - 896)]),
        'move': (low + [L(1, 768, 256), L(2, 1024, 256)], (640, 1 * SC * CS), 1280, [(2560, 5 * SC)]),
    }


def sh(cmd):
    subprocess.run(cmd, shell=True, check=True)


def run_flight(elf, img, eeprom_tpl, port, work, dur, env=None, tag='run'):
    """Boot SITL on img, fly once. Returns died (process gone before we terminated it)."""
    eeprom = os.path.join(work, 'eeprom_%s_%d.bin' % (tag, port))
    shutil.copyfile(eeprom_tpl, eeprom)
    old = {k: os.environ.get(k) for k in (env or {})}
    os.environ.update(env or {})
    sitl = lib.SitlProcess(os.path.abspath(elf), eeprom, os.path.abspath(img), port, os.path.join(work, 'sitl_%s_%d.log' % (tag, port)))
    died = False
    try:
        sitl.start()
        try:
            if not lib.wait_for_port(port, 20):
                raise RuntimeError('port not up')
            time.sleep(1)
            with lib.MspClient('localhost', port) as c:
                time.sleep(3.0)
                lib.enable_hitl(c); lib.rc_pump(c, 4.0)
                lib.do_flight(c, dur, settle_s=1.5, verbose=False)
        except Exception:
            pass
        died = not sitl.is_running()
    finally:
        for k, v in old.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        if sitl.is_running(): sitl.terminate_clean()
        else:
            try: sitl.proc.wait(timeout=5)
            except Exception: pass
        time.sleep(0.5)
    return died


def fsck(img, work):
    part = os.path.join(work, 'part.img')
    sh('dd if=%s of=%s bs=512 skip=2048 2>/dev/null' % (img, part))
    o = subprocess.run(['fsck.vfat', '-n', part], capture_output=True, text=True).stdout
    skip = ('Free cluster summary', 'Auto-correcting', 'Leaving filesystem', 'fsck.fat', 'part.img:', 'Dirty bit', 'Perform changes', 'ignoring')
    return [l for l in o.splitlines() if l and not any(x in l for x in skip)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--elf', required=True); ap.add_argument('--eeprom-elf', required=True)
    ap.add_argument('--workdir', required=True); ap.add_argument('--case', required=True)
    ap.add_argument('--port', type=int, default=5800); ap.add_argument('--dur', type=float, default=8.0)
    ap.add_argument('--max-meta', type=int, default=60); ap.add_argument('--data-step', type=int, default=25)
    ap.add_argument('--limit', type=int, default=0, help='only the first N cuts (smoke test)')
    a = ap.parse_args()
    work = os.path.abspath(a.workdir); os.makedirs(work, exist_ok=True)
    logs, ff, stale, carve = layouts()[a.case]

    # 1. configured EEPROM + initialised card (FREESPAC.E, LOGS) from a short flight with the template SITL
    init = os.path.join(work, 'init.img')
    sh('rm -f %s && truncate -s 64M %s && echo "start=2048, type=c" | sfdisk -q %s && mkfs.vfat -F32 -s1 -S 512 --offset 2048 %s >/dev/null 2>&1'
       % (init, init, init, init))
    import test_sdcard_evict_cases as ev
    ri = ev.run_sitl(os.path.abspath(a.eeprom_elf), init, a.port, work, flights=1, dur=1.5, tag='init', report=False)
    if not ri['boot_ok']:
        print('HARNESS FAIL: init card did not mount', ri['s0']); return 2
    eeprom_tpl = os.path.join(work, 'eeprom_init_%d.bin' % a.port)
    base = os.path.join(work, 'base.img')
    shutil.copyfile(init, base)
    craft_card.craft(base, logs, ff, stale)
    for first, count in carve:
        with open(base, 'r+b') as f:
            g = craft_card.Geo(f); fat = craft_card._read_fat(f, g)
            for c in range(first, first + count): fat[c] = 0
            craft_card._write_fat(f, g, fat)
    r0 = chk.main(base)
    print('base card: freefile', r0['freefile'], 'logs', r0['logs'], 'problems', r0['problems'])
    if r0['problems']:
        print('HARNESS FAIL: crafted card not clean'); return 2

    # 2. traced flight -> write list; classify
    trace = os.path.join(work, 'trace.txt')
    if os.path.exists(trace): os.remove(trace)
    t = os.path.join(work, 't.img'); shutil.copyfile(base, t)
    run_flight(a.elf, t, eeprom_tpl, a.port, work, a.dur, {'SD_TRACE': trace}, 'trace')
    wr = [tuple(map(int, l.split())) for l in open(trace)] if os.path.exists(trace) else []
    rt = chk.main(t)
    print('traced flight: %d writes; end state freefile %s logs %s problems %s' % (len(wr), rt['freefile'], [(x[0], x[3]) for x in rt['logs']], rt['problems']))
    base_fs = set(fsck(base, work)) | set(fsck(t, work))  # fsck noise the crafted card and a clean flight already have
    print('fsck lines on the crafted card / clean flight (ignored in the sweep): %d' % len(base_fs))
    d = chk.load(t)
    meta_blocks = set()
    rchain, _ = chk.chain(d, d['root'])
    ents, _ = chk.dirents(d, d['root'])
    logsdir = [e[3] for e in ents if e[0].strip() == 'LOGS' and not e[5]]
    dirclusters = list(rchain) + (chk.chain(d, logsdir[0])[0] if logsdir else [])
    for c in dirclusters:
        for b in range(d['spc']): meta_blocks.add(d['data0'] + (c - 2) * d['spc'] + b)
    meta = [n for n, b in wr if b < d['data0'] or b in meta_blocks]
    metaset = set(meta)
    data = [n for n, b in wr if n not in metaset and n % a.data_step == 0]
    step = max(1, len(meta) // a.max_meta)
    ks = sorted(set(meta[::step] + data))
    if a.limit: ks = ks[:a.limit]
    print('metadata writes %d, data writes %d, cuts %d' % (len(meta), len(wr) - len(meta), len(ks)))

    # 3. sweep
    out = {'case': a.case, 'elf': a.elf, 'writes': len(wr), 'cuts': []}
    bad = 0
    for i, k in enumerate(ks):
        cut = os.path.join(work, 'cut.img'); shutil.copyfile(base, cut)
        ctr = os.path.join(work, 'ctrace.txt')
        if os.path.exists(ctr): os.remove(ctr)
        died = run_flight(a.elf, cut, eeprom_tpl, a.port, work, a.dur, {'SD_CUT_AFTER_WRITES': str(k), 'SD_TRACE': ctr}, 'cut')
        r = chk.main(cut); fs = [l for l in fsck(cut, work) if l not in base_fs]
        lastblk = None
        if os.path.exists(ctr):
            lines = open(ctr).read().split('\n')
            lastblk = int(lines[-2].split()[1]) if len(lines) > 1 and lines[-2] else None
        rec = {'k': k, 'meta': k in metaset, 'died': died, 'block': lastblk, 'problems': r['problems'], 'fsck': fs,
               'ff': r['freefile'], 'logs': len(r['logs'])}
        if r['problems'] or fs or i % 4 == 0:
            for _ in range(2):
                run_flight(a.elf, cut, eeprom_tpl, a.port, work, 3.0, None, 'rec')
            r2 = chk.main(cut); fs2 = [l for l in fsck(cut, work) if l not in base_fs]
            rec.update(rec_problems=r2['problems'], rec_fsck=fs2, rec_logs=len(r2['logs']), rec_ff=r2['freefile'])
        if r['problems'] or rec.get('rec_problems'): bad += 1
        out['cuts'].append(rec)
        print('cut %3d/%d k=%-5d meta=%-5s died=%-5s logs=%d problems=%s fsck=%d%s' % (i + 1, len(ks), k, rec['meta'], died, rec['logs'],
              r['problems'], len(fs), ('  RECOVERED: problems=%s fsck=%d logs=%d' % (rec['rec_problems'], len(rec['rec_fsck']), rec['rec_logs'])) if 'rec_logs' in rec else ''), flush=True)
        json.dump(out, open(os.path.join(work, a.case + '.json'), 'w'), indent=1)
    n = len(out['cuts'])
    print('\nSUMMARY case=%s cuts=%d with_invariant_problems=%d with_fsck_output=%d never_died=%d'
          % (a.case, n, sum(1 for c in out['cuts'] if c['problems']), sum(1 for c in out['cuts'] if c['fsck']), sum(1 for c in out['cuts'] if not c['died'])))
    return 0


if __name__ == '__main__':
    sys.exit(main())
