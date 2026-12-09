# nxnative on Windows

This folder builds the same IPA as `scripts/build_ipa_from_nsp.py` on a Windows 10/11 PC, with no Mac or Xcode.
The pipeline itself is unchanged: the upstream script runs as-is. Only the steps that call macOS tools are replaced, at the subprocess boundary.

Status: **builds playable unsigned iOS IPAs on Windows 10/11 and Linux** (see [TUTORIAL.md](TUTORIAL.md) for the Windows walkthrough and [LINUX.md](LINUX.md) for Linux). The player-facing guide is the repository's [README.md](../README.md).

Verified on Windows 11 with LLVM 23.1.4, Metal Developer Tools for Windows 6.2 (`metal 32023.850`) and the iPhoneOS 27.1 SDK from `Xcode_27.1.xip`:

- **Shaders:** MSL shaders compile to `.metallib` via Apple's Metal Developer Tools for Windows (`air64-apple-ios*` and macOS).
- **Compile & link:** `win/compile_check.py` compiles and links all app sources with LLVM `clang` + `ld64.lld` (host, NVN-on-Metal 4, Vulkan/GL layers, spirv-cross, libvpx, dav1d, opus, iOS front end, `DmAchievementsUI.m`, and `Launcher.m`).
- **Unit tests:** `win/tests/test_win.py` covers toolchain discovery, `xcrun` argument mapping, `sitecustomize` shims (including AES ECB/CBC), `pack_ipa.py`, `extract_xip.py`, `mods.py` (including `RomFS.img` overlays), `sdk_auto_cuts.py`, shared object caching, GUI CLI args, Windows spawn shader pooling (`dmsh_win_pool.py`), Achievements catalogs/ABI parity, and upstream parity checks (hook signatures, `Launcher.m` `@_cdecl` exports, and `project.yml` `Info.plist` keys). Also run automatically on Windows and Ubuntu via `.github/workflows/win-tests.yml`.

## How each macOS step is replaced

| Upstream step (Mac) | Windows / Linux replacement | Where |
|---|---|---|
| `xcrun -sdk iphoneos/macosx metal`, `metallib` | Apple's **Metal Developer Tools for Windows** (`metal.exe`, `metallib.exe`; under Wine on Linux). `-mios-version-min=X` becomes `-target air64-apple-iosX`. | `win/xcrun.py` |
| `xcodegen` + `xcodebuild` (C, ObjC, asm, Swift) | **LLVM clang** (`-target arm64-apple-ios26.0 -isysroot iPhoneOS.sdk`), one compile per file, linked by **ld64.lld** via response filelist | `win/build_app.py` |
| `Launcher.swift`, `GameMenu.swift`, `PrewarmUpload.swift` (SwiftUI) | `win/ios/Launcher.m`: a UIKit port with the same C/ObjC contracts (`dm_show_launcher`, `dm_game_menu`, `dm_prewarm_upload_schedule`), so no Swift toolchain is needed | `win/ios/Launcher.m` |
| Darwin compiler-rt (`@available`) | `win/ios/compat_rt.c` (`__isPlatformVersionAtLeast` through `_availability_version_check`), used only when LLVM has no `libclang_rt.ios.a` | `win/ios/compat_rt.c` |
| `actool` asset catalog, `sips`, `plutil` | Loose PNG icons named in `CFBundleIcons` (Pillow), `plistlib` | `win/build_app.py` |
| `make -n -B dmhost` (source list) | `dm/host/Makefile` source rules reproduced and checked by `test_win.py` | `build_app.host_sources()` |
| `dmsh_xlate` / `nx_extract` apphosts (Mach-O) | Native Windows/Linux ReadyToRun builds under `win/build/tools/` (with `.sha_cache` and `dotnet dmsh_xlate.dll` fallback), stamped with the locked `--source-sha` | `win/build_ipa_windows.py`, `win/pyshim/sitecustomize.py` |
| `multiprocessing` `fork` pool in `dmsh_build.py` | Spawn-based worker pool + localhost TCP `shader_cache.Served` shim (keeps `DMSH_CHAIN` untouched) | `win/dmsh_win_pool.py` |
| CommonCrypto `CCCrypt` (`dm/tools/aes.py`) | Windows CNG (`bcrypt.dll`) on Windows; OpenSSL `libcrypto` (with `cryptography` fallback) on Linux — AES-128/192/256 ECB & CBC | `win/pyshim/sitecustomize.py` |
| Mac host decoder / GLSLC tool mode | Emulated ARM64 machine (`unicorn`) running the game's own Oodle/LZ5 decoder or `subsdk` GLSLC compiler | `win/arm64_emu.py`, `win/oodle_emu.py`, `win/glslc_emu.py` |
| Hand-registered SDK address-region cuts | Automatic pattern matcher for unregistered `sdk` builds | `win/sdk_auto_cuts.py` |
| `which`, `python3`, `ctypes.CDLL(None)`, `fcntl`, `os.pread` | Stdlib / Win32 shims in the subprocess boundary | `win/pyshim/sitecustomize.py` |
| Unix modes in the IPA (the executable's x bit) | `pack_ipa.py --exec`: on Windows, folders are packed as 755, the executable as 755, other files as 644 | `dm/ios/tools/pack_ipa.py` |
| iPhoneOS SDK from Xcode | `win/sdk/extract_xip.py` streams `Xcode_*.xip` (xar, pbzx, cpio) and writes only `iPhoneOS.sdk` | `win/sdk/extract_xip.py` |

These steps already run on Windows as they are: `nx_extract` (.NET, LibHac), the NSO rewriter (`patch_nso.py`), shader translation (`dmsh_xlate`), spirv-cross, reflection and tables (`dmsh_build.py`, `c1_guard.py`, `cb_extent.py`), LZHAM decompression (`dm/gfx/tools/lzham.py` compiled to a Windows DLL), and `pack_ipa.py`.

### GUI, Mods, and Achievements

- **Desktop GUI (Windows):** Double-click `Build-IPA-GUI.bat` in the repository root (prefers Python 3.14 when installed with `lz4`, falling back to default `pythonw`; or run `pythonw win/gui.pyw`) to drag-and-drop or pick game files (`.nsp`, `.xci`, `.nsz`, `.xcz`, `.nup`), `prod.keys`, or a `mods/` folder, configure advanced options (app name, language, bundle ID, FPS counter, custom icon, PSO iOS target, clean compile cache), inspect/re-check tools or extract `Xcode_*.xip` from the status pill, and monitor live JSON progress.
- **Game mods (`win/mods.py`):** Place Switch-style mods in a `mods/` folder beside your game files (or pass `--mods <dir>`): `mods/<name>/exefs/<build ID>.ips` or `*.pchtxt`, `mods/<name>/romfs/...`, or Atmosphere's `mods/atmosphere/contents/<title ID>/exefs|romfs`. Code patches become verified rewriter cuts (profile fixes take precedence on overlap); RomFS mods overlay directly onto `RomFS.img` (or folder RomFS via hard links) with stamp-based reuse.
- **Built-in Achievements (`dm/host/hle_achievements.c`, `dm/ios/Sources/DmAchievementsUI.m`):** Supports bundled (`dm/games/<title_id>/achievements.tsv` + `achievements_icons/`) and user-supplied (`Documents/achievements/<title_id>.tsv` + `icons/`) achievement sets with native toast banners, synthesized unlock chime, Steam-style rarity tiers, and an in-game Achievements viewer sheet. Three trigger modes are supported:
  - `hook[:<match_id>]` — automatic `OBS_ACHIEVEMENT` observation gates placed by `patch_nso.py` (currently GameMaker Studio 2 YYC scripts and Unity IL2CPP `AchievementData::OnAcquired` / `FlagInitStart`), with zero runtime code patching.
  - `mem:<cond>[ && ...]` — RetroAchievements-style per-frame guest memory watchers (`[delta:]<type>:<base>+<off>[->+<off2>...]<op><val>`).
  - `save:<cond>[ && ...]` — save-file watchers (`exists:`, `contains:`, or `<type>:<relpath>@<offset><op><val>`) checked on initial mount and every `nn::fs::Commit`.
  - Generate or validate catalogs and Steam icons with `python win/fetch_achievements.py --steam-app <appid> --title-id <title_id>` or `python win/fetch_achievements.py --validate`. Disable at runtime with `DM_ACHIEVEMENTS=0`.
- **Shared compile cache:** Game-independent C/assembly objects (`libvpx`, `dav1d`, `opus`, `spirv-cross`) and `host_msl_gen.h` are cached under `win/build/obj` and `win/build/host_msl` across games (pass `--clean-obj` to clear the shared object cache).

### LÖVE games without the Mac host

Upstream gets Balatro's shaders by booting it in the Mac host with `DM_GL_CAPTURE`. `win/love_shaders.py` makes them offline instead:

1. It reads LÖVE's `wrap_GraphicsShader.lua`, which love-nx embeds in `main` as text.
2. It takes the GLSL blocks out of that file.
3. It assembles the same sources `love.graphics._shaderCodeToGLSL` would: the default shaders, plus one shader per `resources/shaders/*.fs`.

The four default shaders match the hashes in the profile's `gl_capture.tsv` byte for byte. On v0, the 31 game stages differ from the table only because v0's `.fs` files differ from 1.1.3's.

### Emulated host steps and what still needs a Mac

- **Supported offline via ARM64 emulation (`pip install unicorn`):**
  - Oodle / LZ5 archive decoding (`win/oodle_emu.py`) for Unreal paks, Trinity packs, PlatinumGames PKZ, DRAGON QUEST XI S, Pokémon Legends: Arceus / Z-A, and Bayonetta 3.
  - Offline GLSLC shader compilation (`win/glslc_emu.py`) for games whose GLSL sources can be fed to the game's `subsdk` GLSLC compiler.
- **Still requires a Mac host (or on-device shader capture):**
  - Games that generate shaders only by executing the full game at runtime without offline source extraction (e.g., runtime Vulkan capture such as Super Mario Galaxy, or dynamic runtime GLSLC capture such as Fire Emblem: Three Houses).

The detection rules are in `dm/games/profile_guess.py`. Most Switch titles (including Mario Wonder, Odyssey, Mario Kart 8 Deluxe, and Zelda BotW/TotK) do not require runtime host capture.

## Prerequisites

Run `python win/doctor.py`. It lists what is missing and where to get it:

1. **Python 3.10+**, then: `python -m pip install lz4 capstone fonttools pillow zbic "backports.zstd; python_version < '3.14'"` (plus `unicorn` for Oodle/LZ5/GLSLC emulation)
2. **.NET SDK 10** (x64)
3. **LLVM for Windows** 20 or later (`LLVM-*-win64.exe`; it includes `clang.exe` and `ld64.lld.exe`)
4. **Metal Developer Tools for Windows**, from developer.apple.com/download (free Apple ID)
5. **iPhoneOS 26+ SDK**: download `Xcode_26.x.xip` / `Xcode_27.x.xip` from developer.apple.com/download (free Apple ID), then run `python win/sdk/extract_xip.py Xcode_*.xip`. Copying `iPhoneOS.sdk` from a Mac also works.
6. **spirv-cross** and **zstd**, Windows builds (the Vulkan SDK has spirv-cross and glslangValidator; zstd has releases on GitHub)
7. Optional: `STD_FONT`, a TTF with broad Unicode coverage for the shared-font stand-in. The default is Windows' Arial.

If a tool is not found automatically, set its path in `win/toolchain.json` (copy `win/toolchain.example.json`) or with `NXW_<KEY>` environment variables.

Licences: Apple's Xcode and SDK agreement covers how its SDK and tools may be used. Read it before you use them on non-Apple hardware.

## Build

```
python win/build_ipa_windows.py D:\Games\MarioWonder -k D:\keys\prod.keys
```

The options are the upstream script's (`-h`). Only `--platform ios` exists here. The IPA is unsigned, as upstream: sign it with your sideloading tool (Sideloadly on Windows, AltStore, SideStore, LiveContainer, …), with the Increased Memory Limit capability where the tool offers it.

### Notes on the tools

- **Metal Developer Tools for Windows 5.x and 6.x** ship one toolchain in `bin/` for every target, and the `-target` triple picks the OS. 4.x had separate `ios/` and `macos/` folders. `win/toolchain.py` finds either layout.
- **Xcode 27's `.xip`** is a sorted, deduplicated cpio (Metadata `xbs_sortcpio`). Only one entry of each hard-linked inode carries the bytes; the others hold a `NULLcanary` placeholder of the same size. `extract_xip.py` reads the archive twice: the first pass finds the entry that carries each inode's bytes, the second writes them to every SDK path. The extractor also resolves symlinks that point through other symlinks (`Headers → Versions/Current/Headers`).
- **Line endings:** the checkout must keep LF (see `.gitattributes`). The shader chain hashes source bytes, so a CRLF checkout breaks `dmsh_xlate --source-sha`.

## Ongoing validation notes

- **Windows Metal compiler version:** shader libraries come from Metal Developer Tools for Windows (`32023.850`; upstream locks Xcode's version). `own_compilers.py` accepts the Windows compiler and `probe_metal_tt` checks deployment-target support.
- **UIKit launcher parity (`Launcher.m`):** keep `win/ios/Launcher.m` aligned when upstream changes `Launcher.swift`, `GameMenu.swift`, or `PrewarmUpload.swift`, and verify new launcher flows (such as prewarm inbox upload and GitHub manifest downloads) on device.
- **Optional diagnostics:** the `rea` MCP (github.com/morluto/rea) helps compare a Windows-built Mach-O with a Mac-built one (load commands, sections, symbols) when debugging linker or signing issues.
