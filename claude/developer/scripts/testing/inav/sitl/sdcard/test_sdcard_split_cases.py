#!/usr/bin/env python3
"""Crafted-layout test for the SD blackbox log split of PR #12060 (compare against its merge-base).

Uses craft_card.py to build a card whose freefile is small (1 supercluster = 512 KB), then flies long
flights (about 815 KB each) so the freefile (1 SC) runs out mid-flight. What happens next depends on where free space is:

 S1 split   free block (20 SC) elsewhere on the card, none after the freefile.
            #12060 should close the log, move the freefile to the block and go on in a NEW LOG file.
 S2 full    no free space anywhere: logging must stop cleanly (alive, MSP answers, no violations).
 S3 extend  free clusters directly after the freefile: the freefile grows in place, one log goes on.

Geometry as in test_sdcard_evict_cases.py: 4 KB clusters, 128 clusters = 1 supercluster (512 KB).
A SITL flight writes about 71 KB/s.

Usage: test_sdcard_split_cases.py --elf-dir DIR --workdir DIR [--cases S1,S2,S3] [--variants base,pr12060]
       [--flights 4] [--dur 12] [--port 5800]
ELF names: SITL-<variant>.elf; the initial image is made with SITL-base.elf.
Observations are printed, expectations beside them; exit non-zero on a harness failure or FAT violation.
"""
import argparse, os, shutil, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, '..', '..', 'blackbox'))
import craft_card, fat_inspect
import test_sdcard_evict_cases as ev

SC, CS, L = ev.SC, ev.CS, ev.L


def carve_free(image, first, count):
    """Mark clusters [first, first+count) free (FAT entry 0) in both FAT copies."""
    with open(image, 'r+b') as f:
        g = craft_card.Geo(f)
        fat = craft_card._read_fat(f, g)
        for c in range(first, first + count):
            fat[c] = 0
        craft_card._write_fat(f, g, fat)


def layouts():
    low = [L(5, 128, 256), L(6, 384, 256)]
    ff = (640, 1 * SC * CS)  # clusters 640..767 (1 SC = 512 KB, less than one 12 s flight)
    return {
        # name: (logs, freefile, stale_from, carve (first, count) or None, description, expectation)
        'S1': (low + [L(1, 768, 256), L(2, 1024, 256)], ff, 1280, (2048, 20 * SC),
               'freefile 1 SC, used region after it, 20 SC free block at 2048',
               'new LOG after the freefile runs out, freefile moves into 2048.., log count +1 or more'),
        'S2': (low + [L(1, 768, 256), L(2, 1024, 256)], ff, 1280, None,
               'freefile 1 SC, no free space anywhere else',
               'logging stops when the freefile is used up; no new LOG; alive; no violations'),
        'S3': (low + [L(1, 2176, 256)], ff, 2432, (768, 2176 - 768),
               'freefile 1 SC, 11 SC of free clusters directly after it',
               'freefile grows in place: no extra LOG file, newest log keeps growing'),
        # Long flights (--dur 40, 2.8 MB) against a 2 SC freefile, so the log outgrows it while armed
        'S6': (low + [L(1, 896, 256), L(2, 1152, 256)], (640, 2 * SC * CS), 1408, (2048, 20 * SC),
               'freefile 2 SC (1 MB), 20 SC free block at 2048; use --dur 40',
               'mid-flight: log 1 outgrows the freefile -> 2 new LOGs in flight 1 (split into the block)'),
        # A block SMALLER than the freefile (but > 1 SC + leave) is not moved to at boot; a long flight then
        # uses up the freefile while armed and must split into the block. Needs --dur 100 --flights 2.
        'S7': (low + [L(1, 1920, 256), L(2, 2176, 256)], (640, 10 * SC * CS), 2432, (3072, 8 * SC),
               'freefile 10 SC (5 MB), free block 8 SC (4 MB) at 3072; use --dur 100 --flights 2',
               'flight 1 (7 MB): log fills the freefile (5 MB), splits into LOG+1 in the block; then the card is full'),
        # The freefile is moved to the biggest free block at boot, so the split can only be seen when no
        # block is bigger than the freefile: free blocks of exactly 1 SC.
        'S4': (low + [L(1, 768, 256), L(2, 1024, 256)], ff, 1280, (2048, SC),
               'freefile 1 SC, ONE other free block of exactly 1 SC (no bigger block to move to at boot)',
               'mid-flight: log 1 fills the freefile, closes, LOG+1 continues in the 2048 block, then the card is full: 2 new LOGs in flight 1'),
        'S5': (low + [L(1, 768, 256), L(2, 1024, 256)], ff, 1280, [(2048, SC), (2560, SC)],
               'freefile 1 SC plus two separate free blocks of 1 SC (2048 and 2560)',
               'mid-flight: 3 new LOG files in a long enough flight, then the card is full'),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--elf-dir', required=True); ap.add_argument('--workdir', required=True)
    ap.add_argument('--cases', default='S1,S2,S3,S4,S5'); ap.add_argument('--variants', default='base,pr12060')
    ap.add_argument('--flights', type=int, default=4); ap.add_argument('--dur', type=float, default=12.0)
    ap.add_argument('--port', type=int, default=5800)
    a = ap.parse_args()
    work = os.path.abspath(a.workdir); os.makedirs(work, exist_ok=True)
    init = os.path.join(work, 'init.img')
    print('== creating initial image with SITL-base.elf')
    ri = ev.make_init_image(init, os.path.join(a.elf_dir, 'SITL-base.elf'), a.port, work)
    if not ri['boot_ok'] or ri['rows'][0]['r']['freefile'] is None or not ri['rows'][0]['r']['logs']:
        print('HARNESS FAIL: init image has no freefile/LOGS', ri['s0']); return 2
    bad, results = 0, {}
    for case in a.cases.split(','):
        logs, ff, stale, carve, desc, expect = layouts()[case]
        crafted = os.path.join(work, 'crafted_%s.img' % case)
        shutil.copyfile(init, crafted)
        craft_card.craft(crafted, logs, ff, stale)
        for blk in ([carve] if isinstance(carve, tuple) else (carve or [])):
            carve_free(crafted, *blk)
        v = ev.view(fat_inspect.inspect(crafted), stale)
        print('\n== CASE %s: %s\n   expect (#12060): %s' % (case, desc, expect))
        print('   crafted image check: logs=%d ff=(%s,%s clu) violations=%s' % (v['nlogs'], v['ffstart'], v['ffclu'], v['viol']))
        if v['viol'] or v['ffstart'] != ff[0]:
            print('   HARNESS FAIL: crafted image not as specified'); bad += 1; continue
        for var in a.variants.split(','):
            elf = os.path.join(a.elf_dir, 'SITL-%s.elf' % var)
            img = os.path.join(work, 'run_%s_%s.img' % (case, var))
            shutil.copyfile(crafted, img)
            print('-- %s / %s' % (case, var))
            try:
                res = ev.run_sitl(elf, img, a.port, work, a.flights, a.dur, '%s_%s' % (case, var))
            except Exception as e:
                print('   HARNESS FAIL:', e); bad += 1; continue
            print('   boot_ok=%s alive=%s MSP summary after=%s' % (res['boot_ok'], res['alive'], res['post']))
            if not res['alive'] or not isinstance(res['post'], dict) or not res['boot_ok']: bad += 1
            out = []
            for row in res['rows']:
                r = row['r']; w = ev.view(r, stale); s = row['sum'] or {}
                newest = sorted(r['logs'], key=lambda g: g['name'])[-3:]
                sizes = ['%s:%dKB/%dclu' % (g['name'][3:8], g['size'] // 1024, g['chain_len']) for g in newest]
                print('   flight %d armed=%s logs=%d newest=LOG%05d ff=(%s,%s clu) freeKB=%s viol=%s last3=%s'
                      % (row['flight'], row['armed'], w['nlogs'], w['maxnum'], w['ffstart'], w['ffclu'],
                         s.get('freeKB'), w['viol'], sizes))
                if not row['armed'] or w['viol']: bad += 1
                out.append(w)
            try:
                rb = ev.run_sitl(elf, img, a.port, work, 1, 3.0, '%s_%s_reboot' % (case, var))
                w2 = ev.view(rb['rows'][0]['r'], stale)
                print('   reboot: mounts READY=%s newest LOG%05d (before LOG%05d) viol=%s alive=%s'
                      % (rb['boot_ok'], w2['maxnum'], out[-1]['maxnum'] if out else 0, w2['viol'], rb['alive']))
                if not rb['boot_ok'] or w2['viol']: bad += 1
            except Exception as e:
                print('   HARNESS FAIL(reboot):', e); bad += 1
            results[(case, var)] = out
    print('\n== SUMMARY')
    for (case, var), out in results.items():
        print('%-3s %-8s newest LOG after each flight: %s  freefile start after each flight: %s'
              % (case, var, [o['maxnum'] for o in out], [o['ffstart'] for o in out]))
    print('harness failures/violations: %d' % bad)
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
