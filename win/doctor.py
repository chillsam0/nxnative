#!/usr/bin/env python3
# Checks the Windows toolchain the nxnative Windows port needs and says how to get what is missing. Exit code 0 = everything a build needs is there.
# Usage: win/doctor.py [--json]
import concurrent.futures as cf, importlib, importlib.util, json, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import toolchain as tc


def run(cmd):
    try: r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e: return 1, str(e)
    return r.returncode, ((r.stdout or '') + (r.stderr or '')).strip()


def checks():
    out = []
    def add(name, ok, detail, how='', required=True): out.append({'name': name, 'ok': bool(ok), 'detail': detail, 'how': how, 'required': required})

    if tc.WINDOWS: add('Windows', True, sys.platform)
    else: add('Linux with Wine (runs the Windows Metal compiler)', tc.wine(), tc.wine() or 'wine not found', 'install wine (apt install wine64), or set "wine" in win/toolchain.json')
    add('Python 3.12+', sys.version_info >= (3, 12), sys.version.split()[0], 'https://www.python.org/downloads/')
    for m, pip, req, note in (
        ('lz4.block', 'lz4', True, ''),
        ('capstone', 'capstone', True, ''),
        ('fontTools', 'fonttools', True, ''),
        ('zbic', 'zbic', True, ''),
        ('PIL', 'pillow', False, 'app icon resizing'),
        ('unicorn', 'unicorn', False, 'ARM64 Oodle/LZ5/GLSLC emulation (Unreal, Trinity, Bayonetta 3, etc.)'),
    ):
        ok = _spec_ok(m)
        how = f'python -m pip install {pip}' + (f' ({note})' if note else '')
        add(f'python module {m}', ok, '', how, required=req)
    zs = any(_spec_ok(m) for m in ('compression.zstd', 'backports.zstd'))
    add('python zstd (compression.zstd / backports.zstd)', zs, '', 'python -m pip install backports.zstd (Python before 3.14)')

    dn = tc.dotnet()
    clang = tc.llvm_tool('clang')
    m_ios, ml_ios = tc.metal_tool('iphoneos', 'metal'), tc.metal_tool('iphoneos', 'metallib')
    m_mac, ml_mac = tc.metal_tool('macosx', 'metal'), tc.metal_tool('macosx', 'metallib')

    # Run independent external version probes concurrently
    futs = {}
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        if dn: futs['dotnet'] = ex.submit(run, [dn, '--list-sdks'])
        if clang: futs['clang'] = ex.submit(run, [clang, '--version'])
        if m_ios: futs['iphoneos'] = ex.submit(run, tc.cmd(m_ios) + ['--version'])
        if m_mac:
            if m_mac == m_ios: futs['macosx'] = futs['iphoneos']
            else: futs['macosx'] = ex.submit(run, tc.cmd(m_mac) + ['--version'])
        rc_dn, txt_dn = futs['dotnet'].result() if 'dotnet' in futs else (1, 'dotnet not found')
        rc_cl, txt_cl = futs['clang'].result() if 'clang' in futs else (1, '')
        rc_ios, txt_ios = futs['iphoneos'].result() if 'iphoneos' in futs else (1, '')
        rc_mac, txt_mac = futs['macosx'].result() if 'macosx' in futs else (1, '')

    add('.NET SDK 10', dn and any(l.startswith('10.') for l in txt_dn.splitlines()), txt_dn.splitlines()[-1] if txt_dn else '', 'https://dotnet.microsoft.com/download/dotnet/10.0 (SDK, x64)')
    xl = tc.xlate_exe()
    add('shader translator (dmsh_xlate)', xl.exists(), str(xl), 'dotnet build dm/gfx/tools/dmsh_xlate -c Release -p:PublishAot=false -o win/build/tools/dmsh_xlate')
    nx = tc.nx_extract_exe()
    add('package extractor (nx_extract)', nx.exists(), str(nx), 'dotnet build dm/tools/nx_extract -c Release -p:PublishAot=false -o win/build/tools/nx_extract')

    add('LLVM clang (20+)', clang and rc_cl == 0, (txt_cl.splitlines() or [''])[0], 'https://github.com/llvm/llvm-project/releases (LLVM-*-win64.exe), or set "llvm" in win/toolchain.json')
    lld = tc.llvm_tool('ld64.lld')
    add('ld64.lld (LLVM Mach-O linker)', lld, str(lld or ''), 'ships with LLVM for Windows (bin/ld64.lld.exe)')

    sdk = tc.ios_sdk()
    ver, build = tc.sdk_settings(sdk) if sdk else ('', '')
    add('iPhoneOS SDK 26+', sdk and ver.split('.')[0].isdigit() and int(ver.split('.')[0]) >= 26, f'{sdk} {ver} {build}' if sdk else 'not found',
        'python win/sdk/extract_xip.py <Xcode_26.xip> (Xcode from developer.apple.com/download, free Apple ID), or copy iPhoneOS.sdk from a Mac; then set "ios_sdk"')

    for sdkname, m, ml, rc, txt in (('iphoneos', m_ios, ml_ios, rc_ios, txt_ios), ('macosx', m_mac, ml_mac, rc_mac, txt_mac)):
        add(f'Metal compiler ({sdkname})', m and ml and rc == 0, (txt.splitlines() or [str(m or 'not found')])[0],
            'Metal Developer Tools for Windows: developer.apple.com/download/all/?q=metal%20developer%20tools%20for%20windows (Apple ID), or set "metal_tools"')

    for tool, how, req in (('spirv-cross', 'Vulkan SDK for Windows (vulkan.lunarg.com) or github.com/KhronosGroup/SPIRV-Cross releases; or set "spirv_cross_dir"', True),
                           ('zstd', 'github.com/facebook/zstd/releases (zstd-*-win64.zip); or set "zstd_dir"', True),
                           ('glslang', 'Vulkan SDK for Windows; only OpenGL games need it', False),
                           ('glslangValidator', 'Vulkan SDK for Windows; only OpenGL games need it', False)):
        p = tc.tool_on_path(tool)
        add(tool, p, str(p or 'not found'), how, required=req)
    f = tc.std_font()
    add('standard font (STD_FONT)', f, str(f or ''), 'any TTF with broad Unicode coverage; set STD_FONT or "std_font"')
    return out


def _spec_ok(m):
    try: return importlib.util.find_spec(m) is not None
    except (ImportError, ValueError): return False


def main():
    res = checks()
    if '--json' in sys.argv: print(json.dumps(res, indent=1)); return 0 if all(r['ok'] for r in res if r['required']) else 1
    for r in res:
        mark = 'ok ' if r['ok'] else ('MISSING' if r['required'] else 'missing (optional)')
        print(f'[{mark}] {r["name"]}: {r["detail"]}')
        if not r['ok'] and r['how']: print(f'         get it: {r["how"]}')
    bad = [r for r in res if r['required'] and not r['ok']]
    print(f'\n{len(bad)} required item(s) missing' if bad else '\neverything a build needs is there')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
