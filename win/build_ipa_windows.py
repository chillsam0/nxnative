#!/usr/bin/env python3
# NSP / XCI / NSZ / XCZ / NUP / dump -> iOS IPA on Windows 10/11 (no Mac or Xcode required).
# Runs upstream scripts/build_ipa_from_nsp.py with macOS-only tools mapped to Windows equivalents:
#   nx_extract / dmsh_xlate  -> native Windows .NET 10 builds (auto-built from in-repo sources if needed)
#   xcrun metal / metallib   -> Apple Metal Developer Tools for Windows (via win/pyshim + win/xcrun.py)
#   spirv-cross / glslang    -> native Windows builds (Vulkan SDK / PATH)
#   dm/ios/tools/build_ipa.sh -> win/build_app.py (LLVM clang + ld64.lld + iPhoneOS SDK + UIKit Launcher.m + macho_sign.py)
# Usage: python win/build_ipa_windows.py <NSP folder or .nup file> [-k <prod.keys>] [options]
import importlib.util, json, os, shutil, subprocess, sys, time
from pathlib import Path

WIN = Path(__file__).resolve().parent
REPO = WIN.parent
SHIM = WIN / 'pyshim'


def _cached_tool_sha(exe):
    """Read cached --source-sha keyed by (size, mtime_ns), avoiding repeated .NET CLR cold starts."""
    try:
        st = exe.stat()
        cf = exe.with_suffix('.sha_cache')
        tag = f'{st.st_size}:{st.st_mtime_ns}'
        if cf.is_file():
            lines = cf.read_text(encoding='utf-8').splitlines()
            if len(lines) == 2 and lines[0] == tag:
                return lines[1].strip()
    except OSError:
        tag = None
    r = subprocess.run([str(exe), '--source-sha'], capture_output=True, text=True, timeout=60, errors='replace')
    if r.returncode != 0:
        return None
    got = r.stdout.strip()
    if tag is not None:
        try: exe.with_suffix('.sha_cache').write_text(f'{tag}\n{got}\n', encoding='utf-8')
        except OSError: pass
    return got


def _ensure_dotnet_tool(proj_rel, out_rel, exe_name, want_sha, extra_args=()):
    out_dir = WIN / out_rel
    exe = out_dir / (f'{exe_name}.exe' if os.name == 'nt' else exe_name)
    r2r_mark = out_dir / '.r2r'
    if exe.is_file() and r2r_mark.is_file() and _cached_tool_sha(exe) == want_sha:
        return exe
    proj = REPO / proj_rel
    print(f'[nxnative-win] building {exe_name} (ReadyToRun) from {proj_rel}...', flush=True)
    # PublishReadyToRun precompiles IL to native x64/arm64 code so every invocation skips CLR JIT (~3-5x faster)
    r = subprocess.run(['dotnet', 'publish', str(proj), '-c', 'Release', '-p:PublishAot=false', '-p:PublishReadyToRun=true',
                        '--self-contained', 'false', *extra_args, '-o', str(out_dir), '-v', 'quiet', '-nologo'],
                       capture_output=True, text=True)
    if r.returncode != 0 or not exe.is_file():
        r = subprocess.run(['dotnet', 'build', str(proj), '-c', 'Release', '-p:PublishAot=false', *extra_args, '-o', str(out_dir), '-v', 'quiet', '-nologo'],
                           capture_output=True, text=True)
        if r.returncode != 0 or not exe.is_file():
            sys.exit(f'[RED] failed to build {exe_name}:\n{(r.stderr or r.stdout)[-2000:]}')
    try: r2r_mark.write_text('1\n', encoding='utf-8')
    except OSError: pass
    try: exe.with_suffix('.sha_cache').unlink(missing_ok=True)
    except OSError: pass
    return exe


def _discover_mods_dir(argv_rest):
    """Find the mods/ directory from NXW_MODS_DIR or beside the game files passed on the CLI."""
    explicit = os.environ.get('NXW_MODS_DIR')
    if explicit:
        p = Path(explicit)
        return p if p.is_dir() else None
    # Scan positional arguments (skipping known value-taking options)
    skip_next = False
    value_opts = {'-k', '--keys', '--aoc-dir', '--title-id', '-p', '--package', '-o', '--out',
                  '--app-name', '--bundle-id', '--romfs', '--platform', '--icon', '--fallback-icon',
                  '--mac-sign', '--team-id', '--xcode-workspace', '-l', '--language', '--work-dir',
                  '--env-file', '--gpu', '--glslc-play', '--nvn-runtime-python', '--program',
                  '--profile-out', '--progress', '--acnh-speedfix', '--exefs-patches'}
    pos = []
    for a in argv_rest:
        if skip_next: skip_next = False; continue
        if a in value_opts: skip_next = True; continue
        if a.startswith('-'): continue
        pos.append(a)
    if not pos: return None
    nsp = Path(pos[0]).resolve()
    base = nsp.parent if nsp.is_file() else nsp
    cands = [base / 'mods']
    if base.name.endswith('_nxw'): cands.append(base.parent / 'mods')
    return next((c for c in cands if c.is_dir()), None)


def _registered_cuts_from_files(files):
    """Load CUTS dicts from patch files ({build_id: list_of_cuts}) and the set of build IDs each file claims."""
    registered = {}
    for pf in files:
        pf = Path(pf)
        if not pf.is_file() or pf.suffix != '.py': continue
        spec = importlib.util.spec_from_file_location(f'_nxw_inspect_{pf.stem}', pf)
        if not spec or not spec.loader: continue
        m = importlib.util.module_from_spec(spec)
        try: spec.loader.exec_module(m)
        except Exception: continue
        for bid, cuts in getattr(m, 'CUTS', {}).items():
            registered.setdefault(bid, []).extend(cuts)
    return registered


def _prepare_auto_sdk_cuts(repo, exe_dir, out_json, log=print):
    """Run win/sdk_auto_cuts.py as a fallback only when sdk_patches.py neither registers nor MATCH_CUTS-matches this sdk."""
    sdk_p = Path(exe_dir) / 'sdk'
    if not sdk_p.is_file(): return None
    try:
        # Read only the 0x50-byte NSO header first to avoid decompressing sdk on registered builds or cache hits
        with open(sdk_p, 'rb') as f:
            hdr = f.read(0x50)
        if len(hdr) < 0x50: return None
        bid = hdr[0x40:0x50].hex()
        sdk_pf = repo / 'dm/tools/sdk_patches.py'
        auto_pf = WIN / 'sdk_auto_cuts.py'
        out_json = Path(out_json)
        stamp_p = out_json.with_suffix('.stamp')
        s_sdk, s_sp, s_ap = sdk_p.stat(), sdk_pf.stat(), auto_pf.stat()
        sig = f'{bid}:{s_sdk.st_size}:{s_sdk.st_mtime_ns}:{s_sp.st_size}:{s_sp.st_mtime_ns}:{s_ap.st_size}:{s_ap.st_mtime_ns}'
        if stamp_p.is_file():
            try:
                cached = stamp_p.read_text(encoding='utf-8').splitlines()
                if len(cached) >= 2 and cached[0] == sig:
                    return out_json if (cached[1] == '1' and out_json.is_file()) else None
            except OSError:
                pass
        sys.path.insert(0, str(repo / 'dm/tools'))
        import nso_syms, nso_match, struct
        spec = importlib.util.spec_from_file_location('_nxw_sdk_patches', sdk_pf)
        sdk_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sdk_mod)
        def _save_stamp(has_cuts):
            try:
                stamp_p.parent.mkdir(parents=True, exist_ok=True)
                stamp_p.write_text(f'{sig}\n{"1" if has_cuts else "0"}\n', encoding='utf-8')
            except OSError:
                pass
        if bid in getattr(sdk_mod, 'CUTS', {}):
            _save_stamp(False)
            return None
        text_end = struct.unpack_from('<III', hdr, 0x10)[2]
        img = nso_syms.load(str(sdk_p))
        if nso_match.resolve(img, text_end, getattr(sdk_mod, 'MATCH_CUTS', {}).get('sdk', []), report=lambda _: None, red=False):
            _save_stamp(False)
            return None
        import sdk_auto_cuts
        cuts = sdk_auto_cuts.find(img, text_end, log=log)
        if not cuts:
            _save_stamp(False)
            return None
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps({bid: [list(c) for c in cuts]}, indent=1) + '\n', encoding='utf-8')
        _save_stamp(True)
        log(f'sdk auto cuts: {len(cuts)} fallback cut(s) for unregistered sdk {bid[:16]}')
        return out_json
    except Exception as e:
        log(f'sdk auto cuts: skipped ({e})')
        return None


def _prepare_mod_cuts(mods_dir, exe_dir, mod_names, existing_patch_files, out_json, log=print):
    """Convert .ips / .pchtxt mods into NXW_MOD_CUTS JSON ({extend, new}) without overriding registered profile cuts."""
    if not mods_dir: return None
    import mods as mods_mod
    patch_fs, _ = mods_mod.find(mods_dir)
    if not patch_fs: return None
    registered = _registered_cuts_from_files(existing_patch_files)
    by_bid = mods_mod.cuts_for(patch_fs, exe_dir, mod_names, registered=registered, log=log)
    if not by_bid: return None
    payload = {'extend': {}, 'new': {}}
    for bid, cuts in by_bid.items():
        bucket = 'extend' if bid in registered else 'new'
        payload[bucket][bid] = cuts
    out_json = Path(out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(payload, indent=1) + '\n', encoding='utf-8')
    return out_json


def install_hooks(up, repo=REPO, extra_paths=(), xl_exe=None, nx_exe=None, sc=None, mods_dir=None):
    """Install all Windows/Linux monkey-patches on the loaded scripts/build_ipa_from_nsp.py module."""
    import doctor
    BuildError = up.BuildError
    up.TOOL_PATHS = list(extra_paths)
    if xl_exe is not None:
        up.translator_key = lambda xlate: ('files', [xl_exe])
        _orig_build_shaders = up.build_shaders
        def build_shaders(py, repo, sh, xlate, env, logs, g, pkg_key=None, mac=False, seen=None, pull=None):
            return _orig_build_shaders(py, repo, sh, xl_exe, env, logs, g, pkg_key=pkg_key, mac=mac, seen=seen, pull=pull)
        up.build_shaders = build_shaders

    def check_prereqs(env, xlate, mac=False):
        if mac: raise BuildError('the Mac platforms need a Mac')
        bad = [r for r in doctor.checks() if r['required'] and not r['ok']]
        if bad: raise BuildError('missing on this PC: ' + '; '.join(f'{r["name"]} ({r["how"]})' for r in bad) + ' (python win/doctor.py lists them)')
    up.check_prereqs = check_prereqs

    if nx_exe is not None:
        def find_nx_extract(repo, env):
            got, want = _cached_tool_sha(nx_exe), up.nx_extract_source_sha(repo)
            if not got or got != want:
                raise BuildError(f'nx_extract mismatch ({got} / {want}): delete win/build/tools/nx_extract and rerun')
            return nx_exe
        up.find_nx_extract = find_nx_extract

    orig_patch_files = up.patch_files
    def patch_files(repo, exe_dir, mods, game_id=None):
        f = orig_patch_files(repo, exe_dir, mods, game_id)
        extra_f = [Path(j) for j in (os.environ.get('NXW_MOD_CUTS'), os.environ.get('NXW_AUTO_SDK_CUTS')) if j and Path(j).is_file()]
        return f + extra_f
    up.patch_files = patch_files

    orig_rewrite = up.rewrite
    def rewrite(py, repo, exe_dir, out, env, logs, g, provisional=False):
        env2 = dict(env)
        tmp_dir = Path(out).parent / 'tmp'
        mod_names = g.modules_in(exe_dir)
        existing_pf = orig_patch_files(repo, exe_dir, mod_names, env2.get('DM_GAME'))
        prev_mod = os.environ.get('NXW_MOD_CUTS')
        prev_sdk = os.environ.get('NXW_AUTO_SDK_CUTS')
        try:
            mod_json = _prepare_mod_cuts(mods_dir, exe_dir, mod_names, existing_pf, tmp_dir / 'mod_cuts.json', log=up.say)
            if mod_json:
                env2['NXW_MOD_CUTS'] = str(mod_json)
                os.environ['NXW_MOD_CUTS'] = str(mod_json)
            else:
                env2.pop('NXW_MOD_CUTS', None)
                os.environ.pop('NXW_MOD_CUTS', None)
            auto_json = _prepare_auto_sdk_cuts(repo, exe_dir, tmp_dir / 'auto_sdk_cuts.json', log=up.say)
            if auto_json:
                env2['NXW_AUTO_SDK_CUTS'] = str(auto_json)
                os.environ['NXW_AUTO_SDK_CUTS'] = str(auto_json)
            else:
                env2.pop('NXW_AUTO_SDK_CUTS', None)
                os.environ.pop('NXW_AUTO_SDK_CUTS', None)
            return orig_rewrite(py, repo, exe_dir, out, env2, logs, g, provisional=provisional)
        finally:
            if prev_mod is None: os.environ.pop('NXW_MOD_CUTS', None)
            else: os.environ['NXW_MOD_CUTS'] = prev_mod
            if prev_sdk is None: os.environ.pop('NXW_AUTO_SDK_CUTS', None)
            else: os.environ['NXW_AUTO_SDK_CUTS'] = prev_sdk
    up.rewrite = rewrite

    orig_packed_romfs = up.packed_romfs
    def packed_romfs(repo, game, app, *, trinity_overlay=None):
        source = orig_packed_romfs(repo, game, app, trinity_overlay=trinity_overlay)
        if not mods_dir:
            return source
        import mods as mods_mod
        _, romfs_dirs = mods_mod.find(mods_dir)
        if not romfs_dirs:
            return source
        if up.rfs.is_image(source):
            dst = mods_mod.overlay_romfs_image(Path(source), romfs_dirs, Path(game) / 'RomFS.mods.img', log=up.say)
            return up.rfs.Path(dst)
        dst = mods_mod.overlay_romfs(Path(source), romfs_dirs, Path(game) / 'RomFS.mods', log=up.say)
        return up.rfs.Path(dst)
    up.packed_romfs = packed_romfs

    up.can_clone = lambda d: False
    up.apple_silicon = lambda: True

    def heap_estimate(repo, d, patched, work, env, logs, g):
        up.PROG.stage('heap estimate (no Mac host)')
        sig = {}
        if int(g.get('sys_resource', '0'), 0) and int(g.get('app_pool', '0'), 0) > 0x80000000:
            sig['app_pool'] = ('0x80000000', 'virtual address memory and no heap check on Windows: 2 GB pool')
        for k, (v, why) in sig.items(): up.say(f'heap estimate: {k} {v}: {why}')
        if sig: g = up.set_keys(g, sig, 'Heap estimate on Windows (no Mac host)')
        p = g.dir / 'game.tsv'
        p.write_text(p.read_text(encoding='utf-8') + f'\n# heap check: {time.strftime("%Y-%m-%d")}, estimated on Windows without booting the game\n', encoding='utf-8')
        up.PROG.end('set ' + ', '.join(sig) if sig else 'guessed keys kept')
        return type(g)(g.dir)
    up.heap_check = heap_estimate

    def region_skip(repo, d, patched, work, env, logs, g, mac_only=False, *, aoc=None):
        up.PROG.stage('address regions (no Mac host)')
        p = g.dir / 'game.tsv'
        p.write_text(p.read_text(encoding='utf-8') + f'\n# address regions: {time.strftime("%Y-%m-%d")}, not checked (no Mac host on this PC)\n', encoding='utf-8')
        up.PROG.end('skipped (needs Mac host)')
        return type(g)(g.dir)
    up.region_check = region_skip

    up.toolchain = lambda repo, env=None: (
        ('cmd', ['xcrun', '-sdk', 'iphoneos', 'metal', '--version']),
        ('cmd', ['xcrun', '-sdk', 'macosx', 'metal', '--version']),
        ('files', [sc]) if sc else ('cmd', [os.environ.get('SPIRV_CROSS', 'spirv-cross'), '--version']),
    )

    CAP = {'glslc': ('glslc_capture', 'DM_GLSLC_CAPTURE', 'nvn'), 'vk': ('vk_capture', 'DM_VK_CAPTURE', 'vulkan'), 'gl': ('gl_capture', 'DM_GL_CAPTURE', 'gl')}

    def device_capture(kind, d, patched, work, env, g, want, done_fn, msl=None, aoc=None):
        name, var, gfx = CAP[kind]
        up.PROG.stage(f'{name.replace("_", " ")} (from the device)')
        nsp = work.parent
        roots = [nsp] + ([nsp.parent] if nsp.name.endswith('_nxw') else [])
        cands = [r / n for r in roots for n in (name, f'{g.id}_capture/{name}', f'{g.id}_capture')]
        for c in cands:
            if not c.is_dir(): continue
            got = done_fn(c)
            if not got: continue
            if want and not got >= want:
                up.say(f'[RED] {c} holds {len(got & want)} of the {len(want)} shaders the profile names: run the capture IPA longer and copy the folder again')
                continue
            dst = d / name; up.rmtree(dst); shutil.copytree(c, dst)
            up.PROG.end(f'{len(got)} shaders from {c}')
            return dst
        envf = work / 'tmp' / 'capture_env.txt'; envf.parent.mkdir(parents=True, exist_ok=True)
        envf.write_text(f'# shader capture (win/build_ipa_windows.py)\n{var}={name}\n', encoding='utf-8')
        stem = (g.get('ipa') or f'{g.id}.ipa').rsplit('.', 1)[0]
        out = nsp / f'{stem}-capture.ipa'
        nacp = d / 'control.nacp'
        try: gname = subprocess.run([sys.executable, str(repo / 'dm/tools/nacp.py'), str(nacp)], capture_output=True, text=True).stdout.strip() if nacp.exists() else ''
        except OSError: gname = ''
        cenv = dict(env, GAME=g.id, W=str(work / 'ipa_capture'), PATCHED=str(patched), ROMFS=str(up.rfs.source(d)), AOC=str(aoc or ''), GFXAPI='nvn' if msl else gfx, DM_ENV_FILE=str(envf), NXW_CAPTURE_IPA='1',
                    DM_DISPLAY_NAME=f'{gname or stem} (capture)', DM_SHOW_FPS='NO')
        up.PROG.set(step='packing the capture IPA')
        up.run([sys.executable, str(WIN / 'build_app.py'), str(out)], work / 'logs' / 'capture_ipa.log', env=cenv)
        up.PROG.end(ok=False)
        want_n = f'{len(want)} ' if want else ''
        raise BuildError(f'this game compiles {want_n}shaders only at run time; capture them on your iPhone: 1) Sideload {out} and run until the title screen, wait a minute. '
                         f'2) Copy "On My iPhone > {gname or stem} (capture) > {name}" to {nsp}. 3) Run the build again.')

    def capture_glslc(repo, dirs, pkg_ver, patched, work, env, logs, g):
        d = dirs[pkg_ver]
        want = up.glslc_wanted(g)
        if want and up.glslc_done(d / 'glslc_capture') >= want: up.say(f'reusing captured run-time shaders: {d / "glslc_capture"}'); return
        device_capture('glslc', d, patched, work, env, g, want, up.glslc_done)
    up.capture_glslc = capture_glslc

    # Emulated ARM64 Oodle / LZ5 decoder for games that compress shaders with Oodle (Unreal, Trinity, etc.)
    def build_mac_host(repo, out, env, logs, g):
        return WIN / 'nxw_oodle_host'
    up.build_mac_host = build_mac_host
    up.UE_DECODE_SECS = up.UE_DECODE_SECS * 20

    import love_shaders
    def capture_shaders(repo, d, patched, work, env, logs, g, api, msl=None, aoc=None):
        if api != 'gl' or msl is not None or not love_shaders.is_love(d / 'ExeFS/main'):
            return device_capture(api, d, patched, work, env, g, up.capture_wanted(g, api), lambda c: up.capture_done(c, api), msl=msl, aoc=aoc)
        out, part = d / 'gl_capture', d / 'gl_capture.partial'
        up.PROG.stage('GL shader reconstruction (LÖVE)')
        up.rmtree(part)
        try: table = g.table(up.CAPTURES['gl']['table'])
        except Exception: table = None
        r = love_shaders.generate(d / 'ExeFS/main', up.rfs.source(d), part, table, log=up.say)
        if r is None:
            up.PROG.end('not a LÖVE game')
            return device_capture('gl', d, patched, work, env, g, up.capture_wanted(g, 'gl'), lambda c: up.capture_done(c, 'gl'), aoc=aoc)
        up.rmtree(out); part.rename(out)
        up.PROG.end(f'{len(r[0])} shaders')
        return out
    up.capture_shaders = capture_shaders


def main():
    if sys.platform == 'darwin':
        sys.exit('win/build_ipa_windows.py is the Windows/Linux driver: on a Mac run scripts/build_ipa_from_nsp.py')
    if os.name != 'nt':
        os.environ['NXW_LINUX'] = '1'
    for bad in ('--prepare-xcode',):
        if bad in sys.argv:
            sys.exit(f'{bad} needs a Mac with Xcode')
    for i, a in enumerate(sys.argv):
        if (a == '--platform' and i + 1 < len(sys.argv) and sys.argv[i + 1] != 'ios') or (a.startswith('--platform=') and a != '--platform=ios'):
            sys.exit('only --platform ios builds on Windows (the Mac platforms run the game in the Mac host)')

    if '-h' in sys.argv or '--help' in sys.argv:
        print('Windows options:\n'
              '  --entitlements       embed Increased Memory Limit entitlement via ad-hoc Mach-O signature (default)\n'
              '  --no-entitlements    leave executable unsigned without entitlements\n'
              '  --mods DIR           Switch-style mods folder (exefs/*.ips|*.pchtxt and romfs/...; auto-detected if mods/ sits beside game files)\n'
              '  --pso-ios-min VER    override iOS deployment target for offline Metal 4 pipeline archives (e.g. 26.0)\n'
              '  --clean-obj          clear the shared compiled object cache (win/build/obj) before building\n'
              '  (Use --romfs separate for a small IPA + separate Documents/romfs.img)\n')

    rest = []
    it = iter(sys.argv[1:])
    for a in it:
        if a == '--entitlements': os.environ['NXW_ENTITLEMENTS'] = '1'
        elif a == '--no-entitlements': os.environ['NXW_ENTITLEMENTS'] = '0'
        elif a == '--split-data': rest += ['--romfs', 'separate']
        elif a == '--mods':
            try: os.environ['NXW_MODS_DIR'] = next(it)
            except StopIteration: sys.exit('--mods requires a directory path')
        elif a.startswith('--mods='): os.environ['NXW_MODS_DIR'] = a.split('=', 1)[1]
        elif a == '--pso-ios-min':
            try: os.environ['DM_PSO_IOS_MIN'] = next(it)
            except StopIteration: sys.exit('--pso-ios-min requires a version (e.g. 26.0)')
        elif a.startswith('--pso-ios-min='): os.environ['DM_PSO_IOS_MIN'] = a.split('=', 1)[1]
        elif a == '--clean-obj':
            shutil.rmtree(WIN / 'build/obj', ignore_errors=True)
        else: rest.append(a)
    sys.argv[1:] = rest

    # Ensure every child Python loads our subprocess/LF/Windows shim
    os.environ['PYTHONPATH'] = os.pathsep.join([str(SHIM)] + [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p and p != str(SHIM)])
    os.environ.setdefault('PYTHONUTF8', '1')
    _cpus = os.cpu_count() or 4
    # 1.5x logical CPUs (12 on 8-core, 24 on 16-core, capped at 32) hides Windows CreateProcess/pipe latency
    # without the L3/RAM thrashing of 2x; dmsh_win_pool.py runs multi-process 'spawn' workers on cold builds (>=32 misses)
    os.environ.setdefault('J', str(max(4, min(32, (_cpus * 3) // 2))))
    os.environ.setdefault('DMSH_PROCS', os.environ['J'])
    # Metal Developer Tools for Windows ships 32023.850 while upstream locks Xcode 27.2's 32023.922
    os.environ.setdefault('DM_ALLOW_OTHER_METAL', '1')

    if Path(getattr(sys.modules.get('sitecustomize'), '__file__', '') or '').resolve() != (SHIM / 'sitecustomize.py').resolve():
        _spec = importlib.util.spec_from_file_location('nxw_shim', SHIM / 'sitecustomize.py')
        _spec.loader.exec_module(importlib.util.module_from_spec(_spec))

    sys.path.insert(0, str(WIN))
    import toolchain as tc

    # Put LLVM, VulkanSDK (spirv-cross, glslang), zstd, dotnet and Python Scripts (nsz) on PATH
    extra = [str(p) for p in (tc.llvm_bin(),) if p]
    for tname in ('spirv-cross', 'zstd', 'glslang', 'glslangValidator'):
        tp = tc.tool_on_path(tname)
        if tp and str(tp.parent) not in extra: extra.append(str(tp.parent))
    if tc.WINDOWS:
        py_scripts = Path(sys.executable).parent / 'Scripts'
        user_scripts = Path(os.environ.get('APPDATA', '')) / f'Python/Python{sys.version_info.major}{sys.version_info.minor}/Scripts'
        for sd in (py_scripts, user_scripts, Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'dotnet'):
            if sd.is_dir() and str(sd) not in extra: extra.append(str(sd))
    os.environ['PATH'] = os.pathsep.join(extra + [os.environ.get('PATH', '')])

    sc = tc.tool_on_path('spirv-cross')
    if sc: os.environ.setdefault('SPIRV_CROSS', str(sc))

    # Ensure native Windows dmsh_xlate.exe and nx_extract.exe match in-repo sources
    sys.path.insert(0, str(REPO / 'dm/gfx/tools'))
    import dmsh_chain
    xl_sha = dmsh_chain.xlate_source_sha()
    xl_exe = _ensure_dotnet_tool('dm/gfx/tools/dmsh_xlate/dmsh_xlate.csproj', 'build/tools/dmsh_xlate', 'dmsh_xlate', xl_sha, (f'-p:XlateSourceSha={xl_sha}',))
    os.environ['XLATE'] = str(xl_exe)

    spec = importlib.util.spec_from_file_location('build_ipa_from_nsp', REPO / 'scripts/build_ipa_from_nsp.py')
    up = importlib.util.module_from_spec(spec)
    sys.modules['build_ipa_from_nsp'] = up
    spec.loader.exec_module(up)

    nx_exe = _ensure_dotnet_tool('dm/tools/nx_extract/nx_extract.csproj', 'build/tools/nx_extract', 'nx_extract', up.nx_extract_source_sha(REPO))
    mods_dir = _discover_mods_dir(rest)
    if mods_dir:
        import mods as mods_mod
        pfs, rds, mnames = mods_mod.summarize(mods_dir)
        if pfs or rds:
            up.say(f'mods: found {", ".join(mnames)} ({len(pfs)} code patch file(s), {len(rds)} RomFS folder(s)) in {mods_dir}')
    install_hooks(up, repo=REPO, extra_paths=extra, xl_exe=xl_exe, nx_exe=nx_exe, sc=sc, mods_dir=mods_dir)

    sys.argv[0] = str(REPO / 'scripts/build_ipa_from_nsp.py')
    return up.cli(sys.argv[1:])


if __name__ == '__main__':
    sys.exit(main())
