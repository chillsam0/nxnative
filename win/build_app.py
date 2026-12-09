#!/usr/bin/env python3
# Windows replacement for dm/ios/tools/build_ipa.sh: builds the same unsigned IPA on Windows
# without Xcode or a Mac:
#   xcodegen + xcodebuild    -> LLVM clang (-target arm64-apple-ios26.0 -mcpu=apple-m1 -isysroot <iPhoneOS SDK>) + ld64.lld
#   SwiftUI launcher & menu  -> win/ios/Launcher.m (UIKit, implements dm_show_launcher & dm_game_menu)
#   Darwin compiler-rt       -> win/ios/compat_rt.c (__isPlatformVersionAtLeast via _availability_version_check)
#   actool / sips / plutil   -> Pillow PNG icons (CFBundleIcons) + Python plistlib
#   codesign --entitlements  -> win/macho_sign.py (ad-hoc Mach-O signature with XML + DER entitlements)
#   make host_msl + dmhost   -> dm/gfx/tools/host_msl.py + dm/host/Makefile source rules (host, gfx, libvpx, dav1d, opus, spirv-cross)
import concurrent.futures as cf, hashlib, json, os, plistlib, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path

WIN = Path(__file__).resolve().parent
sys.path.insert(0, str(WIN))
import toolchain as tc

REPO = tc.REPO
DM = REPO / 'dm'
IOS = DM / 'ios'
HOST = DM / 'host'
sys.path.insert(0, str(DM / 'tools'))
import romfs as rfs
import shader_lib


def t(msg): print(f'[{time.strftime("%H:%M:%S")}] {msg}', flush=True)
def die(msg): t(f'FAIL: {msg}'); sys.exit(1)


def shim_env(env=None):
    e = dict(os.environ if env is None else env)
    shim = str(WIN / 'pyshim')
    pp = [p for p in e.get('PYTHONPATH', '').split(os.pathsep) if p and p != shim]
    e['PYTHONPATH'] = os.pathsep.join([shim] + pp)
    e.setdefault('PYTHONUTF8', '1')
    return e


def py(*args, env=None, capture=True):
    r = subprocess.run([sys.executable, *map(str, args)], capture_output=capture, text=True, env=shim_env(env))
    if r.returncode:
        die(f'{Path(str(args[0])).name} {" ".join(map(str, args[1:]))}: {(r.stderr or r.stdout or "").strip()[-2000:]}')
    return (r.stdout or '').strip() if capture else ''


# ---- host_msl_gen.h (dm/gfx/msl/*.metal compiled for iphoneos 26.0) ----
def build_host_msl(out_h):
    msl_srcs = sorted((DM / 'gfx/msl').glob('*.metal'), key=lambda p: p.name)
    if not msl_srcs: die('no dm/gfx/msl/*.metal sources found')
    out_h = Path(out_h)
    out_h.parent.mkdir(parents=True, exist_ok=True)
    ios_min = tc.setting('ios_deployment', tc.IOS_DEPLOYMENT)
    r = subprocess.run([sys.executable, str(DM / 'gfx/tools/host_msl.py'), '--sdk', 'iphoneos', '--min', ios_min, str(out_h), *map(str, msl_srcs)],
                       capture_output=True, text=True, env=shim_env())
    if r.returncode:
        print(r.stderr[-3000:], file=sys.stderr)
        die('host_msl.py failed')
    if r.stderr.strip(): t(r.stderr.strip().splitlines()[-1])
    return out_h.parent


def _expand_make_list(expr, base_dir):
    """Expand space-separated tokens and $(sort $(wildcard ...)) expressions from dm/host/Makefile"""
    out = []
    pos = 0
    while pos < len(expr):
        m = re.search(r'\$\(sort\s+\$\(wildcard\s+([^)]+)\)\)', expr[pos:])
        if not m:
            out += [base_dir / tok for tok in expr[pos:].split() if tok]
            break
        out += [base_dir / tok for tok in expr[pos:pos + m.start()].split() if tok]
        globs = m.group(1).split()
        matched = []
        for pat in globs:
            if '/' in pat:
                d, g = pat.rsplit('/', 1)
                matched += [base_dir / d / p.name for p in (base_dir / d).glob(g)]
            else:
                matched += list(base_dir.glob(pat))
        out += sorted(matched, key=lambda p: os.path.relpath(p, base_dir).replace('\\', '/'))
        pos += m.end()
    return out


# ---- dm/host/Makefile source rules, reproduced ----
def host_sources(game_h_dir, msl_h_dir):
    """Returns list of (source_path, extra_flags, extra_incs) matching dm/host/Makefile for iOS (host + gfx + libvpx + dav1d + opus + spirv-cross)"""
    mk = (HOST / 'Makefile').read_text(encoding='utf-8')
    m_src = re.search(r'^SRC=(.+)$', mk, re.M)
    m_gfx = re.search(r'^GFX=(.+)$', mk, re.M)
    if not m_src or not m_gfx:
        die('dm/host/Makefile missing SRC= or GFX= line')

    src = _expand_make_list(m_src.group(1), HOST)
    gfx = _expand_make_list(m_gfx.group(1), HOST)

    vpx = DM / 'third_party/libvpx'
    vpx_src = sorted(vpx.rglob('*.c'), key=lambda p: p.as_posix())

    dav1d = DM / 'third_party/dav1d'
    dav1d_src = sorted(
        [p for p in (dav1d / 'src').glob('*.c') if not p.name.endswith('_tmpl.c')]
        + [dav1d / 'src/arm/cpu.c']
        + list((dav1d / 'config/tmpl').glob('*.c'))
        + [p for p in (dav1d / 'src/arm/64').glob('*.S') if not p.name.endswith('_tmpl.S') and p.name != 'util.S'],
        key=lambda p: p.as_posix()
    )

    opus = DM / 'third_party/opus'
    opus_src = sorted(opus.rglob('*.c'), key=lambda p: p.as_posix())

    spirv_cross = DM / 'third_party/spirv-cross'
    spirv_cross_src = sorted(spirv_cross.glob('*.cpp'), key=lambda p: p.as_posix())

    host_incs = [
        DM / 'gfx/nvn/include', Path(msl_h_dir), DM / 'third_party/vulkan-headers/include',
        Path(game_h_dir), vpx, dav1d / 'include', opus / 'include', DM / 'third_party/stb_vorbis',
        spirv_cross,
    ]
    host_files = []
    host_dirs = []
    for s in src + gfx:
        s = s.resolve()
        if s.stem.endswith('_mac'): continue   # Mac-only sources (front_mac.m, audio_input_mac.m)
        if s.parent == (IOS / 'Sources').resolve(): continue
        host_files.append(s)
        if s.parent not in host_dirs: host_dirs.append(s.parent)
    host_incs_resolved = [p.resolve() for p in host_incs]
    for d in host_dirs:
        if d not in host_incs_resolved: host_incs_resolved.append(d)

    vpx_incs = [vpx.resolve(), (vpx / 'config').resolve()]
    dav1d_incs = [dav1d.resolve(), (dav1d / 'include').resolve(), (dav1d / 'config').resolve()]
    dav1d_flags = ['-fvisibility=hidden', '-fomit-frame-pointer', '-fno-align-functions']
    opus_incs = [opus.resolve(), (opus / 'include').resolve(), (opus / 'celt').resolve(), (opus / 'silk').resolve(), (opus / 'src').resolve()]
    opus_flags = [
        '-fvisibility=hidden', '-DOPUS_BUILD', '-DUSE_ALLOCA', '-DHAVE_LRINTF', '-DHAVE_LRINT',
        '-DOPUS_ARM_MAY_HAVE_NEON_INTR', '-DOPUS_ARM_PRESUME_NEON_INTR', '-DOPUS_ARM_PRESUME_AARCH64_NEON_INTR',
    ]
    spirv_cross_incs = [spirv_cross.resolve()]
    spirv_cross_flags = ['-fvisibility=hidden']

    items = [(f, [], host_incs_resolved) for f in host_files]
    items += [(f.resolve(), [], vpx_incs) for f in vpx_src]
    items += [(f.resolve(), dav1d_flags, dav1d_incs) for f in dav1d_src]
    items += [(f.resolve(), opus_flags, opus_incs) for f in opus_src]
    items += [(f.resolve(), spirv_cross_flags, spirv_cross_incs) for f in spirv_cross_src]
    return items, host_incs_resolved


FRAMEWORKS_BASE = [
    'Security', 'Photos', 'WebKit', 'UserNotifications', 'QuartzCore', 'Metal', 'MetalFX', 'GameController',
    'CoreBluetooth', 'CoreHaptics', 'AudioToolbox', 'CoreAudio', 'AVFAudio',
    'CoreFoundation', 'CoreGraphics', 'VideoToolbox', 'CoreMedia', 'CoreVideo',
    'ImageIO', 'UniformTypeIdentifiers', 'UIKit', 'Foundation', 'Network',
]
IMPORT = re.compile(r'^\s*#\s*(?:import|include)\s*<(\w+)/', re.M)


def frameworks(sdk, files):
    fw_dir = sdk / 'System/Library/Frameworks'
    out = list(FRAMEWORKS_BASE)
    for f in files:
        if f.suffix not in ('.m', '.c', '.h'): continue
        for name in IMPORT.findall(f.read_text(encoding='utf-8', errors='replace')):
            if name not in out and (fw_dir / f'{name}.framework').is_dir(): out.append(name)
    return [n for n in out if (fw_dir / f'{n}.framework').is_dir()]


def dep_newer(o, mtime_cache=None):
    d = o.with_suffix('.d')
    if not d.exists(): return True
    mt = o.stat().st_mtime
    text = d.read_text(errors='replace').replace('\\\n', ' ')
    for dep in re.split(r'(?<!\\)\s+', text.split(':', 1)[-1]):
        dep = dep.replace('\\ ', ' ').strip()
        if not dep: continue
        if mtime_cache is not None:
            dmt = mtime_cache.get(dep)
            if dmt is None:
                try: dmt = os.path.getmtime(dep)
                except OSError: dmt = -1.0
                mtime_cache[dep] = dmt
            if dmt > mt: return True
        elif os.path.exists(dep) and os.path.getmtime(dep) > mt:
            return True
    return False


_CLANG_SIG_CACHE = {}
_COMPAT_RT_CACHE = {}


def _clang_sig(clang, sdk):
    """Short stable identifier for the compiler + SDK pair (keys the shared cross-game object cache)."""
    sdk_ver, sdk_build = tc.sdk_settings(sdk)
    ck = (str(clang), str(sdk), sdk_ver, sdk_build)
    if ck in _CLANG_SIG_CACHE: return _CLANG_SIG_CACHE[ck]
    r = subprocess.run([str(clang), '--version'], capture_output=True, text=True)
    ver = (r.stdout or '').splitlines()[0].strip() if r.returncode == 0 else str(clang)
    sig = hashlib.sha256(f'{ver}\0{sdk}\0{sdk_ver}\0{sdk_build}'.encode('utf-8')).hexdigest()[:10]
    _CLANG_SIG_CACHE[ck] = sig
    return sig


def _write_if_changed(path, text):
    """Write text to path only when content differs, preserving mtime so incremental compiles reuse .o files."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        try:
            if path.read_text(encoding='utf-8') == text:
                return False
        except OSError:
            pass
    path.write_text(text, encoding='utf-8')
    return True


_REPO_RES = REPO.resolve()


def _is_shareable_item(f, incs, shared_exclude_dirs):
    """True if compiling f depends only on repository sources/headers (no per-game generated dir like Gen/profile)."""
    f_res = Path(f).resolve()
    try:
        f_res.relative_to(_REPO_RES)
    except ValueError:
        return False
    ex_list = [Path(ex).resolve() for ex in shared_exclude_dirs if ex is not None]
    if not ex_list: return True
    for ex_res in ex_list:
        if f_res == ex_res or ex_res in f_res.parents:
            return False
        for inc in incs:
            inc_res = inc if isinstance(inc, Path) and inc.is_absolute() else Path(inc).resolve()
            if inc_res == ex_res or ex_res in inc_res.parents:
                return False
    return True


def compile_items(clang, sdk, items, obj_dir, extra_defs=(), shared_obj_dir=None, shared_exclude_dirs=()):
    target = f'arm64-apple-ios{tc.setting("ios_deployment", tc.IOS_DEPLOYMENT)}'
    base = ['-target', target, '-isysroot', str(sdk), '-O2', '-mcpu=apple-m1', '-w', '-fno-common', '-DNS_BLOCK_ASSERTIONS=1', *extra_defs]
    obj_dir.mkdir(parents=True, exist_ok=True)
    csig = ''
    if shared_obj_dir is not None:
        shared_obj_dir = Path(shared_obj_dir)
        shared_obj_dir.mkdir(parents=True, exist_ok=True)
        csig = _clang_sig(clang, sdk)
    ex_resolved = tuple(Path(ex).resolve() for ex in shared_exclude_dirs if ex is not None)
    mtime_cache = {}
    jobs, objs = [], []
    reused_shared = 0
    clang_p = Path(clang)
    cand_xx = clang_p.with_name(clang_p.stem + '++' + clang_p.suffix)
    clangxx = cand_xx if cand_xx.exists() else (tc.llvm_tool('clang++') or clang_p)
    cxx_driver = [str(clangxx)] if clangxx != clang_p else [str(clang_p), '--driver-mode=g++']
    main_c = (HOST / 'main.c').resolve()
    for f, extra_flags, incs in items:
        inc_flags = [f'-I{i}' for i in incs]
        compiler = [str(clang)]
        if f == main_c: flags = base + extra_flags + ['-std=gnu11', '-Dmain=dm_main'] + inc_flags
        elif f.suffix == '.c': flags = base + extra_flags + ['-std=gnu11'] + inc_flags
        elif f.suffix == '.m': flags = base + extra_flags + ['-std=gnu11', '-fobjc-arc'] + inc_flags
        elif f.suffix in ('.cpp', '.cc', '.cxx'):
            compiler = cxx_driver
            flags = base + extra_flags + ['-std=c++17'] + inc_flags
        elif f.suffix == '.S': flags = base + extra_flags + inc_flags
        else: continue
        use_shared = shared_obj_dir is not None and _is_shareable_item(f, incs, ex_resolved)
        key_src = (csig + '\0' if use_shared else '') + str(f) + '\0' + '\0'.join(flags)
        key = hashlib.sha256(key_src.encode()).hexdigest()[:12]
        out_dir = shared_obj_dir if use_shared else obj_dir
        o = out_dir / f'{f.stem}-{key}.o'
        objs.append(o)
        if o.exists() and o.stat().st_mtime >= f.stat().st_mtime and not dep_newer(o, mtime_cache):
            if use_shared: reused_shared += 1
            continue
        jobs.append((compiler, f, o, flags))
    extra_msg = f', {reused_shared} from shared cache' if reused_shared else ''
    t(f'compile: {len(jobs)} of {len(objs)} files{extra_msg} (clang {target})')
    def one(j):
        compiler, f, o, flags = j
        d = o.with_suffix('.d')
        tmp_o = f'{o}.{os.getpid()}.tmp'
        r = subprocess.run([*compiler, *flags, '-MMD', '-MF', str(d), '-c', str(f), '-o', tmp_o], capture_output=True, text=True)
        if r.returncode == 0: os.replace(tmp_o, o)
        else:
            try: os.remove(tmp_o)
            except OSError: pass
        return f, r
    bad = []
    with cf.ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
        for i, (f, r) in enumerate(ex.map(one, jobs), 1):
            if r.returncode: bad.append((f, r.stderr))
            if i % 50 == 0 or i == len(jobs): t(f'compile: {i}/{len(jobs)}')
    if bad:
        for f, err in bad[:5]:
            print(f'---- {f}\n' + '\n'.join(l for l in err.splitlines() if 'error' in l or 'fatal' in l)[:3000], file=sys.stderr)
        die(f'{len(bad)} file(s) did not compile')
    return objs


def compat_rt_needed(clang):
    ck = str(clang)
    if ck in _COMPAT_RT_CACHE: return _COMPAT_RT_CACHE[ck]
    r = subprocess.run([str(clang), '-print-resource-dir'], capture_output=True, text=True)
    res = Path(r.stdout.strip()) if r.returncode == 0 else None
    out = None if (res and list(res.glob('lib/darwin/libclang_rt.ios.a'))) else (WIN / 'build' / 'compat_rt.o')
    _COMPAT_RT_CACHE[ck] = out
    return out


def link(clang, sdk, objs, fws, embed_flags, out, sign_adhoc=True):
    target = f'arm64-apple-ios{tc.setting("ios_deployment", tc.IOS_DEPLOYMENT)}'
    rt = compat_rt_needed(clang)
    # Pass object paths via ld64.lld -filelist so deep game folders (270+ .o files) stay well under Windows' 32 KB CreateProcess limit.
    with tempfile.TemporaryDirectory() as td:
        fl = Path(td) / 'objs.filelist'
        fl.write_text('\n'.join(map(str, objs)) + '\n', encoding='utf-8', newline='\n')
        args = [
            str(clang), '-target', target, '-isysroot', str(sdk), '-fuse-ld=lld', '-fobjc-arc',
            *(['-Wl,-adhoc_codesign'] if sign_adhoc else []),
            '-o', str(out), '-Xlinker', '-filelist', '-Xlinker', str(fl),
            '-Wl,-rpath,@executable_path/Frameworks', '-lobjc', '-lz', '-lc++',
            *[x for f in fws for x in ('-framework', f)], *embed_flags,
        ]
        if rt: args.append(str(rt))
        t(f'link: {len(objs)} objects, {len(fws)} frameworks (ld64.lld)')
        r = subprocess.run(args, capture_output=True, text=True)
        if r.returncode: print(r.stderr[-6000:], file=sys.stderr); die('link failed')


# ---- bundle metadata ----
def info_plist(bundle_id, name, version, category, show_fps, lang, sdk_ver, sdk_build, icons):
    p = {
        'CFBundleDevelopmentRegion': 'en',
        'CFBundleExecutable': 'DmIOS',
        'CFBundleIdentifier': bundle_id,
        'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': 'DmIOS',
        'CFBundleDisplayName': name,
        'CFBundlePackageType': 'APPL',
        'CFBundleShortVersionString': version,
        'CFBundleVersion': version,
        'CFBundleSupportedPlatforms': ['iPhoneOS'],
        'DTPlatformName': 'iphoneos',
        'DTPlatformVersion': sdk_ver,
        'DTSDKName': f'iphoneos{sdk_ver}',
        'DTSDKBuild': sdk_build,
        'MinimumOSVersion': tc.setting('ios_deployment', tc.IOS_DEPLOYMENT),
        'LSRequiresIPhoneOS': True,
        'UIDeviceFamily': [1, 2],
        'UIRequiredDeviceCapabilities': ['arm64'],
        # Matches dm/ios/project.yml info.properties
        'UILaunchScreen': {},
        'UIFileSharingEnabled': True,
        'LSSupportsOpeningDocumentsInPlace': True,
        'UISupportedInterfaceOrientations': [
            'UIInterfaceOrientationLandscapeRight',
            'UIInterfaceOrientationLandscapeLeft',
        ],
        'UISupportedInterfaceOrientations~ipad': [
            'UIInterfaceOrientationPortrait',
            'UIInterfaceOrientationPortraitUpsideDown',
            'UIInterfaceOrientationLandscapeRight',
            'UIInterfaceOrientationLandscapeLeft',
        ],
        'UIStatusBarHidden': True,
        'UIViewControllerBasedStatusBarAppearance': False,
        'LSApplicationCategoryType': category,
        'DMShowFPS': bool(show_fps),
        'DMLanguage': lang,
        'LSSupportsGameMode': True,
        'GCSupportsControllerUserInteraction': True,
        'NSBluetoothAlwaysUsageDescription': 'Plays Nintendo Switch 2 controllers over Bluetooth while you hold Sync on one.',
        'NSLocalNetworkUsageDescription': 'Finds other players on this Wi-Fi for local play.',
        'NSBonjourServices': ['_http._tcp'],
        'NSPhotoLibraryAddUsageDescription': 'Saves the screenshots you take in the game to your photo library.',
        'GCSupportedGameControllers': [{'ProfileName': 'ExtendedGamepad'}],
        'CADisableMinimumFrameDurationOnPhone': True,
        'UIApplicationSceneManifest': {
            'UIApplicationSupportsMultipleScenes': False,
            'UISceneConfigurations': {
                'UIWindowSceneSessionRoleApplication': [{
                    'UISceneConfigurationName': 'Default',
                    'UISceneDelegateClassName': 'SceneDelegate',
                }],
                'UIWindowSceneSessionRoleExternalDisplayNonInteractive': [{
                    'UISceneConfigurationName': 'TV',
                    'UISceneDelegateClassName': 'DmTVSceneDelegate',
                }],
            },
        },
    }
    if icons:
        p['CFBundleIcons'] = {'CFBundlePrimaryIcon': {'CFBundleIconFiles': ['AppIcon60x60'], 'CFBundleIconName': 'AppIcon'}}
        p['CFBundleIcons~ipad'] = {'CFBundlePrimaryIcon': {'CFBundleIconFiles': ['AppIcon60x60', 'AppIcon76x76', 'AppIcon83.5x83.5'], 'CFBundleIconName': 'AppIcon'}}
    return p


ICONS = [
    ('AppIcon60x60@2x.png', 120),
    ('AppIcon60x60@3x.png', 180),
    ('AppIcon76x76@2x~ipad.png', 152),
    ('AppIcon83.5x83.5@2x~ipad.png', 167),
    ('AppIcon.png', 1024),
]


def _link_or_copy(src, dst):
    try: os.link(src, dst)
    except OSError: shutil.copy2(src, dst)


def make_icons(src, app):
    src = Path(src)
    try:
        st = src.stat()
        key = hashlib.sha256(f'{src.resolve()}\0{st.st_size}\0{st.st_mtime_ns}'.encode('utf-8')).hexdigest()[:16]
        cdir = WIN / 'build/icons' / key
        if all((cdir / name).is_file() for name, _ in ICONS):
            for name, _ in ICONS: _link_or_copy(cdir / name, app / name)
            t(f'app icon (cached): {src}')
            return True
    except OSError:
        cdir = None
    try: from PIL import Image
    except ImportError: t('no app icon: Pillow is not installed (pip install pillow); the home-screen icon stays blank'); return False
    try:
        im = Image.open(src).convert('RGB')
    except Exception as e:
        die(f'the icon {src} is not an image Pillow can read ({e}): give a JPEG or PNG')
    if cdir is not None:
        cdir.mkdir(parents=True, exist_ok=True)
        for name, px in ICONS:
            dst = cdir / name
            im.resize((px, px), Image.LANCZOS).save(dst, 'PNG')
            _link_or_copy(dst, app / name)
    else:
        for name, px in ICONS: im.resize((px, px), Image.LANCZOS).save(app / name, 'PNG')
    t(f'app icon: {src}')
    return True


def build_shared_fonts_cached(dst_dir, font, lfont):
    """Build or reuse the 6 game-independent shared TTFs from win/build/fonts/<hash>/."""
    import make_shared_fonts
    names = [fn for _, fn, _ in make_shared_fonts.TYPES] + [make_shared_fonts.EXT]
    h = hashlib.sha256()
    for p in (Path(font), Path(lfont), DM / 'tools/make_shared_fonts.py', DM / 'tools/make_ext_font.py'):
        try:
            st = p.stat()
            h.update(f'{p.resolve()}\0{st.st_size}\0{st.st_mtime_ns}\0'.encode('utf-8'))
        except OSError:
            h.update(f'{p}\0missing\0'.encode('utf-8'))
    try:
        import fontTools
        h.update(getattr(fontTools, '__version__', '').encode('utf-8'))
    except ImportError:
        pass
    cdir = WIN / 'build/fonts' / h.hexdigest()[:16]
    dst = Path(dst_dir)
    dst.mkdir(parents=True, exist_ok=True)
    if all((cdir / n).is_file() for n in names):
        for n in names: _link_or_copy(cdir / n, dst / n)
        return True
    tmp = cdir.with_name(cdir.name + f'.{os.getpid()}.tmp')
    if tmp.exists(): shutil.rmtree(tmp, ignore_errors=True)
    make_shared_fonts.build(str(tmp), str(font), str(lfont))
    cdir.parent.mkdir(parents=True, exist_ok=True)
    try:
        if not cdir.exists(): os.replace(tmp, cdir)
        else: shutil.rmtree(tmp, ignore_errors=True)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
        for n in names:
            if (cdir / n).is_file(): _link_or_copy(cdir / n, dst / n)
        if all((dst / n).is_file() for n in names): return True
        make_shared_fonts.build(str(dst), str(font), str(lfont))
        return False
    for n in names: _link_or_copy(cdir / n, dst / n)
    return False


def git_commit():
    try:
        c = subprocess.run(['git', '-C', str(DM), 'rev-parse', '--short=12', 'HEAD'], capture_output=True, text=True, timeout=10)
        if c.returncode == 0 and c.stdout.strip():
            commit = c.stdout.strip()
            st = subprocess.run(['git', '-C', str(DM), 'status', '--porcelain', '--untracked-files=no'], capture_output=True, text=True, timeout=10)
            if st.returncode == 0 and st.stdout.strip(): commit += '+dirty'
            return commit
    except OSError:
        pass
    cf_file = REPO / '.nxnative-commit'
    if cf_file.is_file():
        return cf_file.read_text(encoding='utf-8').strip()
    return ''


def lib_has(lib_dir):
    v = shader_lib.view(lib_dir)
    return v.exists() and any(v.glob('*_b.metallib'))


def check_program(gm, v, game_id, patched, romfs, msl_ios, gfx, capture=False):
    prof = gm.load(game_id)
    gd = prof.dir
    if not (gd / 'game.tsv').exists(): die(f'no game profile {gd}/game.tsv')
    if not (patched / 'main.fixups.tsv').exists(): die(f'no rewritten main in {patched} (run dm/tools/patch_nso.py first)')
    mods = py(DM / 'games/game.py', 'modules', game_id, patched).split()
    for m in mods:
        if not ((patched / f'{m}.patched.bin').exists() and (patched / f'{m}.fixups.tsv').exists()):
            die(f'no rewritten module {patched}/{m} (run dm/tools/patch_nso.py first)')
    marker = prof.get('romfs_marker')
    if not (romfs / marker).exists(): die(f'no RomFS at {romfs} (missing {marker})')
    if not gfx:
        if lib_has(msl_ios / f'b-{v}'): gfx = 'nvn'
        elif (msl_ios / 'vk/vk_shaders.metallib').exists(): gfx = 'vulkan'
        elif (msl_ios / 'gl/gl_shaders.metallib').exists(): gfx = 'gl'
        else: gfx = 'nvn'
    if capture:
        msldir = {'vulkan': 'vk', 'gl': 'gl', 'none': 'none'}.get(gfx, f'b-{v}')
        return prof, mods, gfx, msldir
    if gfx == 'none':
        return prof, mods, gfx, 'none'
    if gfx == 'vulkan':
        if not (msl_ios / 'vk/vk_shaders.metallib').exists(): die(f'no iOS Vulkan shader library {msl_ios}/vk')
        msldir = 'vk'
    elif gfx == 'gl':
        if not (msl_ios / 'gl/gl_shaders.metallib').exists(): die(f'no iOS GL shader library {msl_ios}/gl')
        msldir = 'gl'
    else:
        msldir = f'b-{v}'
        lib_dir = msl_ios / msldir
        if not lib_has(lib_dir): die(f'no iOS shader libraries {lib_dir}')
        inputs = py(DM / 'gfx/tools/dmsh_chain.py', '--inputs', env=dict(os.environ, DM_GAME=game_id))
        stamp = shader_lib.read_stamp(lib_dir)
        if stamp.get('game') != game_id or stamp.get('inputs') != inputs:
            die(f'the iOS shader libraries {lib_dir} are not a full build from this profile\'s current tables (inputs {inputs}; stamp {stamp})')
        c1 = gd / 'c1_full.tsv'
        first_line = (c1.read_text(encoding='utf-8').splitlines()[:1] or [''])[0] if c1.exists() else ''
        if not re.match(rf'^# chain b-{re.escape(v)} inputs {re.escape(inputs)}( |$)', first_line):
            die(f'{c1} is missing or not made from these libraries (chain {v}, inputs {inputs})')
    if gfx == 'nvn' and (gd / 'gl_capture.tsv').is_file() and (gd / 'gl_capture.tsv').stat().st_size > 0:
        if not ((msl_ios / 'gl/gl_shaders.metallib').is_file() and (msl_ios / 'gl/gl_shaders.tsv').is_file()):
            die(f'no supplemental GL shader library and table at {msl_ios}/gl')
    return prof, mods, gfx, msldir


def apply_launcher_defaults(path, spec):
    """Apply build-time default overrides (KEY=VALUE,...) to generated launcher.json without locking rows in env.txt."""
    pairs = [p.strip() for p in (spec or '').split(',') if p.strip()]
    if not pairs: return
    doc = json.loads(Path(path).read_text(encoding='utf-8'))
    by_env = {s['env']: s for s in doc.get('settings', []) if isinstance(s, dict) and 'env' in s}
    applied = []
    for pair in pairs:
        if '=' not in pair: die(f'NXW_LAUNCHER_DEFAULTS: expected KEY=VALUE, got {pair!r}')
        k, v = (x.strip() for x in pair.split('=', 1))
        s = by_env.get(k)
        if not s: die(f'NXW_LAUNCHER_DEFAULTS: {k} is not a setting offered by this game\'s launcher.json')
        kind = s.get('kind')
        if kind == 'choice':
            opts = [o[0] for o in s.get('options', [])]
            if v not in opts: die(f'NXW_LAUNCHER_DEFAULTS: {k}={v!r} not in {opts}')
        elif kind == 'toggle':
            on_v, off_v = s.get('on', '1'), s.get('off', '0')
            if v not in (on_v, off_v): die(f'NXW_LAUNCHER_DEFAULTS: {k}={v!r} must be {on_v!r} or {off_v!r}')
        elif kind == 'range':
            try: fv = float(v)
            except ValueError: die(f'NXW_LAUNCHER_DEFAULTS: {k}={v!r} is not a number')
            lo, hi = float(s['min']), float(s['max'])
            if not (lo <= fv <= hi): die(f'NXW_LAUNCHER_DEFAULTS: {k}={v!r} outside [{lo}, {hi}]')
        else:
            die(f'NXW_LAUNCHER_DEFAULTS: unsupported kind {kind!r} for {k}')
        s['default'] = v
        applied.append(f'{k}={v}')
    Path(path).write_text(json.dumps(doc, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    t('launcher defaults: ' + ', '.join(applied))


def copy_program_tables(game_id, prof, patched, vnacp, gfx, td, env, capture=False, extra_patched=()):
    gd = prof.dir
    td.mkdir(parents=True, exist_ok=True)
    for pat in ('*.fixups.tsv', '*.gates.tsv', '*.cuts.tsv', '*.obs.tsv'):
        for f in patched.glob(pat): shutil.copy2(f, td)
    if (patched / 'nro.tsv').exists(): shutil.copy2(patched / 'nro.tsv', td)
    if gfx in ('vulkan', 'gl', 'none'):
        if (gd / 'shader_map.tsv').exists(): shutil.copy2(gd / 'shader_map.tsv', td)
    else:
        for f in ('shader_map.tsv', 'c1_full.tsv'):
            if capture and not (gd / f).exists(): continue
            shutil.copy2(gd / f, td)
    if gfx == 'nvn':
        if (gd / 'cb_extent.tsv').exists(): shutil.copy2(gd / 'cb_extent.tsv', td)
        else: t(f'no {gd}/cb_extent.tsv: the host copies whole uniform bindings')
        for f in ('shader_pairs.tsv', 'pso_pairs.tsv'):
            if (gd / f).exists(): shutil.copy2(gd / f, td)
    if (gd / 'pso_manifest.tsv.gz').exists(): shutil.copy2(gd / 'pso_manifest.tsv.gz', td)
    elif (gd / 'pso_manifest.tsv').exists(): shutil.copy2(gd / 'pso_manifest.tsv', td)
    else: t('no pso_manifest.tsv(.gz): no bundled prewarm seed list')
    repo_gd = DM / 'games' / game_id
    ach_tsv = gd / 'achievements.tsv' if (gd / 'achievements.tsv').exists() else repo_gd / 'achievements.tsv'
    ach_icons = gd / 'achievements_icons' if (gd / 'achievements_icons').is_dir() else repo_gd / 'achievements_icons'
    if ach_tsv.exists(): shutil.copy2(ach_tsv, td)
    if ach_icons.is_dir():
        shutil.copytree(ach_icons, td / 'achievements_icons', dirs_exist_ok=True)
    t('launcher: ' + py(DM / 'games/settings.py', game_id, patched, vnacp, td / 'launcher.json', *extra_patched, env=dict(env, GFXAPI=gfx)))
    if env.get('NXW_LAUNCHER_DEFAULTS'):
        apply_launcher_defaults(td / 'launcher.json', env['NXW_LAUNCHER_DEFAULTS'])
    if vnacp and Path(vnacp).is_file(): shutil.copy2(vnacp, td / 'control.nacp')
    else: t(f'[RED] no control data at {vnacp}: fs::GetCacheStorageMax fails in the app')


def probe_metal_tt(gpus, osmin):
    """Check whether the installed metal-tt supports the requested GPU arch(s) and iOS deployment target before pso_offline.py runs its isolation loop. Returns an error string, or None."""
    exe = tc.metal_tool('iphoneos', 'metal-tt')
    if not exe: return 'metal-tt is not installed'
    with tempfile.TemporaryDirectory() as td:
        js = Path(td) / 'probe.mtl4-json'
        js.write_text('{}\n', encoding='utf-8', newline='\n')
        out = Path(td) / 'probe.mtl4a'
        for raw in gpus.split(','):
            g = raw.strip()
            if not g: continue
            arch = g if g.startswith('applegpu_') else f'applegpu_{g}'
            r = subprocess.run(tc.cmd(exe) + ['-arch', arch, '-ios-version-min', osmin, str(js), '-o', str(out)],
                               capture_output=True, text=True)
            if r.returncode:
                msg = (r.stderr or r.stdout or f'exit {r.returncode}').strip().splitlines()[-1]
                return msg
    return None


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--prepare-xcode':
        die('--prepare-xcode makes an Xcode project: it needs a Mac (this Windows build packs the IPA directly)')
    env = os.environ
    game = env.get('GAME') or die('GAME is not set')
    w = Path(env.get('W') or die('W is not set: W=<NSP folder>/<title ID>-work'))
    sys.path.insert(0, str(DM / 'games'))
    import game as gm
    prof0 = gm.load(game)
    pkg = prof0.get('package')
    patched0 = Path(env.get('PATCHED') or w / f'build/patched_{pkg}')
    romfs0 = rfs.Path(env.get('ROMFS') or rfs.source(w / f'data/{pkg}'))
    msl_ios0 = Path(env.get('MSL_IOS') or w / 'build/ios/dmsh_b')
    aoc = Path(env['AOC']) if env.get('AOC') else (None if 'AOC' in env else w / 'data/aoc')
    out_ipa = Path(sys.argv[1]) if len(sys.argv) > 1 else w.parent / prof0.get('ipa')

    nacp = w / 'data/v0/control.nacp'
    if not nacp.exists(): nacp = romfs0.parent / 'control.nacp'
    vnacp0 = Path(env['CONTROL']) if env.get('CONTROL') else (romfs0.parent / 'control.nacp')
    if not vnacp0.exists(): vnacp0 = w / 'data/v0/control.nacp'
    import nacp as nacp_mod
    name = env.get('DM_DISPLAY_NAME') or (nacp_mod.name(nacp) if nacp.exists() else prof0.get('name'))
    version = env.get('DM_APP_VERSION') or ((nacp_mod.version(vnacp0) if vnacp0.exists() else '') or '1.0')
    bundle_id = env.get('DM_BUNDLE_ID') or f'org.nxnative.{game.lower()}'
    prefix = env.get('NXW_BUNDLE_PREFIX')
    if prefix and bundle_id.startswith('org.nxnative.'): bundle_id = prefix.rstrip('.') + bundle_id[len('org.nxnative'):]
    show_fps = env.get('DM_SHOW_FPS', '0') in ('1', 'YES', 'true', 'TRUE')
    lang = env.get('DM_LANG') or 'en-US'

    hdr = (DM / 'gfx/nvn/dmsh_chain.h').read_text(encoding='utf-8')
    v = (re.search(r'^#define DMSH_CHAIN "(.*)"', hdr, re.M) or die('no DMSH_CHAIN in dmsh_chain.h')).group(1)
    capture = env.get('NXW_CAPTURE_IPA') == '1'

    if capture:
        gfx0 = env.get('GFXAPI') or 'nvn'
        msldir0 = {'vulkan': 'vk', 'gl': 'gl'}.get(gfx0, f'b-{v}')
        msl_ios0 = w / 'build/ios/empty_msl'
        (msl_ios0 / msldir0).mkdir(parents=True, exist_ok=True)
        t('capture IPA: no shader libraries; the game saves run-time shaders into Documents')
        prof0, mods0, gfx0, msldir0 = check_program(gm, v, game, patched0, romfs0, msl_ios0, gfx0, capture=True)
    else:
        prof0, mods0, gfx0, msldir0 = check_program(gm, v, game, patched0, romfs0, msl_ios0, env.get('GFXAPI') or '')

    programs = []
    if env.get('PROGRAMS_TSV'):
        ptsv = Path(env['PROGRAMS_TSV'])
        if not ptsv.is_file(): die(f'no PROGRAMS_TSV {ptsv}')
        for ln in ptsv.read_text(encoding='utf-8').splitlines():
            if not ln.strip() or ln.startswith('#'): continue
            pn, gid, p_patched, p_romfs, p_msl, p_gfx = ln.split('\t')
            p_prof, p_mods, p_gfx, p_msldir = check_program(gm, v, gid, Path(p_patched), rfs.Path(p_romfs), Path(p_msl), p_gfx, capture=capture)
            programs.append((pn, gid, p_prof, p_mods, Path(p_patched), rfs.Path(p_romfs), Path(p_msl), p_gfx, p_msldir))
            t(f'program {pn}: {gid} ({p_prof.get("name")}), {p_gfx}')

    sdk = tc.ios_sdk() or die('no iPhoneOS SDK: set NXW_IOS_SDK (win/sdk/extract_xip.py extracts it from Xcode.xip)')
    clang = tc.llvm_tool('clang') or die('no clang: install LLVM for Windows')
    if not tc.llvm_tool('ld64.lld'): die('no ld64.lld in the LLVM folder')
    sdk_ver, sdk_build = tc.sdk_settings(sdk)
    t(f'app: {name} {version} ({bundle_id}), language {lang}{", frame-rate counter on" if show_fps else ""}; SDK {sdk.name} {sdk_ver} {sdk_build}')

    base = w / 'build/ios/win'
    gen, app = base / 'Gen', base / 'Payload/DmIOS.app'
    if app.exists(): shutil.rmtree(app)
    (gen / 'profile').mkdir(parents=True, exist_ok=True)
    app.mkdir(parents=True)

    t('generate Gen/ (profile header, host Metal shaders, embedded modules, tables)')
    tmp_hdr = gen / 'profile/game_profile.h.tmp'
    py(DM / 'games/game.py', 'header', game, tmp_hdr)
    _write_if_changed(gen / 'profile/game_profile.h', tmp_hdr.read_text(encoding='utf-8'))
    tmp_hdr.unlink(missing_ok=True)
    msl_h_dir = build_host_msl(WIN / 'build/host_msl/host_msl_gen.h')

    es = gen / 'embed.S'
    embed_flags = []
    if programs:
        es_parts = []
        for pn, gid, p_prof, p_mods, p_patched, p_romfs, _, _, _ in programs:
            jit_img = p_romfs.parent / 'jit/jit.img'
            jargs = ['--jit', str(jit_img)] if jit_img.is_file() else []
            tmp_s = gen / f'embed_p{pn}.S'
            f_out = py(IOS / 'tools/gen_embed.py', '--tag', f'p{pn}', *jargs, p_patched, tmp_s, *p_mods)
            embed_flags += f_out.split()
            es_parts.append(tmp_s.read_text(encoding='utf-8'))
            tmp_s.unlink()
        es_text = '\n'.join(es_parts)
    else:
        jit_img = romfs0.parent / 'jit/jit.img'
        jargs = ['--jit', str(jit_img)] if jit_img.is_file() else []
        embed_flags = py(IOS / 'tools/gen_embed.py', *jargs, patched0, es, *mods0).split()
        es_text = es.read_text(encoding='utf-8')
    es_fixed = re.sub(r'\.incbin "([^"]*)"', lambda m: '.incbin "' + m.group(1).replace('\\', '/') + '"', es_text)
    inc_sig = []
    for inc_p in re.findall(r'\.incbin "([^"]*)"', es_fixed):
        try:
            ist = os.stat(inc_p)
            inc_sig.append(f'{inc_p}\t{ist.st_size}\t{ist.st_mtime_ns}')
        except OSError:
            inc_sig.append(f'{inc_p}\tmissing')
    es_stamp = gen / 'embed.S.stamp'
    es_sig = hashlib.sha256((es_fixed + '\n' + '\n'.join(inc_sig)).encode('utf-8')).hexdigest()
    if not (es.is_file() and es_stamp.is_file() and es_stamp.read_text(encoding='utf-8').strip() == es_sig):
        es.write_text(es_fixed, encoding='utf-8')
        es_stamp.write_text(es_sig + '\n', encoding='utf-8')

    dmres = app / 'dm'
    dmres.mkdir()
    if programs:
        (dmres / 'programs.txt').write_text('\n'.join(p[0] for p in programs) + '\n', encoding='utf-8')
        xp = [p[4] for p in programs]
        for pn, gid, p_prof, _, p_patched, p_romfs, _, p_gfx, _ in programs:
            p_vnacp = vnacp0 if pn == '0' else (p_romfs.parent / 'control.nacp')
            copy_program_tables(gid, p_prof, p_patched, p_vnacp, p_gfx, dmres / f'p{pn}', env, capture=capture, extra_patched=xp)
        lj = dmres / 'p0/launcher.json'
    else:
        copy_program_tables(game, prof0, patched0, vnacp0, gfx0, dmres, env, capture=capture)
        lj = dmres / 'launcher.json'

    try:
        ld = next((s['default'] for s in json.loads(lj.read_text(encoding='utf-8'))['settings'] if s['env'] == 'DM_LANG'), '')
        if ld and ld != lang:
            t(f'game language: the game has no {lang}; packing {ld}, its first')
            lang = ld
    except (OSError, ValueError, KeyError):
        pass

    # Offline Metal 4 pipeline archive (pso_offline.py with metal-tt)
    pso = None
    p4 = prof0.get('pso_mtl4', 'off')
    pg = prof0.get('pso_gpu', '')
    pgk = 'g18p'
    if p4 == 'on' and pg:
        ws = pg.split()
        if 1 <= len(ws) <= 4 and all(w != 'none' and re.fullmatch(r'(applegpu_)?[A-Za-z0-9]+', w) for w in ws):
            pgk = ','.join(ws)
    gpus = env['DM_PSO_GPUS'] if 'DM_PSO_GPUS' in env else (pgk if p4 == 'on' else 'none')
    if gfx0 == 'nvn' and not capture and gpus and gpus != 'none' and (prof0.dir / 'shader_pairs.tsv').exists():
        pso_osmin = env.get('DM_PSO_IOS_MIN') or (sdk_ver.split('.')[0] + '.0' if sdk_ver else tc.IOS_DEPLOYMENT)
        tt_err = probe_metal_tt(gpus, pso_osmin)
        if tt_err and not env.get('DM_PSO_IOS_MIN') and 'deployment target' in tt_err.lower() and env.get('NXW_PSO_AUTO_FALLBACK', '1') != '0':
            fb = tc.setting('ios_deployment', tc.IOS_DEPLOYMENT)
            if fb != pso_osmin and probe_metal_tt(gpus, fb) is None:
                t(f'pipeline archive: metal-tt does not support iOS {pso_osmin} ({tt_err}); using iOS {fb} instead (forward-compatible on iOS {fb}+)')
                pso_osmin = fb
                tt_err = None
        if tt_err:
            hint = ''
            if not env.get('DM_PSO_IOS_MIN') and 'deployment target' in tt_err.lower():
                hint = ' (Metal Developer Tools for Windows only supports up to iOS 26.x; pass --pso-ios-min 26.0 or set DM_PSO_IOS_MIN=26.0)'
            t(f'pipeline archive skipped for {gpus} (iOS {pso_osmin}): {tt_err}{hint}')
        else:
            pso = w / 'build/ios/pso/bundle'
            t(f'pipeline archive for {gpus} (metal-tt, iOS {pso_osmin}; minutes when its inputs changed)')
            r = subprocess.run(
                [sys.executable, str(DM / 'gfx/tools/pso_offline.py'), '--game', game, '--msl', str(msl_ios0 / msldir0),
                 '--out', str(pso), '--work', str(w / 'build/ios/pso/work'), '--gpu', gpus, '--os-min', pso_osmin],
                env=shim_env()
            )
            if r.returncode:
                t('[RED] pipeline archive: pso_offline.py failed; building app without archive (device will build pipeline bases on first start)')
                shutil.rmtree(pso, ignore_errors=True)
                pso = None
    elif gfx0 == 'nvn':
        t('no pipeline archive (' + (f'DM_PSO_GPUS={gpus}' if 'DM_PSO_GPUS' in env else 'profile does not set pso_mtl4 on') + ')')

    if env.get('DM_ENV_FILE'): shutil.copy2(env['DM_ENV_FILE'], dmres / 'env.txt')
    if env.get('DM_IOS_VARIANT'):
        vdir = Path(env['DM_IOS_VARIANT'])
        if programs: die('DM_IOS_VARIANT needs a single program')
        if not ((vdir / 'patched').is_dir() and patched0.resolve() == (vdir / 'patched').resolve()
                and (vdir / 'env.txt').is_file() and (vdir / 'env.txt').stat().st_size > 0
                and (vdir / 'romfs').is_dir()):
            die('DM_IOS_VARIANT needs its matching PATCHED directory, env.txt and romfs overlay')
        dst_var = dmres / 'variant'
        dst_var.mkdir(parents=True, exist_ok=True)
        shutil.copy2(vdir / 'env.txt', dst_var / 'env.txt')
        shutil.copytree(vdir / 'romfs', dst_var / 'romfs', dirs_exist_ok=True)

    # Shared fonts (make_shared_fonts.py: all 6 Switch shared font stand-ins, cached across builds)
    font = tc.std_font() or die('no standard font: set STD_FONT to a TTF with broad Unicode coverage')
    lfont = tc.letter_font() or die('no bold TTF for the button icons: set LETTER_FONT')
    cached_fonts = build_shared_fonts_cached(dmres / 'font', font, lfont)
    t(f'shared fonts{" (cached)" if cached_fonts else ""}: {font} + {lfont}')

    # Compile and link the iOS executable
    items, host_incs = host_sources(gen / 'profile', msl_h_dir)
    ios_incs = [ (IOS / 'Sources').resolve() ] + host_incs
    ios_srcs = [p.resolve() for p in sorted((IOS / 'Sources').glob('*.m'))]
    ios_srcs += [(WIN / 'ios/Launcher.m').resolve(), es.resolve()]
    items += [(f, [], ios_incs) for f in ios_srcs]

    all_files = [f for f, _, _ in items]
    fws = frameworks(sdk, all_files)

    rt = compat_rt_needed(clang)
    if rt:
        rt.parent.mkdir(parents=True, exist_ok=True)
        rt_src = WIN / 'ios/compat_rt.c'
        rt_sig = _clang_sig(clang, sdk) + '\0' + tc.setting('ios_deployment', tc.IOS_DEPLOYMENT)
        rt_stamp = rt.with_suffix('.sig')
        if not (rt.is_file() and rt.stat().st_mtime >= rt_src.stat().st_mtime and rt_stamp.is_file() and rt_stamp.read_text(encoding='utf-8').strip() == rt_sig):
            r = subprocess.run([str(clang), '-target', f'arm64-apple-ios{tc.setting("ios_deployment", tc.IOS_DEPLOYMENT)}',
                                '-isysroot', str(sdk), '-O2', '-mcpu=apple-m1', '-c', str(rt_src), '-o', str(rt)],
                               capture_output=True, text=True)
            if r.returncode: print(r.stderr, file=sys.stderr); die('compat_rt.c failed to compile')
            rt_stamp.write_text(rt_sig + '\n', encoding='utf-8')

    want_ent = env.get('DM_ENTITLEMENTS', 'default') != '' and env.get('NXW_ENTITLEMENTS', '1') != '0'
    shared_obj = None if env.get('NXW_SHARED_OBJ') == '0' else (WIN / 'build/obj')
    objs = compile_items(clang, sdk, items, base / 'obj', shared_obj_dir=shared_obj, shared_exclude_dirs=(gen,))
    link(clang, sdk, objs, fws, embed_flags, app / 'DmIOS', sign_adhoc=want_ent)

    if want_ent:
        import macho_sign
        if env.get('DM_ENTITLEMENTS') and Path(env['DM_ENTITLEMENTS']).is_file():
            ents = plistlib.loads(Path(env['DM_ENTITLEMENTS']).read_bytes())
        else:
            ents = {'com.apple.developer.kernel.increased-memory-limit': True}
        sig_n = macho_sign.sign(str(app / 'DmIOS'), bundle_id, ents)
        t(f'entitlements in ad-hoc signature: {", ".join(ents)} ({sig_n} bytes)')

    icon = Path(env.get('DM_ICON') or romfs0.parent / 'icon.jpg')
    icons = icon.exists() and make_icons(icon, app)
    if not icon.exists(): t(f'no app icon ({icon} not found): the home-screen icon stays blank')

    pl = info_plist(bundle_id, name, version, prof0.get('app_category'), show_fps, lang, sdk_ver, sdk_build, icons)
    pl['DMTitleID'] = game
    if 'DM_PREWARM_UPLOAD_URL' in env:
        prewarm_url = env['DM_PREWARM_UPLOAD_URL']
    else:
        ep = DM / 'services/prewarm-inbox/endpoint.txt'
        prewarm_url = ep.read_text(encoding='utf-8').strip() if ep.is_file() else ''
    if gfx0 == 'nvn' and prewarm_url:
        pl['DMPrewarmUploadURL'] = prewarm_url
    commit = git_commit()
    if commit: pl['DMCommit'] = commit; t(f'source: {commit}')
    if msldir0.startswith('b-'): pl['DMChain'] = msldir0[2:]
    if env.get('DM_METAL_CAPTURE') == '1': pl['MetalCaptureEnabled'] = True; t('Metal frame capture: enabled (DM_METAL_CAPTURE=1)')
    with open(app / 'Info.plist', 'wb') as f: plistlib.dump(pl, f, fmt=plistlib.FMT_BINARY)
    (app / 'PkgInfo').write_bytes(b'APPL????')

    # Assemble pack_ipa.py mappings (mirrors build_ipa.sh)
    P = 'Payload/DmIOS.app'
    skip = [f'{P}/_CodeSignature', f'{P}/embedded.mobileprovision', f'{P}/msl', f'{P}/aoc', f'{P}/romfs',
            f'{P}/romfs.img', f'{P}/romfs.id', f'{P}/html', f'{P}/jit', f'{P}/romfs_programs', f'{P}/pso']
    has_aoc = bool(aoc and aoc.is_dir() and any(aoc.iterdir()))
    if has_aoc: t('add-on content: ' + ' '.join(sorted(p.name for p in aoc.iterdir())))

    maps = []
    if programs:
        if env.get('DM_COPY_ROMFS', 'YES') == 'NO':
            die('DM_COPY_ROMFS=NO: a game of several programs keeps its programs\' files in the app')
        maps.append(f'{P}={app}')
        if has_aoc: maps.append(f'{P}/aoc={aoc}')
        for pn, _, p_prof, _, _, p_romfs, p_msl, p_gfx, p_msldir in programs:
            skip.append(f'{P}/p{pn}')
            maps.append(f'{P}/p{pn}/romfs.img={p_romfs}' if rfs.is_image(p_romfs) else f'{P}/p{pn}/romfs={p_romfs}')
            if p_msldir != 'none': maps.append(f'{P}/msl/p{pn}/{p_msldir}={p_msl / p_msldir}')
            if not capture and p_gfx == 'nvn' and (p_prof.dir / 'gl_capture.tsv').is_file() and (p_prof.dir / 'gl_capture.tsv').stat().st_size > 0:
                maps.append(f'{P}/msl/p{pn}/gl={p_msl / "gl"}')
            for extra in ('html', 'jit', 'romfs_programs'):
                d = p_romfs.parent / extra
                if d.is_dir(): maps.append(f'{P}/p{pn}/{extra}={d}')
        zs = ':'.join(sorted({s for _, _, p_prof, *_ in programs for s in p_prof.get('zip_store').split(':') if s}))
    else:
        if env.get('DM_COPY_ROMFS', 'YES') == 'NO':
            t('no game files in the IPA (DM_COPY_ROMFS=NO): the app takes Documents/romfs.img')
            if rfs.is_image(romfs0):
                id_file = base / 'romfs.id'
                id_txt = py(DM / 'tools/romfs_image.py', '--identity', romfs0, game, version, pkg or '')
                id_file.write_text(id_txt + '\n', encoding='utf-8')
                maps.append(f'{P}/romfs.id={id_file}')
                t(f'game files identity: {id_txt}')
        elif rfs.is_image(romfs0):
            maps.append(f'{P}/romfs.img={romfs0}')
        else:
            maps.append(f'{P}/romfs={romfs0}')
        if has_aoc: maps.append(f'{P}/aoc={aoc}')
        if pso: maps.append(f'{P}/pso={pso}')
        if msldir0 != 'none': maps.append(f'{P}/msl/{msldir0}={msl_ios0 / msldir0}')
        maps.append(f'{P}={app}')
        if not capture and gfx0 == 'nvn' and (prof0.dir / 'gl_capture.tsv').is_file() and (prof0.dir / 'gl_capture.tsv').stat().st_size > 0:
            maps.append(f'{P}/msl/gl={msl_ios0 / "gl"}')
        for extra in ('html', 'jit', 'romfs_programs'):
            d = romfs0.parent / extra
            if d.is_dir(): maps.append(f'{P}/{extra}={d}')
        zs = ':'.join(prof0.get('zip_store').split(':'))

    t('pack IPA (already-compressed game files stored, everything else deflated)')
    pack_opts = ['--store', zs, '--exec', f'{P}/DmIOS']
    for s in skip: pack_opts += ['--skip', s]
    if not pso and env.get('IOS_PULL', '1') != '1': pack_opts += ['--skip-suffix', '_bp.metallib']
    if env.get('DM_SHADER_FILES', '0') == '1': pack_opts += ['--shader-files']

    r = subprocess.run([sys.executable, str(IOS / 'tools/pack_ipa.py'), str(out_ipa), *pack_opts, *maps], env=shim_env())
    if r.returncode: die('pack_ipa')
    sz = out_ipa.stat().st_size
    t(f'done: {out_ipa} ({sz / 2**30:.1f} GB)' if sz >= 2**30 else f'done: {out_ipa} ({sz / 2**20:.1f} MB)')


if __name__ == '__main__':
    main()
