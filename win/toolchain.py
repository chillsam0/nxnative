# Windows toolchain locator for the nxnative Windows port.
# Every Apple tool the upstream pipeline calls (xcrun metal / metallib / clang, xcodebuild, sips, ...) is mapped to a Windows equivalent here:
#   Metal compiler      Apple's "Metal Developer Tools for Windows" (metal.exe / metallib.exe, separate ios and macos toolchains)
#   C / ObjC / asm      LLVM for Windows (clang.exe + ld64.lld.exe), targeting arm64-apple-ios with an iPhoneOS SDK taken from Xcode.xip (win/sdk/extract_xip.py)
#   shader translator   the committed .NET DLLs in dm/gfx/tools/dmsh_xlate_bin, run with `dotnet dmsh_xlate.dll` (the Mach-O apphost next to them cannot run here)
# On Linux the same toolchain runs with native builds of LLVM, .NET, spirv-cross and zstd; only the Metal Developer Tools for Windows stay Windows programs, run under Wine (cmd()).
# Paths come from environment variables first, then win/toolchain.json (see win/toolchain.example.json), then well-known install locations.
import glob, json, os, plistlib, shutil, sys
from pathlib import Path

WIN = Path(__file__).resolve().parent
REPO = WIN.parent
CONFIG = WIN / 'toolchain.json'
WINDOWS = os.name == 'nt'
EXE = '.exe' if WINDOWS else ''   # the file name suffix of the native tools (clang, ld64.lld, spirv-cross, ...)

# Deployment targets: the iOS one matches dm/ios/project.yml (Metal 4 needs iOS 26); shaders keep ios_metal.py's -mios-version-min=18.0
IOS_DEPLOYMENT = '26.0'
METAL_MACOS_TARGET = '15.0'   # the Mac shader libraries only feed the Mac-side reflection checks; Xcode's default would be the SDK version


_CFG_CACHE = (None, None, None, {})
_TOOL_CACHE = {}
_SDK_CACHE = {}
_VULKAN_CACHE = None


def _cfg():
    global _CFG_CACHE
    try:
        st = CONFIG.stat()
        key = (str(CONFIG), st.st_mtime_ns, st.st_size)
        if _CFG_CACHE[:3] == key: return _CFG_CACHE[3]
        data = json.loads(CONFIG.read_text(encoding='utf-8'))
        _CFG_CACHE = (*key, data)
        return data
    except FileNotFoundError:
        _CFG_CACHE = (str(CONFIG), None, None, {})
        return {}
    except ValueError as e: sys.exit(f'[RED] {CONFIG}: {e}')


def setting(key, default=None):
    """NXW_<KEY> in the environment, else <key> in win/toolchain.json, else default"""
    v = os.environ.get('NXW_' + key.upper())
    if v: return v
    return _cfg().get(key, default)


if not WINDOWS:
    os.environ.setdefault('WINEDEBUG', '-all')   # Wine's own fixme / err lines would fill the shader build's logs
    if setting('wineprefix'): os.environ.setdefault('WINEPREFIX', os.path.expanduser(setting('wineprefix')))   # a prefix of its own keeps the Metal compiler's module cache apart


def wine():
    """The wine command that runs the Windows Metal tools off Windows: NXW_WINE / "wine" in win/toolchain.json, else wine on PATH"""
    return setting('wine') or shutil.which('wine')


def cmd(tool):
    """The argv prefix that runs a tool: a Windows program (.exe) goes through Wine off Windows, as ['wine', tool]; anything else runs as it is"""
    if not WINDOWS and Path(tool).suffix.lower() == '.exe': return [wine() or 'wine', str(tool)]
    return [str(tool)]


def _first(paths):
    for p in paths:
        if p and Path(p).exists(): return Path(p)
    return None


def metal_tools_root():
    """The Metal Developer Tools for Windows install folder (holds ios/ and macos/ toolchains)"""
    cfg = setting('metal_tools')
    if cfg and Path(cfg).exists(): return Path(cfg)
    key = ('metal_root', cfg or '')
    if key in _TOOL_CACHE: return _TOOL_CACHE[key]
    cands = []
    for base in (os.environ.get('ProgramFiles', r'C:\Program Files'), os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')):
        cands += sorted(glob.glob(os.path.join(base, 'Metal Developer Tools*')), reverse=True)
    res = _first(cands)
    if res is not None: _TOOL_CACHE[key] = res
    return res


def metal_tool(sdk, name):
    """metal.exe / metallib.exe of the iOS (sdk iphoneos) or macOS (sdk macosx) toolchain"""
    root = metal_tools_root()
    if not root: return None
    sub = 'ios' if sdk.startswith('iphone') else 'macos'
    ck = ('metal_tool', str(root), sub, name)
    cached = _TOOL_CACHE.get(ck)
    if cached is not None and cached.exists(): return cached
    # 4.x shipped one toolchain per OS (ios/, macos/); 5.x and 6.x ship one for every target in metal/<ver>/bin/
    # with 42 KB dispatcher shims in bin/ that drop quotes around arguments containing spaces when forwarding them.
    # Prefer the inner toolchain binary directly: it handles paths with spaces and avoids an extra process per compile.
    def ver_key(p):
        return [(0, int(x)) if x.isdigit() else (1, x.lower()) for x in Path(p).parts]
    has_sub = (root / sub).is_dir()
    pats = []
    if has_sub:
        pats += [f'{sub}/metal/*/bin/{name}.exe', f'{sub}/bin/{name}.exe']
    pats += [f'metal/*/bin/{name}.exe', f'bin/{name}.exe']
    if has_sub:
        pats.append(f'{sub}/**/bin/{name}.exe')
    pats.append(f'**/{sub}/**/{name}.exe')
    for pat in pats:
        hits = sorted(glob.glob(str(root / pat), recursive='**' in pat), key=ver_key, reverse=True)
        if hits:
            res = Path(hits[0])
            _TOOL_CACHE[ck] = res
            return res
    return None


def llvm_bin():
    cfg = setting('llvm')
    ck = ('llvm_bin', cfg or '')
    if ck in _TOOL_CACHE: return _TOOL_CACHE[ck]
    cands = [cfg]
    for base in (os.environ.get('ProgramFiles', r'C:\Program Files'),):
        cands.append(os.path.join(base, 'LLVM'))
    root = _first(cands)
    if root and (root / 'bin').is_dir():
        res = root / 'bin'
        _TOOL_CACHE[ck] = res
        return res
    c = shutil.which('clang')
    res = Path(c).parent if c else None
    if res is not None: _TOOL_CACHE[ck] = res
    return res


def llvm_tool(name):
    b = llvm_bin()
    if b and (b / f'{name}{EXE}').exists(): return b / f'{name}{EXE}'
    w = shutil.which(name)
    return Path(w) if w else None


def ios_sdk():
    """The iPhoneOS SDK folder (iPhoneOS<ver>.sdk, from Xcode.xip via win/sdk/extract_xip.py)"""
    cfg = setting('ios_sdk')
    if cfg and Path(cfg).exists(): return Path(cfg)
    ck = ('ios_sdk', cfg or '')
    cached = _TOOL_CACHE.get(ck)
    if cached is not None and cached.exists(): return cached
    out_dir = WIN / 'sdk' / 'out'
    # Check shallow depth first to avoid traversing thousands of directories inside iPhoneOS.sdk/
    hits = sorted(glob.glob(str(out_dir / 'iPhoneOS*.sdk')), reverse=True)
    if not hits:
        hits = sorted(glob.glob(str(out_dir / '*' / 'iPhoneOS*.sdk')), reverse=True)
    if not hits:
        hits = sorted(glob.glob(str(out_dir / '**' / 'iPhoneOS*.sdk'), recursive=True), reverse=True)
    res = _first(hits)
    if res is not None: _TOOL_CACHE[ck] = res
    return res


def sdk_settings(sdk):
    """(version, build version) of an SDK folder, from SDKSettings.json / SDKSettings.plist and System/Library/CoreServices/SystemVersion.plist"""
    sdk = Path(sdk)
    js = sdk / 'SDKSettings.json'
    sv = sdk / 'System/Library/CoreServices/SystemVersion.plist'
    try: jmt = js.stat().st_mtime_ns
    except OSError: jmt = None
    try: smt = sv.stat().st_mtime_ns
    except OSError: smt = None
    ck = (str(sdk), jmt, smt)
    if ck in _SDK_CACHE: return _SDK_CACHE[ck]
    ver = build = ''
    if jmt is not None:
        try: ver = json.loads(js.read_text(encoding='utf-8')).get('Version', '')
        except ValueError: pass
    pl = sdk / 'SDKSettings.plist'
    if not ver and pl.exists():
        with open(pl, 'rb') as f: ver = plistlib.load(f).get('Version', '')
    if smt is not None:
        with open(sv, 'rb') as f: build = plistlib.load(f).get('ProductBuildVersion', '')
    _SDK_CACHE[ck] = (ver, build)
    return ver, build


def dotnet():
    w = shutil.which('dotnet') or (None if WINDOWS else _first([Path.home() / '.dotnet/dotnet']))   # dotnet-install.sh puts it in ~/.dotnet, which upstream's TOOL_PATHS also searches
    return Path(w) if w else None


def xlate_exe():
    """Native Windows/Linux build of dmsh_xlate (built from dm/gfx/tools/dmsh_xlate with dotnet build -p:PublishAot=false)"""
    p = WIN / 'build/tools/dmsh_xlate' / f'dmsh_xlate{EXE}'
    if p.exists(): return p
    dll = REPO / 'dm/gfx/tools/dmsh_xlate_bin/dmsh_xlate.dll'
    return dll if dll.exists() else p


def xlate_dll():
    return xlate_exe()


def nx_extract_exe():
    """Native Windows/Linux build of nx_extract (built from dm/tools/nx_extract with dotnet build -p:PublishAot=false)"""
    return WIN / 'build/tools/nx_extract' / f'nx_extract{EXE}'


def _vulkan_bins():
    global _VULKAN_CACHE
    if _VULKAN_CACHE is not None: return _VULKAN_CACHE
    cands = []
    if os.environ.get('VULKAN_SDK'): cands.append(Path(os.environ['VULKAN_SDK']) / 'Bin')
    if WINDOWS:
        cands += [Path(p) for p in sorted(glob.glob(r'C:\VulkanSDK\*\Bin'), reverse=True)]
    _VULKAN_CACHE = [d for d in cands if d.is_dir()]
    return _VULKAN_CACHE


def tool_on_path(name):
    """A native build of a cross-platform tool (spirv-cross, glslang, glslangValidator, zstd): win/toolchain.json, VulkanSDK, or PATH"""
    d = setting(name.replace('-', '_') + '_dir')
    if d:
        p = Path(d) / f'{name}{EXE}'
        if p.exists(): return p
    w = shutil.which(name)
    if w: return Path(w)
    if name in ('spirv-cross', 'glslang', 'glslangValidator'):
        for vd in _vulkan_bins():
            p = vd / f'{name}{EXE}'
            if p.exists(): return p
    return None


def letter_font():
    """The letters of the button-icon font (make_ext_font.py; upstream: macOS's Arial Rounded Bold): LETTER_FONT, toolchain.json letter_font, else Windows' Arial Rounded MT Bold or Arial Bold"""
    fonts = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Fonts'
    linux = ['/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf', '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf']   # Liberation Sans has Arial's metrics
    return _first([os.environ.get('LETTER_FONT'), setting('letter_font'), fonts / 'ARLRDBD.TTF', fonts / 'arialbd.ttf', fonts / 'arial.ttf'] + ([] if WINDOWS else linux))


def std_font():
    """The shared-font stand-in (standard.ttf). Upstream copies macOS's Arial Unicode; on Windows: STD_FONT, toolchain.json std_font, else a broad-coverage Windows font
    (on Linux DejaVu Sans, a TTF with broad coverage but no CJK: set STD_FONT for a game whose text needs it)"""
    windir = os.environ.get('WINDIR', r'C:\Windows')
    linux = ['/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', '/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf']
    return _first([os.environ.get('STD_FONT'), setting('std_font'), os.path.join(windir, 'Fonts', 'ARIALUNI.TTF'), os.path.join(windir, 'Fonts', 'arial.ttf')] + ([] if WINDOWS else linux))
