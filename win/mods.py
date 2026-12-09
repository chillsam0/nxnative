# Game mods for the Windows build, in the layout Switch emulators and Atmosphere use, from a "mods" folder beside the game files:
#   mods/<any name>/exefs/<build ID>.ips | *.pchtxt     code patches (IPS / IPS32 by the module's build ID; pchtxt with @nsobid-<build ID>, @enabled / @disabled blocks)
#   mods/<any name>/romfs/...                          files that replace the game's (or add to them)
#   mods/atmosphere/contents/<title ID>/exefs|romfs    the same, as on a console's SD card
# Code patches become rewriter cuts (dm/tools/patch_nso.py "Registered patches": the original bytes are asserted, then replaced before the rewrite), so they reach the iPhone
# as the profile's own patches do: they apply only to the module whose build ID they name, and a patch for another game version is reported and skipped.
# A patch overlapping a cut the game profile already makes is skipped too (the profile's fix wins). RomFS files are overlaid on the packed version's RomFS by hard links.
import os, re, struct, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'dm/tools'))
NSO_HEADER = 0x100   # IPS offsets count the NSO header (Atmosphere's convention)


def find(mods_dir):
    """(code patch files, romfs folders) under mods_dir"""
    mods_dir = Path(mods_dir)
    if not mods_dir.is_dir(): return [], []
    patches, romfs = [], []
    for dp, dns, fns in os.walk(mods_dir):
        for d in list(dns):
            if d.lower() == 'romfs': romfs.append(Path(dp) / d); dns.remove(d)   # its contents are files to overlay, not more mods
        for f in fns:
            if f.lower().endswith(('.ips', '.pchtxt')) and Path(dp).name.lower() == 'exefs' or f.lower().endswith('.pchtxt'):
                patches.append(Path(dp) / f)
    return sorted(set(patches)), sorted(romfs)


def summarize(mods_dir):
    """(patch_files, romfs_dirs, mod_names) for UI/logging summaries."""
    patches, romfs = find(mods_dir)
    root = Path(mods_dir).resolve()
    names = []
    for p in list(patches) + list(romfs):
        try: rel = p.resolve().relative_to(root)
        except ValueError: continue
        top = rel.parts[0] if rel.parts else p.name
        if top not in names: names.append(top)
    return patches, romfs, names


def parse_ips(data):
    if data[:5] == b'PATCH': n, end = 3, b'EOF'
    elif data[:5] == b'IPS32': n, end = 4, b'EEOF'
    else: raise ValueError('not an IPS / IPS32 file')
    i, out = 5, []
    while i < len(data):
        if data[i:i + len(end)] == end and i + len(end) >= len(data) - 3: break
        off = int.from_bytes(data[i:i + n], 'big'); i += n
        size = int.from_bytes(data[i:i + 2], 'big'); i += 2
        if size == 0:   # RLE record
            rl = int.from_bytes(data[i:i + 2], 'big'); out.append((off, data[i + 2:i + 3] * rl)); i += 3
        else: out.append((off, data[i:i + size])); i += size
    return out


def parse_pchtxt(text):
    """[(build ID, [(offset in the IPS sense, bytes)])]"""
    groups, bid, shift, on, recs = [], None, 0, False, []
    def flush():
        if bid and recs: groups.append((bid, list(recs)))
        recs.clear()
    for raw in text.splitlines():
        line = raw.split('//')[0].strip()
        if not line: continue
        low = line.lower()
        if low.startswith('@nsobid-'): flush(); bid = re.sub(r'[^0-9a-f]', '', low[8:]); on = False
        elif low.startswith('@flag offset_shift'): shift = int(line.split()[-1], 0)
        elif low.startswith('@enabled'): on = True
        elif low.startswith('@disabled'): on = False
        elif low.startswith('@stop'): break
        elif low.startswith('@'): continue
        elif on:
            m = re.match(r'([0-9a-fA-F]+)\s+(?:"((?:[^"\\]|\\.)*)"|([0-9a-fA-F]+))', line)
            if not m: continue
            off = int(m.group(1), 16) + shift
            val = bytes(m.group(2), 'utf-8').decode('unicode_escape').encode('latin1') + b'\0' if m.group(2) is not None else bytes.fromhex(m.group(3))
            recs.append((off, val))
    flush()
    return groups


def module_images(exe_dir, names):
    import nso2elf
    out = {}
    for n in names:
        p = Path(exe_dir) / n
        if p.is_file():
            img, segs, bss, bid = nso2elf.load(str(p))
            out[bid.hex()[:32]] = (n, img, segs[0][0] + segs[0][1])
    return out


def _module_headers(exe_dir, names):
    """Read only the 0x50-byte NSO header for each module to map build ID -> (name, path) without decompressing."""
    out = {}
    for n in names:
        p = Path(exe_dir) / n
        if p.is_file():
            with open(p, 'rb') as f:
                hdr = f.read(0x50)
            if len(hdr) >= 0x50 and hdr[:4] == b'NSO0':
                out[hdr[0x40:0x50].hex()[:32]] = (n, p)
    return out


def cuts_for(patch_files, exe_dir, names, registered=None, log=print):
    """{build ID: [[offset, original hex, new hex, reason]]} for the modules in exe_dir; registered: {build ID: profile cuts} to keep clear of"""
    import bisect, nso2elf
    headers = _module_headers(exe_dir, names)
    loaded = {}   # bid -> (name, img, text_end) lazily decompressed only for matched modules
    out = {}
    for pf in patch_files:
        try:
            if pf.suffix.lower() == '.pchtxt': groups = parse_pchtxt(pf.read_text(encoding='utf-8', errors='replace'))
            else: groups = [(re.sub(r'[^0-9a-f]', '', pf.stem.lower()), parse_ips(pf.read_bytes()))]
        except ValueError as e: log(f'[RED] mod {pf}: {e}; skipped'); continue
        for bid, recs in groups:
            hit = next((k for k in headers if bid and (bid.startswith(k) or k.startswith(bid[:32]))), None)
            if not hit:
                log(f'mod {pf.parent.parent.name}/{pf.name}: for build {bid[:16] or "?"}, which is not a module of this game version ({", ".join(m[0] + " " + k[:16] for k, m in headers.items())}); skipped')
                continue
            if hit not in loaded:
                mname, mp = headers[hit]
                img, segs, _, _ = nso2elf.load(str(mp))
                loaded[hit] = (mname, img, segs[0][0] + segs[0][1])
            name, img, text_end = loaded[hit]
            taken = sorted((o, o + len(bytes.fromhex(ob))) for o, ob, nb, why in (registered or {}).get(hit, []))
            starts = [a for a, _ in taken]
            n = 0
            for off, val in recs:
                o = off - NSO_HEADER
                end = o + len(val)
                if o < 0 or end > len(img): log(f'[RED] mod {pf.name}: patch at {off:#x} is outside {name}; skipped'); continue
                idx = bisect.bisect_right(starts, o)
                overlap = (idx > 0 and taken[idx - 1][1] > o) or (idx < len(taken) and taken[idx][0] < end)
                if overlap: log(f'mod {pf.name}: patch at {name}+{o:#x} overlaps a cut the game profile makes; the profile\'s fix is kept'); continue
                old = bytes(img[o:end])
                if old == val: continue
                out.setdefault(hit, []).append([o, old.hex(), val.hex(), f'mod {pf.parent.parent.name}/{pf.name}'])
                taken.insert(idx, (o, end)); starts.insert(idx, o); n += 1
            log(f'mod {pf.parent.parent.name}/{pf.name}: {n} patch(es) for {name} ({hit[:16]})')
    return out


def _mod_files_sig(mod_dirs):
    """Deterministic fingerprint of all files inside mod_dirs (paths, sizes, mtimes)."""
    import hashlib
    h = hashlib.sha256()
    for md in mod_dirs:
        md_s = str(Path(md).resolve())
        h.update(md_s.encode('utf-8') + b'\0')
        rows = []
        for dp, _, fns in os.walk(md):
            for f in fns:
                p = os.path.join(dp, f)
                rel = os.path.relpath(p, md).replace(os.sep, '/')
                st = os.stat(p)
                rows.append((rel, st.st_size, st.st_mtime_ns))
        for rel, sz, mt in sorted(rows):
            h.update(f'{rel}\0{sz}\0{mt}\n'.encode('utf-8'))
    return h.hexdigest()


def overlay_romfs(romfs, mod_dirs, dest, log=print):
    """romfs with each mod folder's files laid over it (later mods win), as hard links in dest; dest is reused when nothing changed"""
    import concurrent.futures as cf, shutil
    files = {}
    for dp, _, fns in os.walk(romfs):
        for f in fns:
            p = os.path.join(dp, f); files[os.path.relpath(p, romfs).replace(os.sep, '/').lower()] = (p, os.path.relpath(p, romfs).replace(os.sep, '/'))
    replaced = added = 0
    for md in mod_dirs:
        for dp, _, fns in os.walk(md):
            for f in fns:
                p = os.path.join(dp, f); rel = os.path.relpath(p, md).replace(os.sep, '/')
                if rel.lower() in files: replaced += 1; files[rel.lower()] = (p, files[rel.lower()][1])
                else: added += 1; files[rel.lower()] = (p, rel)
    sig = f'{len(files)} {replaced} {added} {_mod_files_sig(mod_dirs)}'
    dest = Path(dest); stamp = dest.with_name(dest.name + '.stamp')   # beside the folder, so it is no game file
    if dest.is_dir() and stamp.is_file() and stamp.read_text(encoding='utf-8') == sig:
        log(f'mods: reusing the RomFS with {replaced} file(s) replaced and {added} added ({dest})'); return dest
    tmp = dest.with_name(dest.name + '.partial')
    if tmp.exists(): shutil.rmtree(tmp)
    for d in sorted({os.path.dirname(r) for _, r in files.values()}): (tmp / d).mkdir(parents=True, exist_ok=True)
    def one(item):
        src, rel = item
        try: os.link(src, tmp / rel)
        except OSError: shutil.copy2(src, tmp / rel)
    with cf.ThreadPoolExecutor(min(32, (os.cpu_count() or 4) * 2)) as ex: list(ex.map(one, files.values(), chunksize=256))
    if dest.exists(): shutil.rmtree(dest)
    os.replace(tmp, dest)
    stamp.write_text(sig, encoding='utf-8')
    log(f'mods: RomFS with {replaced} file(s) replaced and {added} added ({len(files):,} files, hard links)')
    return dest


def overlay_romfs_image(src_img, mod_dirs, dest_img, log=print):
    """Overlay RomFS mod directories onto a DMROMFS1 RomFS.img without extracting it.
    Copies the source image's data block as-is (preserving all unmodified file offsets and flags),
    appends mod files at the end, and writes a fresh sorted breadth-first DMROMFS1 index."""
    import json, romfs_image
    src_img = Path(src_img)
    dest_img = Path(dest_img)
    stamp = dest_img.with_name(dest_img.name + '.stamp')

    src_id = romfs_image.file_identity(src_img)
    mods_sig = _mod_files_sig(mod_dirs)

    # Collect mod files (later mod_dirs win on path conflict, case-insensitively)
    mod_map = {}   # lower_rel -> (src_path, orig_rel)
    for md in mod_dirs:
        for dp, _, fns in os.walk(md):
            for f in fns:
                p = os.path.join(dp, f)
                rel = os.path.relpath(p, md).replace(os.sep, '/')
                if rel.encode('utf-8') in romfs_image.ARTIFACTS: continue
                mod_map[rel.lower()] = (p, rel)

    if not mod_map:
        return src_img

    if dest_img.is_file() and stamp.is_file():
        try:
            st = json.loads(stamp.read_text(encoding='utf-8'))
            if st.get('src') == src_id and st.get('mods') == mods_sig and st.get('dst') == romfs_image.file_identity(dest_img):
                log(f'mods: reusing overlaid RomFS image ({st.get("replaced", 0)} replaced, {st.get("added", 0)} added): {dest_img}')
                return dest_img
        except (OSError, ValueError):
            pass

    # Read existing DMROMFS1 header and index (preserving original offsets, sizes, and damaged flags)
    with open(src_img, 'rb') as f:
        magic, ioff, isz, count = romfs_image.HEAD.unpack(f.read(romfs_image.HEAD.size))
        if magic != romfs_image.MAGIC:
            raise ValueError(f'{src_img}: not a DMROMFS1 image')
        f.seek(ioff)
        raw_idx = f.read(isz)

    pool = raw_idx[count * romfs_image.ENT.size:]
    ents = [romfs_image.ENT.unpack_from(raw_idx, k * romfs_image.ENT.size) for k in range(count)]

    # Build mutable tree: node = {'dirs': {bytes_name: node}, 'files': {bytes_name: (off, sz, flags, host_path_or_None)}}
    root = {'dirs': {}, 'files': {}}
    lower_dir_names = {}    # (id(parent_node), lower_str) -> bytes_name
    lower_file_names = {}   # (id(parent_node), lower_str) -> bytes_name

    def _load(idx_k, node):
        a, b, _, _, t, _ = ents[idx_k]
        if t != 0: return
        for c in range(a, a + b):
            ca, cb, cno, cnl, ct, cfl = ents[c]
            cname = pool[cno:cno + cnl]
            clow = cname.decode('utf-8', 'surrogateescape').lower()
            if ct == 0:
                child = {'dirs': {}, 'files': {}}
                node['dirs'][cname] = child
                lower_dir_names[(id(node), clow)] = cname
                _load(c, child)
            else:
                node['files'][cname] = (ca, cb, cfl, None)
                lower_file_names[(id(node), clow)] = cname
    _load(0, root)

    replaced = added = 0
    for _, (host_p, rel) in sorted(mod_map.items()):
        parts = [pt for pt in rel.split('/') if pt]
        if not parts: continue
        cur = root
        for d in parts[:-1]:
            key = (id(cur), d.lower())
            if key in lower_dir_names:
                cur = cur['dirs'][lower_dir_names[key]]
            else:
                db = d.encode('utf-8')
                child = {'dirs': {}, 'files': {}}
                cur['dirs'][db] = child
                lower_dir_names[key] = db
                cur = child
        fn = parts[-1]
        fkey = (id(cur), fn.lower())
        if fkey in lower_file_names:
            replaced += 1
            fb = lower_file_names[fkey]
        else:
            added += 1
            fb = fn.encode('utf-8')
            lower_file_names[fkey] = fb
        cur['files'][fb] = (0, 0, 0, host_p)

    # Copy src_img via kernel-accelerated shutil.copyfile (uses CopyFileEx / ReFS block-clone), truncate to ioff, append mod files & new index
    import shutil
    part = dest_img.with_name(dest_img.name + '.part')
    dest_img.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src_img, part)
    with open(part, 'r+b', buffering=4 << 20) as fout:
        fout.seek(ioff)
        fout.truncate(ioff)
        off = ioff

        # Flatten tree breadth-first (matching romfs_image.entries / layout)
        flat = [[b'', True, 0, 0, 0, root]]   # name, isdir, a, b, flags, node_or_None
        i = 0
        while i < len(flat):
            _, isdir, _, _, _, node = flat[i]
            if isdir:
                kids = [(n, True, node['dirs'][n]) for n in node['dirs']] + [(n, False, node['files'][n]) for n in node['files']]
                kids.sort(key=lambda x: x[0])
                flat[i][2], flat[i][3] = len(flat), len(kids)
                for kn, kisdir, kval in kids:
                    if kisdir:
                        flat.append([kn, True, 0, 0, 0, kval])
                    else:
                        foff, fsz, ffl, host_p = kval
                        if host_p is not None:
                            foff = off
                            fsz = romfs_image.copy_file(host_p, fout)
                            off += fsz
                            ffl = 0
                        flat.append([kn, False, foff, fsz, ffl, None])
            i += 1

        new_pool, new_idx = bytearray(), bytearray()
        for name, isdir, a, b, fl, _ in flat:
            new_idx += romfs_image.ENT.pack(a, b, len(new_pool), len(name), 0 if isdir else 1, fl)
            new_pool += name
        new_idx += new_pool
        head = romfs_image.HEAD.pack(romfs_image.MAGIC, off, len(new_idx), len(flat))
        fout.write(new_idx)
        fout.seek(0)
        fout.write(head)

    os.replace(part, dest_img)
    stamp.write_text(json.dumps({
        'src': src_id, 'mods': mods_sig, 'dst': romfs_image.file_identity(dest_img),
        'replaced': replaced, 'added': added,
    }), encoding='utf-8')
    log(f'mods: RomFS image with {replaced} file(s) replaced and {added} added ({dest_img})')
    return dest_img
