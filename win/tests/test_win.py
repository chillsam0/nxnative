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


class AesShim(unittest.TestCase):
    CHILD = r'''
import ctypes, sys
sys.path.insert(0, sys.argv[1])
import aes
# NIST FIPS 197 C.1 (AES-128 ECB)
assert aes.decrypt(bytes.fromhex('000102030405060708090a0b0c0d0e0f'), bytes.fromhex('69c4e0d86a7b0430d8cdb78070b4c55a')) == bytes.fromhex('00112233445566778899aabbccddeeff')
# NIST FIPS 197 C.3 (AES-256 ECB)
assert aes.decrypt(bytes.fromhex('000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f'), bytes.fromhex('8ea2b7ca516745bfeafc49904b496089')) == bytes.fromhex('00112233445566778899aabbccddeeff')
# NIST SP 800-38A F.2.1 (AES-128 CBC, 2 blocks)
iv = bytes.fromhex('000102030405060708090a0b0c0d0e0f')
ct = bytes.fromhex('7649abac8119b246cee98e9b12e9197d5086cb9b507219ee95db113a917678b2')
pt = bytes.fromhex('6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e51')
assert aes.decrypt(bytes.fromhex('2b7e151628aed2a6abf7158809cf4f3c'), ct, iv=iv) == pt
assert aes.decrypt(bytes.fromhex('000102030405060708090a0b0c0d0e0f'), b'') == b''
print('aes ok')
'''

    def test_aes_ecb_and_cbc_vectors(self):
        env = dict(os.environ, PYTHONPATH=str(WIN / 'pyshim'))
        if os.name != 'nt': env['NXW_LINUX'] = '1'
        r = subprocess.run([sys.executable, '-c', self.CHILD, str(REPO / 'dm/tools')], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn('aes ok', r.stdout)

    def test_cccrypt_posix_openssl_dispatch(self):
        code = r'''
import ctypes, os
cc = ctypes.CDLL('/usr/lib/libSystem.B.dylib').CCCrypt
calls = []
class FakeLib:
    EVP_aes_256_cbc = staticmethod(lambda: 0x1234)
    def EVP_CIPHER_CTX_new(self): return 0x5678
    def EVP_CIPHER_CTX_free(self, ctx): calls.append(('free', ctx))
    def EVP_CipherInit_ex(self, ctx, cipher, eng, key, iv, enc):
        calls.append(('init', cipher, len(key), len(iv), enc)); return 1
    def EVP_CIPHER_CTX_set_padding(self, ctx, pad):
        calls.append(('pad', pad)); return 1
    def EVP_CipherUpdate(self, ctx, out, outl, src, srclen):
        ctypes.memmove(out, b'P' * srclen, srclen); outl._obj.value = srclen; return 1
    def EVP_CipherFinal_ex(self, ctx, out, outl):
        outl._obj.value = 0; return 1
cc._load_libcrypto = lambda: FakeLib()
orig_name = os.name
try:
    os.name = 'posix'
    out, moved = ctypes.create_string_buffer(16), ctypes.c_size_t()
    rc = cc(1, 0, 0, b'K' * 32, 32, b'I' * 16, b'C' * 16, 16, out, 16, ctypes.byref(moved))
finally:
    os.name = orig_name
assert rc == 0 and moved.value == 16 and out.raw == b'P' * 16
assert ('init', 0x1234, 32, 16, 0) in calls and ('pad', 0) in calls and ('free', 0x5678) in calls
print('openssl ok')
'''
        env = dict(os.environ, PYTHONPATH=str(WIN / 'pyshim'))
        if os.name != 'nt': env['NXW_LINUX'] = '1'
        r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn('openssl ok', r.stdout)


class Mods(unittest.TestCase):
    def test_parse_ips_and_ips32(self):
        import mods
        ips = b'PATCH' + b'\x00\x01\x20' + b'\x00\x04' + b'\x1f\x20\x03\xd5' + b'\x00\x02\x00' + b'\x00\x00' + b'\x00\x03\xaa' + b'EOF'
        self.assertEqual(mods.parse_ips(ips), [(0x120, b'\x1f\x20\x03\xd5'), (0x200, b'\xaa\xaa\xaa')])
        ips32 = b'IPS32' + b'\x00\x01\x00\x04' + b'\x00\x02' + b'\xde\xad' + b'EEOF'
        self.assertEqual(mods.parse_ips(ips32), [(0x10004, b'\xde\xad')])
        with self.assertRaises(ValueError):
            mods.parse_ips(b'NOPE!')

    def test_parse_pchtxt(self):
        import mods
        text = '''
@nsobid-AABBCCDD11223344
@flag offset_shift 0x100
@enabled
00000010 1F2003D5 // nop
00000020 "hi"
@disabled
00000030 DEADBEEF
@stop
00000040 CAFEBABE
'''
        groups = mods.parse_pchtxt(text)
        self.assertEqual(groups, [('aabbccdd11223344', [(0x110, bytes.fromhex('1f2003d5')), (0x120, b'hi\0')])])

    def test_find_and_overlay_romfs(self):
        import mods
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            romfs = root / 'romfs'; (romfs / 'data').mkdir(parents=True)
            (romfs / 'data/a.bin').write_bytes(b'base-a')
            (romfs / 'data/b.bin').write_bytes(b'base-b')
            mroot = root / 'mods'
            (mroot / '01_mod/exefs').mkdir(parents=True)
            (mroot / '01_mod/exefs/aabb.ips').write_bytes(b'PATCHEOF')
            (mroot / '01_mod/romfs/data').mkdir(parents=True)
            (mroot / '01_mod/romfs/data/a.bin').write_bytes(b'mod1-a')
            (mroot / '02_mod/romfs/data').mkdir(parents=True)
            (mroot / '02_mod/romfs/data/a.bin').write_bytes(b'mod2-a')
            (mroot / '02_mod/romfs/data/c.bin').write_bytes(b'mod2-c')
            patches, rdirs = mods.find(mroot)
            self.assertEqual([p.name for p in patches], ['aabb.ips'])
            self.assertEqual(len(rdirs), 2)
            out = root / 'merged'
            logs = []
            mods.overlay_romfs(romfs, rdirs, out, log=logs.append)
            self.assertEqual((out / 'data/a.bin').read_bytes(), b'mod2-a')
            self.assertEqual((out / 'data/b.bin').read_bytes(), b'base-b')
            self.assertEqual((out / 'data/c.bin').read_bytes(), b'mod2-c')
            # Second call reuses the stamped folder
            logs.clear()
            mods.overlay_romfs(romfs, rdirs, out, log=logs.append)
            self.assertTrue(any('reusing' in m for m in logs))


class SdkAutoCuts(unittest.TestCase):
    def _synth_sdk(self, sym_name=b'_ZN2nn2os6detail20AddressRegionManagerC2Ev', include_align=True):
        img = bytearray(0x2000)
        # MOD0 header at 0x80, pointer at offset 4
        struct.pack_into('<I', img, 4, 0x80)
        struct.pack_into('<4si', img, 0x80, b'MOD0', 0x100 - 0x80)
        # Dynamic table at 0x100: DT_SYMTAB (6) -> 0x200, DT_STRTAB (5) -> 0x230, DT_NULL (0)
        struct.pack_into('<qQqQqQ', img, 0x100, 6, 0x200, 5, 0x230, 0, 0)
        # Strtab at 0x230: \0 + sym_name + \0
        img[0x231:0x231 + len(sym_name)] = sym_name
        # Symtab at 0x200: null sym (24 bytes), then sym #1 at 0x218 pointing to 0x400 (size 0x40)
        struct.pack_into('<IBBHQQ', img, 0x218, 1, 0, 0, 1, 0x400, 0x40)
        # Constructor at 0x400: two #0x3fe00000 loads (mov w8, #0x3fe00000; orr w9, wzr, #0x3fe00000)
        img[0x404:0x408] = bytes.fromhex('08fca752')
        img[0x410:0x414] = bytes.fromhex('e9230b32')
        if include_align:
            # AllocateAddressRegion snippet at 0x450:
            # mov w8, #0x2000000  (0x52a04008)
            # lsr x9, x0, #30     (0xd35efc09)
            # mov w10, #0x40000000 (0x52a8000a)
            struct.pack_into('<III', img, 0x450, 0x52a04008, 0xd35efc09, 0x52a8000a)
        return bytes(img)

    def test_finds_node_area_and_alignment_cuts(self):
        import sdk_auto_cuts
        cuts = sdk_auto_cuts.find(self._synth_sdk(), 0x1000, log=lambda _: None)
        self.assertEqual(len(cuts), 3)
        self.assertEqual((cuts[0][0], cuts[0][1], cuts[0][2]), (0x404, '08fca752', '087ca052'))
        self.assertEqual((cuts[1][0], cuts[1][1], cuts[1][2]), (0x410, 'e9230b32', '097ca052'))
        self.assertEqual((cuts[2][0], cuts[2][1], cuts[2][2]), (0x458, '0a00a852', '0a40a052'))

    def test_skips_when_symbol_missing(self):
        import sdk_auto_cuts
        cuts = sdk_auto_cuts.find(self._synth_sdk(sym_name=b'_ZN2nn2os5OtherEv'), 0x1000, log=lambda _: None)
        self.assertEqual(cuts, [])


class EmuHelpers(unittest.TestCase):
    def test_oodle_and_glslc_helpers(self):
        try:
            import oodle_emu, glslc_emu
        except ImportError as e:
            self.skipTest(f'unicorn not installed: {e}')
        self.assertEqual(oodle_emu.func_start([0x100, 0x200, 0x350], 0x240), 0x200)
        self.assertEqual(oodle_emu.func_next([0x100, 0x200, 0x350], 0x200, 0x500), 0x350)
        self.assertEqual(oodle_emu.func_next([0x100, 0x200, 0x350], 0x350, 0x500), 0x500)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            exefs = root / 'extract/v0/ExeFS'; exefs.mkdir(parents=True)
            (exefs / 'main').write_bytes(b'NSO0')
            patched = root / 'patched_v0'; patched.mkdir()
            self.assertEqual(oodle_emu.exefs_for(patched), exefs.resolve())
            self.assertIsNone(glslc_emu.glslc_module(exefs))
        self.assertEqual(glslc_emu.fnv(b''), 0xcbf29ce484222325)
        self.assertEqual(glslc_emu.fnv(b'foobar'), 0x85944171f73967e8)

if __name__ == '__main__':
    unittest.main(verbosity=2)
