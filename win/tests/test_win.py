#!/usr/bin/env python3
# Unit tests of the Windows port's pure-Python parts: python win/tests/test_win.py
import lzma, os, plistlib, struct, subprocess, sys, tempfile, unittest, zipfile, zlib
from pathlib import Path

WIN = Path(__file__).resolve().parents[1]
REPO = WIN.parent
sys.path.insert(0, str(WIN))
sys.path.insert(0, str(WIN / 'sdk'))
import xcrun, build_app, extract_xip, toolchain


class Toolchain(unittest.TestCase):
    def test_metal_tool_prefers_inner_toolchain_over_wrapper_shim(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for rel in ('bin/metal.exe', 'metal/32022/bin/metal.exe', 'metal/32023/bin/metal.exe'):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b'')
            old = os.environ.get('NXW_METAL_TOOLS')
            os.environ['NXW_METAL_TOOLS'] = str(root)
            try:
                got = toolchain.metal_tool('iphoneos', 'metal')
            finally:
                if old is None: os.environ.pop('NXW_METAL_TOOLS', None)
                else: os.environ['NXW_METAL_TOOLS'] = old
            self.assertEqual(got, root / 'metal/32023/bin/metal.exe')


class Xcrun(unittest.TestCase):
    def test_ios_min_becomes_target(self):
        a = xcrun.metal_args('iphoneos', ['-c', '-mios-version-min=18.0', '-fmetal-math-mode=relaxed', 'x.metal', '-o', 'x.air'])
        i = a.index('-target')
        self.assertEqual(a[i + 1], 'air64-apple-ios18.0')
        self.assertNotIn('-mios-version-min=18.0', a)

    def test_macos_gets_default_target(self):
        a = xcrun.metal_args('macosx', ['-c', '-fpreserve-invariance', 'x.metal', '-o', 'x.air'])
        self.assertEqual(a[0], '-target')
        self.assertTrue(a[1].startswith('air64-apple-macos'))

    def test_version_query_untouched(self):
        self.assertEqual(xcrun.metal_args('iphoneos', ['--version']), ['--version'])


class Shim(unittest.TestCase):
    def run_mapped(self, code):
        env = dict(os.environ, PYTHONPATH=str(WIN / 'pyshim'), NXW_SHIM_TRACE='1')
        return subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env)

    @unittest.skipUnless(os.name == 'nt', 'the shim is active on Windows only')
    def test_which_python3_and_cdll(self):
        r = self.run_mapped(
            'import subprocess, ctypes\n'
            'p = subprocess.run(["which", "python"], capture_output=True, text=True); print("which", p.returncode, bool(p.stdout.strip()))\n'
            'p = subprocess.run(["python3", "-c", "print(42)"], capture_output=True, text=True); print("py3", p.stdout.strip())\n'
            'print("clone", getattr(ctypes.CDLL(None), "clonefile", None))'
        )
        self.assertIn('which 0 True', r.stdout, r.stderr)
        self.assertIn('py3 42', r.stdout)
        self.assertIn('clone None', r.stdout)

    @unittest.skipUnless(os.name == 'nt', 'the shim is active on Windows only')
    def test_xlate_and_build_ipa_mapping(self):
        r = self.run_mapped(
            'import sitecustomize, subprocess\n'
            'try: subprocess.run(["C:/r/dm/gfx/tools/dmsh_xlate_bin/dmsh_xlate", "--source-sha"], capture_output=True)\nexcept OSError: pass\n'
            'try: subprocess.run(["bash", "C:/r/dm/ios/tools/build_ipa.sh", "out.ipa"], capture_output=True)\nexcept OSError: pass\n'
        )
        self.assertIn("dmsh_xlate.exe', '--source-sha']", r.stderr)
        self.assertIn("build_app.py', 'out.ipa']", r.stderr)


class HostSources(unittest.TestCase):
    def test_matches_makefile(self):
        items, incs = build_app.host_sources(Path('gen/x'), Path('gen/msl'))
        files = [f for f, _, _ in items]
        names = {f.name for f in files}
        self.assertIn('main.c', names)
        self.assertIn('entry.S', names)
        self.assertIn('save_sync.c', names)
        self.assertIn('save_sync_apple.m', names)
        self.assertNotIn('front_mac.m', names)
        self.assertNotIn('audio_input_mac.m', names)
        self.assertTrue(any(f.parent.name == 'nvn' for f in files))
        self.assertTrue(any('libvpx' in str(f) for f in files))
        self.assertTrue(any('dav1d' in str(f) for f in files))
        self.assertTrue(all(f.exists() for f in files))
        self.assertEqual(incs[0], (REPO / 'dm/gfx/nvn/include').resolve())


class Plist(unittest.TestCase):
    def test_keys(self):
        p = build_app.info_plist('org.nxnative.x', 'Game', '1.2.1', 'public.app-category.games', False, 'en-US', '27.3', '24C5049b', True)
        self.assertEqual(p['CFBundleExecutable'], 'DmIOS')
        self.assertEqual(p['MinimumOSVersion'], '26.0')
        self.assertEqual(p['UIApplicationSceneManifest']['UISceneConfigurations']['UIWindowSceneSessionRoleApplication'][0]['UISceneDelegateClassName'], 'SceneDelegate')
        self.assertEqual(p['UIApplicationSceneManifest']['UISceneConfigurations']['UIWindowSceneSessionRoleExternalDisplayNonInteractive'][0]['UISceneDelegateClassName'], 'DmTVSceneDelegate')
        plistlib.dumps(p, fmt=plistlib.FMT_BINARY)


def odc(name, mode, data=b'', ino=1):
    n = name.encode() + b'\0'
    h = b'070707' + b'%06o' % 0 + b'%06o' % ino + b'%06o' % mode + b'%06o' % 0 * 2 + b'%06o' % 1 + b'%06o' % 0 + b'%011o' % 0 + b'%06o' % len(n) + b'%011o' % len(data)
    return h + n + data


class Xip(unittest.TestCase):
    def test_extracts_only_the_sdk(self):
        sdk = './Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/'
        cpio = (odc('./Xcode.app/Contents/Info.plist', 0o100644, b'skip me') + odc(sdk + 'iPhoneOS.sdk', 0o040755) +
                odc(sdk + 'iPhoneOS.sdk/SDKSettings.json', 0o100644, b'{"Version": "27.3"}', ino=7) +
                odc(sdk + 'iPhoneOS.sdk/usr/lib/libz.tbd', 0o120755, b'libz.1.tbd') + odc(sdk + 'iPhoneOS.sdk/usr/lib/libz.1.tbd', 0o100644, b'tbd', ino=8) +
                odc(sdk + 'iPhoneOS.sdk/usr/include/canary.h', 0o100644, b'NULLcanary' + b'\0' * 6, ino=9) +
                odc('./Xcode.app/Contents/Developer/Platforms/MacOSX.platform/x/canary.h', 0o100644, b'#define REAL 1\n\0', ino=9) +
                odc(sdk + 'iPhoneOS.sdk/F.framework/Versions/Current', 0o120755, b'A') + odc(sdk + 'iPhoneOS.sdk/F.framework/Headers', 0o120755, b'Versions/Current/Headers') +
                odc(sdk + 'iPhoneOS.sdk/F.framework/Versions/A/Headers/f.h', 0o100644, b'int f;', ino=10) +
                odc(sdk + 'iPhoneOS27.3.sdk', 0o120755, b'iPhoneOS.sdk') + odc('TRAILER!!!', 0))
        half = len(cpio) // 2
        body = b'pbzx' + struct.pack('>Q', 1 << 24)
        for part in (cpio[:half], cpio[half:]):
            c = lzma.compress(part, format=lzma.FORMAT_XZ)
            body += struct.pack('>QQ', 1 << 24, len(c)) + c
        toc = (f'<?xml version="1.0"?><xar><toc><file id="1"><name>Content</name><data><offset>0</offset><length>{len(body)}</length>'
               '<encoding style="application/octet-stream"/></data></file></toc></xar>').encode()
        tc_z = zlib.compress(toc)
        xip = b'xar!' + struct.pack('>HHQQI', 28, 1, len(tc_z), len(toc), 0) + tc_z + body
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'x.xip'; p.write_bytes(xip); out = Path(d) / 'out'
            sys.argv = ['extract_xip.py', str(p), str(out)]
            extract_xip.main()
            self.assertEqual((out / 'iPhoneOS.sdk/SDKSettings.json').read_bytes(), b'{"Version": "27.3"}')
            self.assertEqual((out / 'iPhoneOS.sdk/usr/lib/libz.tbd').read_bytes(), b'tbd')
            self.assertFalse((out / 'Info.plist').exists())
            self.assertFalse((out / 'iPhoneOS27.3.sdk').exists())
            self.assertEqual((out / 'iPhoneOS.sdk/usr/include/canary.h').read_bytes(), b'#define REAL 1\n\0')
            self.assertEqual((out / 'iPhoneOS.sdk/F.framework/Headers/f.h').read_bytes(), b'int f;')


class PackIpa(unittest.TestCase):
    def test_exec_bit_on_windows(self):
        with tempfile.TemporaryDirectory() as d:
            app = Path(d) / 'DmIOS.app'; app.mkdir()
            (app / 'DmIOS').write_bytes(b'\xcf\xfa\xed\xfe')
            (app / 'Info.plist').write_bytes(b'x')
            ipa = Path(d) / 'a.ipa'
            subprocess.run([sys.executable, str(REPO / 'dm/ios/tools/pack_ipa.py'), str(ipa), '--exec', 'Payload/DmIOS.app/DmIOS', f'Payload/DmIOS.app={app}'], check=True, capture_output=True)
            with zipfile.ZipFile(ipa) as z:
                modes = {i.filename: i.external_attr >> 16 for i in z.infolist()}
            self.assertEqual(modes['Payload/DmIOS.app/DmIOS'] & 0o777, 0o755)
            self.assertEqual(modes['Payload/DmIOS.app/Info.plist'] & 0o777, 0o644 if os.name == 'nt' else modes['Payload/DmIOS.app/Info.plist'] & 0o777)

    def test_repeat_pack_replaces_existing_ipa_and_idx(self):
        with tempfile.TemporaryDirectory() as d:
            app = Path(d) / 'DmIOS.app'; app.mkdir()
            (app / 'DmIOS').write_bytes(b'\xcf\xfa\xed\xfe')
            (app / 'Info.plist').write_bytes(b'v1')
            ipa = Path(d) / 'a.ipa'
            cmd = [sys.executable, str(REPO / 'dm/ios/tools/pack_ipa.py'), str(ipa), '--exec', 'Payload/DmIOS.app/DmIOS', f'Payload/DmIOS.app={app}']
            subprocess.run(cmd, check=True, capture_output=True)
            self.assertTrue((Path(d) / 'a.ipa.idx').is_file())
            for env, content in ((None, b'v2-plain'), (dict(os.environ, PYTHONPATH=str(WIN / 'pyshim')), b'v3-shimmed')):
                (app / 'Info.plist').write_bytes(content)
                r = subprocess.run(cmd, capture_output=True, text=True, env=env)
                self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
                with zipfile.ZipFile(ipa) as z:
                    self.assertEqual(z.read('Payload/DmIOS.app/Info.plist'), content)


class ProbeMetalTT(unittest.TestCase):
    def test_probe_reports_unsupported_target_and_accepts_supported(self):
        orig_tool = build_app.tc.metal_tool
        orig_run = build_app.subprocess.run
        build_app.tc.metal_tool = lambda sdk, name: Path('metal-tt.exe')
        def fake_run(args, **kw):
            ver = args[args.index('-ios-version-min') + 1]
            if ver == '27.0':
                return subprocess.CompletedProcess(args, 1, '', "metal-tt.exe: Architectures not supported for deployment target 'iOS 27.0': 'applegpu_g18p'\n")
            return subprocess.CompletedProcess(args, 0, '', '')
        build_app.subprocess.run = fake_run
        try:
            self.assertIn("iOS 27.0", build_app.probe_metal_tt('g18p', '27.0'))
            self.assertIsNone(build_app.probe_metal_tt('g18p', '26.0'))
        finally:
            build_app.tc.metal_tool = orig_tool
            build_app.subprocess.run = orig_run


class ProcGroupWin(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows proc_group stop_all guard')
    def test_stop_all_on_windows(self):
        sys.path.insert(0, str(REPO / 'dm/tools'))
        import proc_group
        g = proc_group.Group([sys.executable, '-c', 'import time; time.sleep(30)'], grace=1.0)
        try:
            proc_group.stop_all([g])
            self.assertTrue(g.done)
            self.assertIsNotNone(g.p.poll())
        finally:
            if g.p.poll() is None: g.p.kill(); g.p.wait()


class RomfsPosix(unittest.TestCase):
    def test_romfs_os_uses_posix_separators(self):
        sys.path.insert(0, str(REPO / 'dm/tools'))
        import romfs
        with tempfile.TemporaryDirectory() as d:
            sub = Path(d) / 'Effect'
            sub.mkdir()
            f = sub / 'AncientBall.sesetlist'
            f.write_bytes(b'x')
            (Path(d) / 'Effect0').mkdir()
            (Path(d) / 'Effect0' / 'Other.bin').write_bytes(b'y')
            walked = sorted((romfs.os.path.join(dp, fn), romfs.os.path.relpath(romfs.os.path.join(dp, fn), d))
                            for dp, _, fs in romfs.os.walk(d) for fn in fs)
            self.assertEqual([r for _, r in walked], ['Effect/AncientBall.sesetlist', 'Effect0/Other.bin'])
            self.assertTrue(all('\\' not in p and '\\' not in r for p, r in walked))
            self.assertEqual(romfs.os.sep, '/')
            self.assertEqual(romfs.os.path.normpath('../../../Game/Shaders/Test.uexp'), '../../../Game/Shaders/Test.uexp')
            self.assertEqual(romfs.os.path.join(romfs.os.path.dirname('a/b/c'), 'd'), 'a/b/d')


class LinkFilelist(unittest.TestCase):
    def test_link_uses_filelist_for_many_objects(self):
        seen = {}
        orig_run = build_app.subprocess.run
        orig_rt = build_app.compat_rt_needed
        def fake_run(args, **kw):
            seen['args'] = list(args)
            i = args.index('-filelist')
            seen['filelist'] = Path(args[i + 2]).read_text(encoding='utf-8').splitlines()
            return subprocess.CompletedProcess(args, 0, '', '')
        build_app.subprocess.run = fake_run
        build_app.compat_rt_needed = lambda _: None
        try:
            objs = [Path(f'C:/Users/Test/Very Long Game Folder Name/build/obj/file_{i:03d}.o') for i in range(300)]
            build_app.link(Path('clang'), Path('sdk'), objs, ['Foundation', 'Metal'], ['-Wl,-sectcreate,a,b,c'], Path('DmIOS'))
        finally:
            build_app.subprocess.run = orig_run
            build_app.compat_rt_needed = orig_rt
        self.assertEqual(seen['filelist'], [str(o) for o in objs])
        self.assertLess(sum(len(a) + 1 for a in seen['args']), 4096)


class BuildAppUpstreamMirrors(unittest.TestCase):
    def test_info_plist_includes_bluetooth_usage_description(self):
        pl = build_app.info_plist(
            'org.nxnative.test', 'Test', '1.0', 'public.app-category.games',
            False, 'en-US', '26.0', '23A', False,
        )
        self.assertIn('NSBluetoothAlwaysUsageDescription', pl)
        self.assertTrue(pl['NSBluetoothAlwaysUsageDescription'])

    def test_copy_program_tables_prefers_gz_manifest_and_allows_missing_vk_shader_map(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            gd = root / 'profile'; gd.mkdir()
            patched = root / 'patched'; patched.mkdir()
            (patched / 'main.fixups.tsv').write_text('', encoding='utf-8')
            (patched / 'main.gates.tsv').write_text('', encoding='utf-8')
            (patched / 'main.cuts.tsv').write_text('', encoding='utf-8')
            (patched / 'main.obs.tsv').write_text('', encoding='utf-8')
            (gd / 'pso_manifest.tsv').write_text('old', encoding='utf-8')
            (gd / 'pso_manifest.tsv.gz').write_bytes(b'\x1f\x8bnew')
            vnacp = root / 'control.nacp'; vnacp.write_bytes(b'nacp')
            td = root / 'out'
            prof = type('Prof', (), {'dir': gd})()
            seen = {}
            orig_py = build_app.py
            def fake_py(*args, **kw):
                seen['py_args'] = args
                return 'ok'
            build_app.py = fake_py
            try:
                build_app.copy_program_tables('0100', prof, patched, vnacp, 'vulkan', td, {}, extra_patched=[root / 'p1'])
            finally:
                build_app.py = orig_py
            self.assertTrue((td / 'pso_manifest.tsv.gz').is_file())
            self.assertFalse((td / 'pso_manifest.tsv').exists())
            self.assertFalse((td / 'shader_map.tsv').exists())
            self.assertIn(root / 'p1', seen['py_args'])

    def test_region_skip_accepts_mac_only_kwarg(self):
        import ast
        src = (WIN / 'build_ipa_windows.py').read_text(encoding='utf-8')
        tree = ast.parse(src)
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'region_skip')
        arg_names = [a.arg for a in fn.args.args]
        self.assertIn('mac_only', arg_names)


class DerivedProfileSymlink(unittest.TestCase):
    """A shader-only derived profile links the profile's patches.py (scripts/build_ipa_from_nsp.py derive_profile). Windows without Developer Mode refuses the link
    (WinError 1314), which stopped Breath of the Wild's build after the rewrite; the file is left out there instead, never copied (a copy claims the same builds twice)"""
    CHILD = r'''
import importlib.util, sys, tempfile
from pathlib import Path
repo = Path(sys.argv[1]); sys.path.insert(0, str(repo / 'dm/games')); import game
spec = importlib.util.spec_from_file_location('build_ipa_from_nsp', repo / 'scripts/build_ipa_from_nsp.py')
up = importlib.util.module_from_spec(spec); sys.modules['build_ipa_from_nsp'] = up; spec.loader.exec_module(up)
sys.path.insert(0, str(repo / 'dm/tools')); import nacp, profile_guess; up.nacp, up.pg = nacp, profile_guess   # main() imports these before any step
def refuse(self, target, target_is_directory=False): raise OSError(1314, 'A required privilege is not held by the client')
Path.symlink_to = refuse
with tempfile.TemporaryDirectory() as d:
    root = Path(d); src = root / 'repo' / '0100000000AB0000'; src.mkdir(parents=True)
    (src / 'game.tsv').write_text('title_id\t0100000000AB0000\nname\tTest\nmodules\tmain\n', encoding='utf-8')
    (src / 'patches.py').write_text('CUTS = {}\n', encoding='utf-8'); (src / 'README.md').write_text('note\n', encoding='utf-8')
    ver = root / 'v0'; ver.mkdir(); out = root / 'work' / 'profile' / '0100000000AB0000'
    up.derive_profile(game.Game(src), out, 'v0', ver, ['main'], shader_only=True)
    print('files', sorted(p.name for p in out.iterdir()))
'''

    @unittest.skipUnless(os.name == 'nt', 'symlink privilege fallback is Windows-only')
    def test_shader_only_profile_without_symlink_privilege(self):
        env = dict(os.environ, PYTHONPATH=str(WIN / 'pyshim'), PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
        r = subprocess.run([sys.executable, '-c', self.CHILD, str(REPO)], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertIn("files ['README.md', 'game.tsv']", r.stdout, r.stderr[-2000:])

if __name__ == '__main__':
    unittest.main(verbosity=2)
