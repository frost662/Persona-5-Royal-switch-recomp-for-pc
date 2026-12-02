# Persona 5 Royal: Switch recomp for PC

[![CI](https://github.com/frost662/Persona-5-Royal-switch-recomp-for-pc/actions/workflows/ci.yml/badge.svg)](https://github.com/frost662/Persona-5-Royal-switch-recomp-for-pc/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Platform: Windows 10/11 x64](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-lightgrey)
![Status: experimental](https://img.shields.io/badge/status-experimental-orange)

**P5R Recomp Studio** is a Windows app that turns *your own* copy of Persona 5 Royal (Nintendo Switch) into a native
Windows build. It automates the whole pipeline of the [Android port](docs/UPSTREAM-ANDROID-README.md) this project is
based on, but for PC: import the game, recompile its code to C++, translate its shaders to Vulkan, build `p5r.exe`
and launch it.

> [!IMPORTANT]
> **This repository contains no game code, no game assets, no keys and no shaders.** You need your own legally
> dumped Persona 5 Royal **1.0.0** (`.nsp` or `.xci`) and the `prod.keys` of your own console. Everything the app
> generates stays in the `private` folder on your PC and must not be shared. This project is not affiliated with or
> endorsed by Atlus, SEGA or Nintendo.

> [!WARNING]
> **Experimental.** See [Status](#status): the pipeline works end to end, but the game does not render correctly yet
> on the machine it was tested on. The upstream project calls this PC route a debugging build.

## Contents

[Status](#status) · [Requirements](#requirements) · [Quick start](#quick-start) · [What each step does](#what-each-step-does) ·
[Settings](#settings) · [Command line](#command-line) · [Where files go](#where-files-go) · [Troubleshooting](#troubleshooting) ·
[How it works](#how-it-works) · [Reporting problems](#reporting-problems) · [Credits](#credits) · [License](#license)

## Status

| Area | State |
|---|---|
| Import of the `.nsp`/`.xci` with your keys | Works (about 7 minutes) |
| Recompiling `main` and `sdk` to C++ | Works: about 5.0 and 1.5 million instructions handled, 0 unhandled |
| Shader translation (about 29,600 Maxwell shader blocks to SPIR-V) | Works |
| Building `p5r.exe` (clang-cl + Ninja) | Works (about 25 to 30 minutes with 2 threads) |
| Starting the game | Works: a window opens, frames are presented, memory use is about 3.3 GB |
| Picture and sound | **Not working on the test PC: the window stays white and silent.** The cause is not known yet |
| Other GPUs and CPUs | Untested. Reports are welcome |

The pipeline and the app were verified on one Windows PC. Whether a white window is a bug of the PC build for this
game, a driver problem, or something in the setup is still open. The Android version of the same project is
reported to work, see the [upstream README](docs/UPSTREAM-ANDROID-README.md).

## Requirements

| | |
|---|---|
| OS | Windows 10 or 11, 64-bit |
| CPU | AVX2 recommended (Intel Haswell / AMD Zen or newer). Older CPUs: the app can rebuild for AVX or SSE4.2 (slower) |
| RAM | 16 GB or more recommended. The build needs roughly 1.5 to 2 GB per thread (estimate): lower *Build threads* if the PC struggles |
| Disk | Plan for 30 GB or more free (the imported game files alone are about 15 GB, the generated C++ about 1.4 GB, plus build output) |
| GPU | Vulkan 1.3 capable, current driver |
| Python | 3.11 or newer from [python.org](https://www.python.org/downloads/) with **tcl/tk** ticked |
| Internet | For the first setup: build tools, Vulkan headers, the Ryujinx shader translator source |
| Your own files | Persona 5 Royal 1.0.0 dump (`.nsp`/`.xci`) and `prod.keys` (the file must be named exactly that) |

## Quick start

1. Clone or download this repository to a folder on a drive with enough space.
2. Double-click `winapp\Start-P5R-Studio.bat`.
3. Choose your game file and your `prod.keys`.
4. Set **Install tools to** if you want the build tools on another drive than `C:` (for example `D:\P5RTools`).
5. Press **Install missing tools** if step 1 reports anything missing. This uses `winget` and installs Visual Studio
   Build Tools (with clang), CMake, Ninja and the .NET 10 SDK. Windows asks for permission.
6. Press **Run selected steps**. Finished steps are skipped the next time, so you can stop and continue.
7. When step 6 is done, press **Play**.

The app writes the game's output to `private\p5r\last_run.log` and shows it in its log pane. If the game exits it
explains the exit code.

## What each step does

| # | Step | What happens | Typical time |
|---|---|---|---|
| 1 | Check tools | Finds Visual Studio (clang-cl), CMake, Ninja and .NET 10 | seconds |
| 2 | Set up | Python virtual environment, Python packages, Vulkan headers, shader translator source | 1 to 2 min |
| 3 | Import game | Reads the `.nsp`/`.xci` with your keys, writes `exefs`, `analysis` and `extract\romfs` (about 15 GB) | 7 min |
| 4 | Recompile | Translates the game's AArch64 code (`main`, `sdk`) to C++ with `python -m recomp` | 8 min |
| 5 | Translate shaders | Extracts the Maxwell shaders and converts them to SPIR-V (about 29,600 files) | 15 to 30 min (estimate) |
| 6 | Build p5r.exe | Compiles about 1.4 GB of generated C++ with clang-cl and Ninja | 25 to 90 min |

Steps 3, 4 and 6 are timings from a real run (2 build threads); step 5 is an estimate. Yours will differ.

## Settings

| Setting | Effect |
|---|---|
| FPS cap | `NX_FPS_CAP`, default 30 |
| Window size | `NX_RESOLUTION`, for example `1280x720` |
| GPU | `NX_GPU`: `discrete` or `integrated` |
| Memory guard (GB) | `NX_MEM_LIMIT_GB`: the game exits above this limit |
| Language code | `NX_LANGUAGE`, for example `en-US` |
| Handheld mode / Fullscreen | `NX_HANDHELD`, `NX_FULLSCREEN` (F11 toggles fullscreen in the game window) |
| Build threads | Parallel compiler jobs for step 6. Lower it if the PC runs out of memory |
| CPU baseline | `auto`, `avx2`, `avx` or `sse42`: the instruction set the game is compiled for. `auto` follows your CPU |
| Install tools to | Folder for Visual Studio Build Tools and .NET, so they do not fill `C:` |

## Command line

```
python winapp\p5r_studio.py --cli --nsp "Persona 5 Royal.nsp" --keys prod.keys             # every step
python winapp\p5r_studio.py --cli --stages recomp,build --jobs 4                            # chosen steps
python winapp\p5r_studio.py --cli --dry-run --nsp x.nsp --keys prod.keys                    # print the commands only
```

Steps can be given by number (1 to 6) or by name: `tools`, `setup`, `import`, `recomp`, `shaders`, `build`.
Add `--force` to redo finished steps and `--play` to start the game afterwards.

## Where files go

Everything generated is inside the repository folder, under `private\` (ignored by git):

```
private\
  p5r\
    data\            exefs, analysis, extract\romfs, spirv  (what the game reads at run time)
    gen\             recompiled C++ (about 1.4 GB, only needed to build)
    build\p5r.exe    the game
    last_run.log     output of the last game start
  venv\              Python environment of the app
  third_party\       Vulkan headers and the shader translator source
  build\             importer and shader translator builds
```

The game needs `NX_DATA_ROOT` to point at `private\p5r\data`. The **Play** button sets it. To move the game, copy
`p5r.exe` and the `data` folder and set that variable yourself. After a successful build you can delete `gen`,
`shaders_extracted` and the compiler cache in `build` to save space.

## Troubleshooting

The most common problems, with their causes, are in [docs/WINDOWS-TROUBLESHOOTING.md](docs/WINDOWS-TROUBLESHOOTING.md):
importer build errors, `prod.keys not found`, folder names with an apostrophe, `spirv_harness.dll` not found,
exit code `0xC000001D`, and the white window.

## How it works

```
 your .nsp/.xci + prod.keys
        |  step 3  nximport
        v
   exefs (main, sdk)  +  romfs (CPK files)
        |  step 4  python -m recomp                 |  step 5  gsc_shaders.py + spirv_harness
        v                                           v
   generated C++ (private\p5r\gen)            SPIR-V shaders (private\p5r\data\spirv)
        |  step 6  clang-cl + Ninja  (runtime = Switch kernel/services + NVN on Vulkan + SDL3)
        v
   private\p5r\build\p5r.exe  --reads-->  private\p5r\data
```

The app is a thin, resumable driver around the tools in this repository: it finds the toolchain, passes the right
paths and flags, checks the result of each step and explains failures. The Android port runs the game's code natively
on the phone's ARM processor; on PC the code has to be recompiled instead, which is why the build takes long and why
this route is less mature. Background: [docs/RECOMP.md](docs/RECOMP.md), [docs/RUNTIME.md](docs/RUNTIME.md),
[docs/NVN.md](docs/NVN.md).

## Reporting problems

Open an [issue](../../issues/new/choose) and include:

- your Windows version, CPU and GPU model, and RAM;
- which step failed, or what the game did;
- the first 60 lines of `private\p5r\last_run.log` (for game problems) or the last lines of the app's log pane
  (for build problems).

Never attach your keys, your game files or anything from `private\`.

## Credits

- The Android port of Persona 5 Royal (loader, import, Persona 5 Royal support) by Brandon, which contains the
  recompiler and the PC build used here. Its README is kept in
  [docs/UPSTREAM-ANDROID-README.md](docs/UPSTREAM-ANDROID-README.md).
- [SwitchGamesRecomp / Super Mario Bros. Wonder Recomp](https://github.com/BelmanteGu/SuperMarioWonderRecomp)
  by BelmanteGu (Projeto Belmante): the Switch runtime (kernel, services, NVN on Vulkan).
- [Ryujinx](https://github.com/Ryubing/Ryujinx) shader translator (Ryubing), MIT.
- The Windows app in `winapp/` was written with AI assistance (Anthropic's Claude), directed and tested by a human.

Third-party notices: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## License

[MIT](LICENSE). The licenses of the projects above apply to their code. Persona 5 Royal and everything inside the
game belong to their owners; none of it is included here.
