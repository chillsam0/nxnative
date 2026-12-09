# Loaded by every Python the Windows driver starts (win/build_ipa_windows.py puts win/pyshim first on PYTHONPATH), including the child Pythons the pipeline spawns
# (patch_nso.py workers, dmsh_build.py through own_compilers.py, settings.py, ...). It leaves the upstream sources untouched and rewrites, at the subprocess boundary only,
# the commands that name macOS tools:
#   xcrun ...                          → python win/xcrun.py ...            (Metal Developer Tools for Windows, LLVM)
#   .../dmsh_xlate_bin/dmsh_xlate ...  → dotnet .../dmsh_xlate.dll ...      (the committed apphost is a Mach-O; the DLLs are the locked translator build)
#   which <tool>                       → shutil.which                       (dmsh_chain.py fingerprints spirv-cross through `which`)
#   bash .../dm/ios/tools/build_ipa.sh → python win/build_app.py            (the Xcode build, replaced by the LLVM build)
#   python3 ...                        → this Python
# It also makes ctypes.CDLL(None) (macOS's "the process itself", used to look up clonefile) return an empty library instead of raising, so the
# modules that probe for APFS clones import and fall back to plain copies.
import os, sys
# On Linux the driver sets NXW_LINUX: the same mappings hold there (no xcrun, no Xcode, a Mach-O translator apphost), with the Metal tools run under Wine (toolchain.cmd)
if (os.name == 'nt' or os.environ.get('NXW_LINUX')) and not os.environ.get('NXW_SHIM_OFF'):
    import ctypes, shutil, subprocess, types
    from pathlib import Path
    if os.name == 'nt' and 'fcntl' not in sys.modules:
        _fcntl = types.ModuleType('fcntl')
        _fcntl.LOCK_SH, _fcntl.LOCK_EX, _fcntl.LOCK_NB, _fcntl.LOCK_UN = 1, 2, 4, 8
        def _flock(fd, op):
            pass   # single-build local PC: cooperative flock no-op on Windows (msvcrt has no shared lock)
        _fcntl.flock = _flock
        sys.modules['fcntl'] = _fcntl

    # POSIX os.kill(pid, 0) checks whether pid is alive; on Windows signal 0 is CTRL_C_EVENT, which sends Ctrl-C!
    if os.name == 'nt':
        _orig_kill = os.kill
        def _win_kill(pid, sig):
            if sig == 0:
                if pid <= 0: raise ProcessLookupError(f'no such process {pid}')
                k32 = ctypes.windll.kernel32
                h = k32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
                if not h: raise ProcessLookupError(f'no such process {pid}')
                try:
                    code = ctypes.c_ulong()
                    if k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != 259:   # STILL_ACTIVE = 259
                        raise ProcessLookupError(f'process {pid} exited')
                finally:
                    k32.CloseHandle(h)
                return
            return _orig_kill(pid, sig)
        os.kill = _win_kill

    # POSIX os.pread / os.pwrite (dmsh_build.py & romfs.py read slices from an open fd across threads).
    # Use Win32 ReadFile with OVERLAPPED offset (1 syscall, kernel-synchronized, no Python lock or 3x lseek).
    if os.name == 'nt' and not hasattr(os, 'pread'):
        import msvcrt as _msvcrt, threading as _threading
        _k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        class _OVERLAPPED(ctypes.Structure):
            _fields_ = [('Internal', ctypes.c_size_t), ('InternalHigh', ctypes.c_size_t),
                        ('Offset', ctypes.c_uint32), ('OffsetHigh', ctypes.c_uint32), ('hEvent', ctypes.c_void_p)]
        _ReadFile = _k32.ReadFile
        _ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(_OVERLAPPED)]
        _ReadFile.restype = ctypes.c_int
        _pread_guard = _threading.Lock()
        _pread_locks = {}
        def _fd_lock(fd):
            with _pread_guard:
                lk = _pread_locks.get(fd)
                if lk is None:
                    lk = _threading.Lock()
                    _pread_locks[fd] = lk
                return lk
        def _win_pread(fd, count, offset):
            if count <= 0: return b''
            h = _msvcrt.get_osfhandle(fd)
            buf = (ctypes.c_char * count)()
            got = 0
            ov = _OVERLAPPED()
            nread = ctypes.c_uint32()
            while got < count:
                pos = offset + got
                ov.Offset = pos & 0xFFFFFFFF
                ov.OffsetHigh = (pos >> 32) & 0xFFFFFFFF
                ov.hEvent = None
                chunk = min(count - got, 0x7FFFFFFF)
                ok = _ReadFile(h, ctypes.byref(buf, got), chunk, ctypes.byref(nread), ctypes.byref(ov))
                if not ok:
                    err = ctypes.get_last_error()
                    if err == 38: break   # ERROR_HANDLE_EOF
                    # Fallback to lseek+read on unexpected error
                    with _fd_lock(fd):
                        old = os.lseek(fd, 0, os.SEEK_CUR)
                        try:
                            os.lseek(fd, offset, os.SEEK_SET)
                            chunks, left = [], count
                            while left > 0:
                                b = os.read(fd, left)
                                if not b: break
                                chunks.append(b); left -= len(b)
                            return b''.join(chunks)
                        finally:
                            os.lseek(fd, old, os.SEEK_SET)
                if nread.value == 0: break
                got += nread.value
            return buf.raw[:got]
        def _win_pwrite(fd, data, offset):
            with _fd_lock(fd):
                old = os.lseek(fd, 0, os.SEEK_CUR)
                try:
                    os.lseek(fd, offset, os.SEEK_SET)
                    return os.write(fd, data)
                finally:
                    os.lseek(fd, old, os.SEEK_SET)
        os.pread = _win_pread
        os.pwrite = _win_pwrite

    # POSIX os.open is always binary; on Windows os.open without O_BINARY defaults to text mode (truncates at 0x1A / strips \r)!
    if os.name == 'nt' and hasattr(os, 'O_BINARY'):
        _orig_os_open = os.open
        _o_text = getattr(os, 'O_TEXT', 0)
        def _win_os_open(path, flags, *a, **k):
            if not (flags & _o_text): flags |= os.O_BINARY
            return _orig_os_open(path, flags, *a, **k)
        os.open = _win_os_open
    _WIN = Path(__file__).resolve().parent.parent
    _XCRUN = str(_WIN / 'xcrun.py')
    _BUILD_APP = str(_WIN / 'build_app.py')

    # Text files written as on a Mac: Python on Windows turns '\n' into '\r\n' in text mode, and the host compares lines of the pipeline's tables as they are
    # (an iPad run refused a shader library because inputs.tsv's "game\t<id>\r" did not match, and took c1_full.tsv as stale). Every text-mode open that names no newline writes '\n'.
    import builtins, io
    _open = io.open
    def _lf_open(file, mode='r', buffering=-1, encoding=None, errors=None, newline=None, closefd=True, opener=None):
        if newline is None and 'b' not in mode and any(c in mode for c in 'wax+'): newline = '\n'
        return _open(file, mode, buffering, encoding, errors, newline, closefd, opener)
    io.open = builtins.open = _lf_open

    # os.replace as on a Mac: Windows refuses to replace a file another thread has open, which POSIX rename allows. The shader build's content-addressed caches
    # (dmsh_mtlcache.py) have threads finish the same entry at once; a replace that keeps failing onto an existing file of the same size is that race, and the copy goes
    import time as _time
    _replace = os.replace
    def _win_replace(src, dst, *a, **k):
        for i in range(20):
            try: return _replace(src, dst, *a, **k)
            except PermissionError:
                if i == 19:
                    try:
                        if os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src): os.remove(src); return None
                    except OSError: pass
                    raise
                _time.sleep(min(0.1, 0.005 * (1 << min(i, 5))))
    os.replace = _win_replace

    class _NoLib:
        def __getattr__(self, name): raise AttributeError(f'{name} (no process-wide C library on Windows)')
    class _CCCrypt:
        """CommonCrypto's CCCrypt (dm/tools/aes.py decrypts Unreal paks and archives with AES-128/192/256 ECB/CBC through it) on Windows CNG (bcrypt.dll) or Linux OpenSSL (libcrypto)."""
        restype = argtypes = None
        _libcrypto = None

        @classmethod
        def _load_libcrypto(cls):
            if cls._libcrypto is not None: return cls._libcrypto
            import ctypes.util
            names = ['libcrypto.so.3', 'libcrypto.so.1.1', 'libcrypto.so']
            found = ctypes.util.find_library('crypto')
            if found and found not in names: names.insert(0, found)
            for name in names:
                try:
                    lib = _CDLL(name)
                    lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
                    lib.EVP_CIPHER_CTX_new.argtypes = []
                    lib.EVP_CIPHER_CTX_free.restype = None
                    lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
                    lib.EVP_CipherInit_ex.restype = ctypes.c_int
                    lib.EVP_CipherInit_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
                    lib.EVP_CIPHER_CTX_set_padding.restype = ctypes.c_int
                    lib.EVP_CIPHER_CTX_set_padding.argtypes = [ctypes.c_void_p, ctypes.c_int]
                    lib.EVP_CipherUpdate.restype = ctypes.c_int
                    lib.EVP_CipherUpdate.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int]
                    lib.EVP_CipherFinal_ex.restype = ctypes.c_int
                    lib.EVP_CipherFinal_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
                    cls._libcrypto = lib
                    return lib
                except OSError:
                    continue
            cls._libcrypto = False
            return False

        @staticmethod
        def _set_moved(moved, n):
            if hasattr(moved, '_obj'): moved._obj.value = n
            else: moved.value = n

        _bc = None
        _bc_tls = None

        @classmethod
        def _get_bcrypt(cls):
            if cls._bc is None:
                import threading as _th
                bc = ctypes.WinDLL('bcrypt')
                vp, ul, wp = ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p
                bc.BCryptOpenAlgorithmProvider.argtypes = [ctypes.POINTER(vp), wp, wp, ul]
                bc.BCryptOpenAlgorithmProvider.restype = ctypes.c_long
                bc.BCryptSetProperty.argtypes = [vp, wp, ctypes.c_void_p, ul, ul]
                bc.BCryptSetProperty.restype = ctypes.c_long
                bc.BCryptGenerateSymmetricKey.argtypes = [vp, ctypes.POINTER(vp), ctypes.c_void_p, ul, ctypes.c_char_p, ul, ul]
                bc.BCryptGenerateSymmetricKey.restype = ctypes.c_long
                bc.BCryptDecrypt.argtypes = [vp, ctypes.c_char_p, ul, vp, ctypes.c_void_p, ul, ctypes.c_void_p, ul, ctypes.POINTER(ul), ul]
                bc.BCryptDecrypt.restype = ctypes.c_long
                bc.BCryptEncrypt.argtypes = [vp, ctypes.c_char_p, ul, vp, ctypes.c_void_p, ul, ctypes.c_void_p, ul, ctypes.POINTER(ul), ul]
                bc.BCryptEncrypt.restype = ctypes.c_long
                bc.BCryptDestroyKey.argtypes = [vp]
                bc.BCryptDestroyKey.restype = ctypes.c_long
                cls._bc = bc
                cls._bc_tls = _th.local()
            return cls._bc, cls._bc_tls

        def _bcrypt(self, op, options, k, iv, src, out, outlen, moved):
            from ctypes import byref, c_void_p, c_ulong, create_string_buffer, create_unicode_buffer
            bc, tls = self._get_bcrypt()
            algs = getattr(tls, 'algs', None)
            if algs is None:
                algs = tls.algs = {}
                tls.keys = {}
            h = algs.get(options)
            if h is None:
                h = c_void_p()
                if bc.BCryptOpenAlgorithmProvider(byref(h), 'AES', None, 0): return -4300
                mode_name = 'ChainingModeECB' if options == 2 else 'ChainingModeCBC'
                mode = create_unicode_buffer(mode_name)
                if bc.BCryptSetProperty(h, 'ChainingMode', mode, ctypes.sizeof(mode), 0): return -4300
                algs[options] = h
            kkey = (options, k)
            hk = tls.keys.get(kkey)
            if hk is None:
                if len(tls.keys) >= 32:
                    old_k, old_hk = next(iter(tls.keys.items()))
                    bc.BCryptDestroyKey(old_hk)
                    del tls.keys[old_k]
                hk = c_void_p()
                if bc.BCryptGenerateSymmetricKey(h, byref(hk), None, 0, k, len(k), 0): return -4300
                tls.keys[kkey] = hk
            res = c_ulong()
            iv_buf, iv_len = (None, 0) if options == 2 else (create_string_buffer(bytes(iv)[:16] if iv is not None else b'\0' * 16, 16), 16)
            fn = bc.BCryptDecrypt if op == 1 else bc.BCryptEncrypt
            if fn(hk, src, len(src), None, iv_buf, iv_len, out, outlen, byref(res), 0): return -4300
            self._set_moved(moved, res.value)
            return 0

        def _openssl(self, op, options, k, iv, src, out, outlen, moved):
            lib = self._load_libcrypto()
            if not lib: return None
            mode = 'ecb' if options == 2 else 'cbc'
            getter = getattr(lib, f'EVP_aes_{len(k) * 8}_{mode}', None)
            if getter is None: return -4305
            getter.restype = ctypes.c_void_p; getter.argtypes = []
            cipher = getter()
            if not cipher: return -4300
            ctx = lib.EVP_CIPHER_CTX_new()
            if not ctx: return -4300
            try:
                iv_b = None if options == 2 else (bytes(iv)[:16] if iv is not None else b'\0' * 16)
                enc = 0 if op == 1 else 1
                if lib.EVP_CipherInit_ex(ctx, cipher, None, k, iv_b, enc) != 1: return -4300
                if lib.EVP_CIPHER_CTX_set_padding(ctx, 0) != 1: return -4300
                buf = ctypes.create_string_buffer(len(src) + 16)
                n1, n2 = ctypes.c_int(0), ctypes.c_int(0)
                if lib.EVP_CipherUpdate(ctx, buf, ctypes.byref(n1), src, len(src)) != 1: return -4300
                if lib.EVP_CipherFinal_ex(ctx, ctypes.byref(buf, n1.value), ctypes.byref(n2)) != 1: return -4300
                total = n1.value + n2.value
                if total > outlen: return -4301
                ctypes.memmove(out, buf, total)
                self._set_moved(moved, total)
                return 0
            finally:
                lib.EVP_CIPHER_CTX_free(ctx)

        def _py_crypto(self, op, options, k, iv, src, out, outlen, moved):
            try:
                from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            except ImportError:
                return -4305
            mode = modes.ECB() if options == 2 else modes.CBC(bytes(iv)[:16] if iv is not None else b'\0' * 16)
            c = Cipher(algorithms.AES(k), mode)
            worker = c.decryptor() if op == 1 else c.encryptor()
            res = worker.update(src) + worker.finalize()
            if len(res) > outlen: return -4301
            ctypes.memmove(out, res, len(res))
            self._set_moved(moved, len(res))
            return 0

        def __call__(self, op, alg, options, key, keylen, iv, data, datalen, out, outlen, moved):
            if op not in (0, 1) or alg != 0 or options not in (0, 2): return -4305   # kCCUnimplemented: AES (0) in ECB (2) or CBC (0), unpadded
            k = bytes(key)[:keylen]
            if len(k) not in (16, 24, 32): return -4300
            if datalen == 0:
                self._set_moved(moved, 0)
                return 0
            if datalen % 16 or outlen < datalen: return -4301
            src = bytes(data)[:datalen]
            if os.name == 'nt':
                return self._bcrypt(op, options, k, iv, src, out, outlen, moved)
            rc = self._openssl(op, options, k, iv, src, out, outlen, moved)
            if rc is not None: return rc
            return self._py_crypto(op, options, k, iv, src, out, outlen, moved)
    class _LibSystem:
        CCCrypt = _CCCrypt()
    _CDLL = ctypes.CDLL
    def _cdll(name, *a, **k):
        if name is None: return _NoLib()
        if isinstance(name, str) and name.endswith('libSystem.B.dylib'): return _LibSystem()
        return _CDLL(name, *a, **k)
    ctypes.CDLL = _cdll

    _XC = {}
    def _xc_mods():
        if 'mod' not in _XC:
            if str(_WIN) not in sys.path: sys.path.insert(0, str(_WIN))
            import xcrun as _x, toolchain as _t
            _XC['mod'] = (_x, _t)
        return _XC['mod']

    def _xcrun_direct(rest):
        """xcrun [-sdk <sdk>] <tool> ... straight to the Windows tool, without a Python per call (a shader build makes thousands of them: about 0.1 s each).
        None for anything else (e.g. -f / --show-sdk-*), which _run_fast or win/xcrun.py handles."""
        sdk = 'macosx'
        i = 0
        n = len(rest)
        while i < n and rest[i].startswith('-'):
            if rest[i] in ('-sdk', '--sdk') and i + 1 < n:
                sdk = rest[i + 1]; i += 2
            elif rest[i] in ('-r', '--run'):
                i += 1
            else:
                return None
        if i >= n: return None
        tool, tail = rest[i], rest[i + 1:]
        x, t = _xc_mods()
        key = ('tool', sdk, tool)
        if key not in _XC: _XC[key] = x.find(sdk, tool)
        exe = _XC[key]
        if not exe: return None
        if tool == 'metal': tail = x.metal_args(sdk, tail)
        elif tool == 'clang': tail = x.clang_args(tail)
        return t.cmd(exe) + tail

    def _map(args):
        if isinstance(args, (str, bytes)) or not args: return args
        args = [os.fspath(a) if isinstance(a, os.PathLike) else a for a in args]
        if not isinstance(args[0], str): return args
        head = args[0].replace('\\', '/'); base = head.rsplit('/', 1)[-1].lower()
        if base in ('xcrun', 'xcrun.exe'): return _xcrun_direct(args[1:]) or [sys.executable, _XCRUN] + args[1:]
        if base == 'nxw_oodle_host': return [sys.executable, str(_WIN / 'oodle_emu.py')] + args[1:]   # the Mac host's decoder tool mode, emulated
        if base == 'dmsh_xlate' and '/dmsh_xlate_bin/' in head:
            exe = _WIN / 'build/tools/dmsh_xlate' / ('dmsh_xlate.exe' if os.name == 'nt' else 'dmsh_xlate')
            if exe.exists(): return [str(exe)] + args[1:]
            return [shutil.which('dotnet') or 'dotnet', args[0] + '.dll'] + args[1:]
        if base == 'nx_extract' and '/nx_extract_bin/' in head:
            exe = _WIN / 'build/tools/nx_extract' / ('nx_extract.exe' if os.name == 'nt' else 'nx_extract')
            if exe.exists(): return [str(exe)] + args[1:]
        if base in ('python3', 'python3.exe'): return [sys.executable] + args[1:]
        if base in ('bash', 'bash.exe') and len(args) > 1 and args[1].replace('\\', '/').endswith('dm/ios/tools/build_ipa.sh'): return [sys.executable, _BUILD_APP] + args[2:]
        if base == 'which' and len(args) == 2: return [sys.executable, '-c', 'import shutil,sys; p=shutil.which(sys.argv[1]); print(p or ""); sys.exit(0 if p else 1)', args[1]]
        return args

    # NXW_AUTO_SDK_CUTS (a JSON file the Windows driver writes, win/sdk_auto_cuts.py): {sdk build ID: [[offset, old, new, reason], ...]} for sdk builds dm/tools/sdk_patches.py does not
    # register. patch_nso.py loads sdk_patches.py by its path (importlib.util.spec_from_file_location); its CUTS gain these entries, never replacing a registered build's
    # NXW_MOD_CUTS (win/mods.py through the driver): {"extend": {build ID: cuts}, "new": {build ID: cuts}}: a mod's code patches join the cuts of the patch file that registers the
    # build (extend), or sdk_patches.py's table when none does (new), so patch_nso.py's one-claim-per-build rule holds
    if os.environ.get('NXW_AUTO_SDK_CUTS') or os.environ.get('NXW_MOD_CUTS'):
        import importlib.util, json
        _sffl = importlib.util.spec_from_file_location
        def _json(var):
            try: return json.loads(Path(os.environ[var]).read_text(encoding='utf-8')) if os.environ.get(var) else {}
            except (OSError, ValueError): return {}
        def _spec_from_file_location(name, location=None, *a, **k):
            spec = _sffl(name, location, *a, **k)
            loc = os.fspath(location).replace(chr(92), '/') if location else ''
            if spec and name.startswith('patches_') and (loc.endswith('dm/tools/sdk_patches.py') or loc.endswith('/patches.py')):
                load = spec.loader.exec_module
                def exec_module(m):
                    load(m)
                    if not hasattr(m, 'CUTS'): m.CUTS = {}
                    mods = _json('NXW_MOD_CUTS')
                    if loc.endswith('dm/tools/sdk_patches.py'):
                        for bid, cuts in _json('NXW_AUTO_SDK_CUTS').items(): m.CUTS.setdefault(bid, [tuple(c) for c in cuts])
                        for bid, cuts in mods.get('new', {}).items(): m.CUTS.setdefault(bid, [tuple(c) for c in cuts])
                    for bid, cuts in mods.get('extend', {}).items():
                        if bid in m.CUTS: m.CUTS[bid] = list(m.CUTS[bid]) + [tuple(c) for c in cuts]
                spec.loader.exec_module = exec_module
            return spec
        importlib.util.spec_from_file_location = _spec_from_file_location

    # The Mac shader libraries (xcrun -sdk macosx metal / metallib … -o <file>): the iOS build never packs them, and what it reads from the Mac outputs (c1_guard.py, cb_extent.py)
    # is the MSL and the JSON beside them. An empty file is written in place of each, with no process at all (starting one costs about 0.35 s here, as much as the compile),
    # which halves the shader stage. NXW_MAC_METAL=1 compiles them for real
    _run = subprocess.run
    def _completed(args, rc, out_str, k):
        is_txt = bool(k.get('text') or k.get('universal_newlines') or k.get('encoding'))
        out = out_str if is_txt else out_str.encode('utf-8')
        err = '' if is_txt else b''
        return subprocess.CompletedProcess(args, rc, out, err)

    def _run_fast(args, *a, **k):
        if isinstance(args, (list, tuple)) and args and isinstance(args[0], str):
            base = args[0].replace('\\', '/').rsplit('/', 1)[-1].lower()
            # In-process `which <tool>` (avoids spawning a full Python interpreter)
            if base == 'which' and len(args) == 2 and (k.get('capture_output') or k.get('stdout') == subprocess.PIPE):
                p = shutil.which(os.fspath(args[1]))
                return _completed(args, 0 if p else 1, (p or '') + '\n', k)
            if base in ('xcrun', 'xcrun.exe'):
                rest = [os.fspath(x) for x in args[1:]]
                # Fast-path macosx metal/metallib stub when NXW_MAC_METAL is not set
                if (not os.environ.get('NXW_MAC_METAL') and len(rest) > 3 and rest[0] in ('-sdk', '--sdk')
                        and rest[1].startswith('macosx') and rest[2] in ('metal', 'metallib') and '-o' in rest):
                    out = rest[rest.index('-o') + 1]
                    with _open(out, 'wb'): pass
                    return _completed(args, 0, '', k)
                # Fast-path in-process `xcrun [-sdk X] -f <tool>` and `--show-sdk-*`
                if k.get('capture_output') or k.get('stdout') == subprocess.PIPE:
                    sdk, i = 'macosx', 0
                    while i < len(rest) and rest[i] in ('-sdk', '--sdk') and i + 1 < len(rest):
                        sdk = rest[i + 1]; i += 2
                    rem = rest[i:]
                    if len(rem) == 2 and rem[0] in ('-f', '--find'):
                        x, _ = _xc_mods()
                        t = x.find(sdk, rem[1])
                        return _completed(args, 0 if t else 1, (str(t) if t else '') + '\n', k)
                    if len(rem) == 1 and rem[0] in ('--show-sdk-version', '--show-sdk-build-version', '--show-sdk-path'):
                        x, _ = _xc_mods()
                        try: val = x.sdk_info(sdk, rem[0])
                        except SystemExit: val = None
                        if val is not None:
                            return _completed(args, 0, val + '\n', k)
        return _run(args, *a, **k)
    subprocess.run = _run_fast

    _init = subprocess.Popen.__init__
    def _popen_init(self, args, *a, **k):
        if os.environ.get('NXW_SHIM_TRACE'): print('nxw shim:', args, '->', _map(args), file=sys.stderr)
        _init(self, _map(args), *a, **k)
    subprocess.Popen.__init__ = _popen_init
