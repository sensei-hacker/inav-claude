#!/usr/bin/env python3
"""Invariant checker for an INAV SD image (MBR + FAT32). usage: check.py IMG  -> prints JSON.
Checks: FREESPAC.E range vs live LOG chains / LOGS dir / root / other files, reserved FAT entries,
chains terminate, and counts leaked ring clusters (not freefile, not live)."""
import struct, sys, json
def load(img):
    f = open(img, 'rb'); mbr = f.read(512)
    part = struct.unpack_from('<I', mbr, 446 + 8)[0]
    f.seek(part * 512); bs = f.read(512)
    bps, spc, rsv, nfat = struct.unpack_from('<HBHB', bs, 11)
    fatsz = struct.unpack_from('<I', bs, 36)[0]; root = struct.unpack_from('<I', bs, 44)[0]
    tot = struct.unpack_from('<I', bs, 32)[0]
    fat0 = part + rsv; data0 = fat0 + nfat * fatsz
    ncl = (tot - rsv - nfat * fatsz) // spc
    f.seek(fat0 * 512); fat = struct.unpack('<%dI' % (fatsz * bps // 4), f.read(fatsz * bps))
    return dict(f=f, spc=spc, bps=bps, root=root, fat=fat, data0=data0, ncl=ncl, csz=spc * bps)
def chain(d, c, lim=1 << 22):
    out = []; seen = set()
    while 2 <= c < 0x0FFFFFF8 and c not in seen and len(out) < lim:
        out.append(c); seen.add(c); c = d['fat'][c] & 0x0FFFFFFF
    return out, (c >= 0x0FFFFFF8)
def dirents(d, c):
    ents = []
    cl, _ = chain(d, c)
    for cc in cl:
        d['f'].seek((d['data0'] + (cc - 2) * d['spc']) * 512); buf = d['f'].read(d['csz'])
        for o in range(0, len(buf), 32):
            e = buf[o:o + 32]
            if e[0] == 0: return ents, cl
            if e[11] == 0x0F: continue
            fc = (struct.unpack_from('<H', e, 20)[0] << 16) | struct.unpack_from('<H', e, 26)[0]
            ents.append((e[0:8].decode('latin1'), e[8:11].decode('latin1'), e[11], fc, struct.unpack_from('<I', e, 28)[0], e[0] == 0xE5))
    return ents, cl
def main(img):
    d = load(img); res = dict(problems=[])
    P = res['problems']
    for i in (0, 1):
        if (d['fat'][i] & 0x0FFFFFFF) < 0x0FFFFFF8: P.append('reserved FAT[%d]=%x' % (i, d['fat'][i]))
    rents, rchain = dirents(d, d['root'])
    ff = None; logs = None; other = {}
    for n, e, a, fc, sz, dele in rents:
        if dele: continue
        if n.startswith('FREESPAC'): ff = (fc, sz)
        elif n.strip() == 'LOGS': logs = fc
        else: other[n.strip() + '.' + e.strip()] = fc
    res['freefile'] = ff
    owned = {}
    def claim(name, cl):
        for c in cl:
            if c in owned and owned[c] != name: P.append('cluster %d claimed by %s and %s' % (c, owned[c], name))
            owned[c] = name
    claim('ROOT', rchain)
    for nme, fc in other.items():
        cl, term = chain(d, fc); claim(nme, cl)
    live = []
    if logs:
        lents, lchain = dirents(d, logs); claim('LOGSDIR', lchain)
        for n, e, a, fc, sz, dele in lents:
            if dele or not n.startswith('LOG') or fc == 0: continue
            cl, term = chain(d, fc)
            if not term: P.append('%s chain not terminated' % n)
            if len(cl) * d['csz'] < sz: P.append('%s chain shorter than size' % n)
            live.append((n.strip(), fc, sz, len(cl))); claim(n.strip(), cl)
    res['logs'] = live
    ffr = set()
    if ff and ff[0]:
        ffr = set(range(ff[0], ff[0] + ff[1] // d['csz']))
        for c in ffr:
            if c in owned: P.append('freefile overlaps %s at cluster %d' % (owned[c], c)); break
    ring = [c for c in range(2, d['ncl'] + 2) if owned.get(c) not in ('ROOT', 'LOGSDIR') and owned.get(c) not in other]
    # ring = clusters not owned by root/LOGS dir/other files
    ringset = set(c for c in ring if owned.get(c) is None or owned.get(c, '').startswith('LOG'))
    used = ffr | set(c for c, o in owned.items() if o.startswith('LOG') and o != 'LOGSDIR')
    ringfree = [c for c in ringset if c not in used and d['fat'][c] != 0] if False else None
    res['freefile_clusters'] = len(ffr); res['live_clusters'] = sum(1 for o in owned.values() if o.startswith('LOG') and o != 'LOGSDIR')
    ringtot = d['ncl'] - sum(1 for o in owned.values() if o in ('ROOT','LOGSDIR') or o in other)
    res['ring_total'] = ringtot; res['leaked'] = ringtot - len(ffr) - res['live_clusters']
    res['ok'] = not P
    return res
if __name__ == '__main__':
    print(json.dumps(main(sys.argv[1])))
