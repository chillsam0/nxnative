#!/usr/bin/env python3
"""Windows spawn-based worker pool for dmsh_build.py (zero DMSH_CHAIN impact).

On macOS, dmsh_build.py uses multiprocessing.get_context('fork') so each worker
process runs fin_worker() without Python GIL contention while sharing the parent's
SQLite shader cache via shader_cache.Served. Windows has no fork(), so previously
build_ipa_windows.py forced DMSH_PROCS=0 (all threads in one process).

This module bridges dmsh_build.py's fork-oriented ProcessPoolExecutor call to a
Windows 'spawn' ProcessPoolExecutor + localhost TCP shader_cache.Served without
modifying dmsh_build.py (keeping DMSH_CHAIN unchanged).
"""
import ast
import collections
import concurrent.futures as cf
import inspect
import multiprocessing
import os
import pickle
import sys
import threading
from pathlib import Path

_WIN_FORK_SENTINEL = object()
_ORIG_GET_CONTEXT = multiprocessing.get_context
_ORIG_PPE = cf.ProcessPoolExecutor
_INSTALLED = False

# Populated inside each spawned worker process by _win_worker_init()
_WORKER_NS = None


def _win_worker_init(init_pkl_path):
    """Initialize a spawned Windows worker with dmsh_build.py's functions and read-only tables."""
    global _WORKER_NS
    with open(init_pkl_path, 'rb') as f:
        init = pickle.load(f)

    sys.argv[:] = init['argv']
    for p in init['sys_path']:
        if p and p not in sys.path:
            sys.path.insert(0, p)

    import dmsh_chain
    import dmsh_facts
    import dmsh_mtlcache
    import dmsh_pch
    import shader_cache
    import tool_lock

    remote = shader_cache.Remote.connect(init['serve_info'])
    tool_lock.check_tools = lambda *a, **k: []
    shader_cache.for_chain = lambda *a, **k: remote
    shader_cache.Store = lambda *a, **k: remote

    # Reuse parent's precomputed chain/inputs/facts/headers/compiler IDs to avoid redundant disk I/O & spawns
    dmsh_chain.version = lambda _v=init['chain']: _v
    dmsh_chain.inputs = lambda _g, _v=init['inputs']: _v
    dmsh_facts.load = lambda _v=init['facts']: _v
    dmsh_pch._headers.update(init['pch_headers'])
    cid_map = init.get('compiler_ids') or {}
    if cid_map:
        _orig_cid = dmsh_mtlcache.compiler_id
        dmsh_mtlcache.compiler_id = lambda sdk, _m=cid_map, _o=_orig_cid: _m[sdk] if sdk in _m else _o(sdk)

    build_path = init['dmsh_build_path']
    src = Path(build_path).read_text(encoding='utf-8')
    tree = ast.parse(src, filename=build_path)

    cut_idx = None
    end_idx = len(tree.body)
    for idx, node in enumerate(tree.body):
        if (cut_idx is None and isinstance(node, ast.Assign)
                and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == 'keys'
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == 'build_keys'):
            cut_idx = idx
        elif (cut_idx is not None and isinstance(node, ast.Assign)
                and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == 'SERVED'):
            end_idx = idx
            break
    if cut_idx is None:
        raise RuntimeError('dmsh_win_pool: could not locate keys = build_keys(...) in dmsh_build.py')

    # Keep all definitions/tables before build_keys(), plus all helper FunctionDefs up to SERVED
    worker_body = list(tree.body[:cut_idx]) + [
        n for n in tree.body[cut_idx:end_idx] if isinstance(n, ast.FunctionDef)
    ]
    code = compile(ast.Module(body=worker_body, type_ignores=[]), build_path, 'exec')

    ns = {'__file__': build_path, '__name__': '_dmsh_build_win_worker'}
    exec(code, ns)

    ns['w'] = init['w']
    ns['STAGE_DIR'].clear()
    ns['STAGE_DIR'].update(init['stage_dir'])
    ns['OLD_IMAGE'] = {k: ns['romfs'].Path(v) for k, v in init['old_image'].items()}
    if ns['SOURCE_ONLY']:
        ns['MTL'] = ns['SourceOutputs']()
    else:
        targets = {'mac': ('macosx', ns['MAC_RECORD'], ns['mac_compile'])}
        if ns['IOSOUT']:
            targets['ios'] = ('iphoneos', ns['ios_metal'].RECORD, ns['ios_metal'].compile)
        ns['MTL'] = dmsh_mtlcache.Cache(remote, targets, init['w'])

    ns['PROGRESS'] = None
    ns['_prog'] = {'t': 0.0, 'lock': threading.Lock()}
    ns['_prog_step'] = ''
    ns['keys'] = ()
    ns['NMISS'] = 0
    ns['packs'] = {}
    ns['packs_lock'] = threading.Lock()
    ns['jobs'] = {}
    ns['c1s'] = {}
    ns['xerr'] = {}
    ns['digests'] = init['digests']
    ns['rule_fps'] = init['rule_fps']
    ns['cache_hits'] = init['cache_hits']
    ns['DONE'] = collections.Counter()
    ns['COUNTERS'] = (
        ns['PRE_STATS'], ns['VIN_STATS'], ns['PULL_STATS'],
        ns['SIDE_STATS'], ns['BF_STATS'], ns['MTL'].stats,
    )
    _WORKER_NS = ns


def _win_worker_noop():
    return 0


def _win_worker_fin(key, wb, job, err):
    return _WORKER_NS['fin_worker'](key, wb, job, err)


class _WarmupFuture:
    def __init__(self, futs):
        self._futs = futs

    def result(self, timeout=None):
        last = 0
        for f in self._futs:
            last = f.result(timeout=timeout)
        return last


class _WinSpawnPool:
    """Drop-in ProcessPoolExecutor shim for dmsh_build.py on Windows."""

    def __init__(self, max_workers, caller_globals):
        self._max_workers = max(1, int(max_workers))
        self._g = caller_globals
        self._real = None
        self._pkl_path = None

    def _ensure_started(self):
        if self._real is not None:
            return
        g = self._g
        served = g['SERVED']
        dmsh_pch = g['dmsh_pch']
        dmsh_mtlcache = g['dmsh_mtlcache']
        win_dir = str(Path(__file__).resolve().parent)
        gfx_tools = str(Path(g['__file__']).resolve().parent)
        dm_tools = str(Path(gfx_tools).parent.parent / 'tools')
        ios_tools = str(Path(gfx_tools).parent.parent / 'ios/tools')

        compiler_ids = {}
        if not g.get('SOURCE_ONLY'):
            for sdk in (('macosx', 'iphoneos') if g.get('IOSOUT') else ('macosx',)):
                try:
                    compiler_ids[sdk] = dmsh_mtlcache.compiler_id(sdk)
                except Exception:
                    pass

        init_data = {
            'dmsh_build_path': os.path.abspath(g['__file__']),
            'argv': list(sys.argv),
            'sys_path': [win_dir, gfx_tools, dm_tools, ios_tools],
            'serve_info': served.connect_info(),
            'chain': g['CHAIN'],
            'inputs': g['INPUTS'],
            'facts': g['FACTS'],
            'w': g['w'],
            'stage_dir': dict(g['STAGE_DIR']),
            'old_image': {k: str(v) for k, v in g.get('OLD_IMAGE', {}).items()},
            'pch_headers': dict(dmsh_pch._headers),
            'compiler_ids': compiler_ids,
            'digests': g['digests'],
            'rule_fps': g['rule_fps'],
            'cache_hits': g['cache_hits'],
        }
        self._pkl_path = os.path.join(g['w'], '_win_worker_init.pkl')
        with open(self._pkl_path, 'wb') as f:
            pickle.dump(init_data, f, protocol=pickle.HIGHEST_PROTOCOL)

        self._real = _ORIG_PPE(
            max_workers=self._max_workers,
            mp_context=_ORIG_GET_CONTEXT('spawn'),
            initializer=_win_worker_init,
            initargs=(self._pkl_path,),
        )

    def _submit_safe(self, fn, *args, **kwargs):
        # Prevent multiprocessing.spawn from importing dmsh_build.py as __mp_main__ (which would re-run the build!)
        main_mod = sys.modules.get('__main__')
        sys.modules['__main__'] = sys.modules[__name__]
        try:
            return self._real.submit(fn, *args, **kwargs)
        finally:
            if main_mod is not None:
                sys.modules['__main__'] = main_mod

    def submit(self, fn, *args, **kwargs):
        self._ensure_started()
        if fn is int and not args and not kwargs:
            # Warm up all worker processes in parallel right after PCH creation
            return _WarmupFuture([self._submit_safe(_win_worker_noop) for _ in range(self._max_workers)])
        if getattr(fn, '__name__', None) == 'fin_worker':
            return self._submit_safe(_win_worker_fin, *args)
        return self._submit_safe(fn, *args, **kwargs)

    def shutdown(self, wait=True, *, cancel_futures=False):
        if self._real is not None:
            self._real.shutdown(wait=wait, cancel_futures=cancel_futures)
            self._real = None
        served = self._g.get('SERVED')
        if served is not None and hasattr(served, 'close'):
            served.close()
        if self._pkl_path:
            try:
                os.unlink(self._pkl_path)
            except OSError:
                pass
            self._pkl_path = None


def install():
    """Install Windows spawn-pool hooks before own_compilers.py runs dmsh_build.py."""
    global _INSTALLED
    if os.name != 'nt' or _INSTALLED:
        return
    _INSTALLED = True

    def _get_context(method=None):
        if method == 'fork':
            return _WIN_FORK_SENTINEL
        return _ORIG_GET_CONTEXT(method)

    def _ppe(max_workers=None, mp_context=None, initializer=None, initargs=(), **kwargs):
        if mp_context is _WIN_FORK_SENTINEL:
            frame = inspect.currentframe()
            caller_g = frame.f_back.f_globals if frame and frame.f_back else {}
            # Skip spawn overhead on cached or tiny builds (<32 misses); threads finish those in milliseconds
            nmiss = caller_g.get('NMISS')
            if isinstance(nmiss, int) and nmiss < 32:
                served = caller_g.get('SERVED')
                if served is not None and hasattr(served, 'close'):
                    served.close()
                return None
            return _WinSpawnPool(max_workers or os.cpu_count() or 1, caller_g)
        return _ORIG_PPE(max_workers=max_workers, mp_context=mp_context, initializer=initializer, initargs=initargs, **kwargs)

    multiprocessing.get_context = _get_context
    cf.ProcessPoolExecutor = _ppe
