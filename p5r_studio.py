#!/usr/bin/env python3
"""P5R Recomp Studio: one Windows app for the whole static-recompilation pipeline of Persona 5 Royal.

You give it YOUR OWN dump (Persona 5 Royal for Nintendo Switch, base game 1.0.0 as .nsp/.xci) and YOUR OWN prod.keys.
It then does, step by step and resumable:

    1 Tools     finds Visual Studio (clang-cl), CMake, Ninja, .NET 10 (offers to install what is missing)
    2 Setup     Python venv + packages, Vulkan headers, Ryujinx shader translator source
    3 Import    NSP/XCI + keys  ->  exefs\\, analysis\\, extract\\romfs\\   (nximport)
    4 Recompile exefs\\main and exefs\\sdk (AArch64)  ->  C++ in private\\p5r\\gen   (python -m recomp)
    5 Shaders   Maxwell shaders -> SPIR-V for Vulkan                                  (gsc_shaders.py + spirv_harness)
    6 Build     clang-cl + Ninja  ->  private\\p5r\\build\\p5r.exe
    Play        starts p5r.exe with your settings

Nothing the app produces contains anything you may share: the generated code, shaders and exe come from your game.
Keys are only passed to the importer on the command line; they are never copied, logged or uploaded.

Run:   python winapp\\p5r_studio.py            (GUI)
       python winapp\\p5r_studio.py --cli --nsp game.nsp --keys prod.keys [--dry-run] [--stages 3,4]
Only the Python standard library is used (tkinter ships with the python.org installer for Windows).
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Callable, Optional

IS_WIN = os.name == "nt"

# ---- constants of this port (see docs/RECOMP.md, games/p5r/tools/*) -------------------------------------------------
TITLE_ID = "01005CA01580E000"
KNOWN_BUILDS = ("708BCACA873EA32B", "B78A03E489E5BD92", "6E1F4CAE92A28C91", "2F2253ACD6BE5D87")  # runtime/src/main.cpp
MODULES = (("main", "0x4000000000"), ("sdk", "0x4010000000"))  # NX_BASE, +0x10000000 per module (main.cpp)
VULKAN_HEADERS_VERSION = "1.4.357"
VULKAN_HEADERS_URL = f"https://github.com/KhronosGroup/Vulkan-Headers/archive/refs/tags/v{VULKAN_HEADERS_VERSION}.tar.gz"
RYUBING_URL = "https://codeberg.org/Software_arch/Ryubing/archive/a82350bb77.tar.gz"
PIP_PACKAGES = ["capstone", "lz4", "zstandard", "fonttools"]

STAGES = [
    ("tools", "1  Check tools"),
    ("setup", "2  Set up Python, Vulkan headers, translator"),
    ("import", "3  Import game (NSP/XCI + keys)"),
    ("recomp", "4  Recompile game code to C++"),
    ("shaders", "5  Translate shaders"),
    ("build", "6  Build p5r.exe"),
]


class StageError(Exception):
    pass


# Characters that MSBuild treats specially inside the quoted item expressions of the translator's project files
# (e.g. the apostrophe in "D:\\Atik's Games"): a path holding one of them cannot be used there directly.
MSBUILD_UNSAFE = set("'%;$@*?")


def msbuild_unsafe(path) -> bool:
    return any(c in MSBUILD_UNSAFE for c in str(path))


class Cancelled(Exception):
    pass


# ---- settings --------------------------------------------------------------------------------------------------------
@dataclass
class Settings:
    repo: str = ""
    nsp: str = ""
    keys: str = ""
    title_keys: str = ""
    jobs: int = max(2, (os.cpu_count() or 4) // 2)
    # play options (environment switches the runtime reads)
    fps_cap: str = "30"        # NX_FPS_CAP
    handheld: bool = True      # NX_HANDHELD (720p); off = docked 1080p
    fullscreen: bool = False   # NX_FULLSCREEN
    resolution: str = ""       # NX_RESOLUTION "1920x1080"
    gpu: str = "discrete"      # NX_GPU
    mem_limit_gb: str = "10"   # NX_MEM_LIMIT_GB (hard guard: the process exits above it)
    language: str = ""         # NX_LANGUAGE
    cpu_baseline: str = "auto" # x86 level the game is compiled for: auto | avx2 | avx | sse42
    tools_dir: str = ""        # where "Install missing tools" puts Visual Studio Build Tools and .NET (e.g. D:\\P5RTools)
    dry_run: bool = False

    def save(self, path: Path):
        try:
            d = asdict(self)
            d["keys"] = d["keys"]  # only the PATH of the keys file is stored, never its content
            d.pop("dry_run", None)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(d, indent=2), encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    def load(path: Path) -> "Settings":
        s = Settings()
        try:
            for k, v in json.loads(path.read_text(encoding="utf-8")).items():
                if hasattr(s, k):
                    setattr(s, k, v)
        except (OSError, ValueError):
            pass
        return s


def default_repo() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here.parent, here):
        if (cand / "CMakeLists.txt").exists() and (cand / "recomp").is_dir():
            return cand
    return here.parent


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    return Path(base) / "P5RStudio"


# ---- paths -----------------------------------------------------------------------------------------------------------
class Layout:
    """Where everything lives. All generated data stays under <repo>\\private (gitignored by the repo)."""

    def __init__(self, repo: Path):
        self.repo = repo
        self.private = repo / "private"
        self.p5r = self.private / "p5r"
        self.data = self.p5r / "data"
        self.gen = self.p5r / "gen"
        self.build = self.p5r / "build"
        self.shaders_extracted = self.p5r / "shaders_extracted"
        self.third_party = self.private / "third_party"
        self.venv = self.private / "venv"
        self.importer_build = self.private / "build" / "importer"
        self.harness_build = self.private / "build" / "spirv_harness"
        self.vk_headers = self.third_party / f"Vulkan-Headers-{VULKAN_HEADERS_VERSION}"
        self.ryubing = self.third_party / "ryubing"

    @property
    def py(self) -> Path:
        return self.venv / ("Scripts/python.exe" if IS_WIN else "bin/python")

    @property
    def exe(self) -> Path:
        return self.build / ("p5r.exe" if IS_WIN else "p5r")

    @property
    def importer_exe(self) -> Path:
        return self.importer_build / ("nximport.exe" if IS_WIN else "nximport")

    @property
    def harness_dll(self) -> Path:
        # The output folder depends on the SDK's platform setting (bin/Release/net10.0 or bin/x64/Release/net10.0).
        b = self.harness_build / "bin"
        for sub in ("Release/net10.0", "x64/Release/net10.0"):
            if (b / sub / "spirv_harness.dll").exists():
                return b / sub / "spirv_harness.dll"
        found = sorted(b.glob("**/Release/net10.0/spirv_harness.dll")) if b.exists() else []
        return found[0] if found else b / "Release" / "net10.0" / "spirv_harness.dll"

    @property
    def shaders_marker(self) -> Path:
        return self.p5r / ".shaders_done"

    @property
    def setup_marker(self) -> Path:
        return self.p5r / ".setup_done"


# ---- toolchain discovery ---------------------------------------------------------------------------------------------
def _which(name: str, extra: list[Path] = ()) -> Optional[str]:
    p = shutil.which(name)
    if p:
        return p
    for d in extra:
        for ext in ("", ".exe", ".cmd", ".bat"):
            c = Path(d) / (name + ext)
            if c.is_file():
                return str(c)
    return None


def find_vs() -> Optional[Path]:
    """Visual Studio 2019/2022 install that has the C++ tools (vswhere ships with the installer)."""
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = Path(pf86) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not vswhere.is_file():
        return None
    try:
        out = subprocess.check_output(
            [str(vswhere), "-latest", "-products", "*", "-requires",
             "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"],
            text=True, errors="replace").strip()
        return Path(out.splitlines()[0]) if out else None
    except (OSError, subprocess.CalledProcessError, IndexError):
        return None


@dataclass
class Toolchain:
    vs: Optional[Path] = None
    vcvars: Optional[Path] = None
    clang_cl: Optional[str] = None
    cmake: Optional[str] = None
    ninja: Optional[str] = None
    dotnet: Optional[str] = None
    dotnet_ok: bool = False
    git: Optional[str] = None
    env: dict = field(default_factory=dict)  # environment with the MSVC variables applied

    def missing(self) -> list[str]:
        m = []
        if not self.vcvars:
            m.append("Visual Studio 2022 Build Tools (Desktop development with C++)")
        if not self.clang_cl:
            m.append("clang-cl (Visual Studio component 'C++ Clang tools for Windows', or LLVM)")
        if not self.cmake:
            m.append("CMake 3.25+")
        if not self.ninja:
            m.append("Ninja")
        if not self.dotnet_ok:
            m.append(".NET SDK 10")
        return m


def capture_vcvars(vcvars: Path) -> dict:
    """Environment after vcvars64.bat, so cl/link/rc/headers are found by cmake and ninja."""
    cmd = f'cmd /d /c ""{vcvars}" >nul 2>&1 && set"'
    out = subprocess.check_output(cmd, text=True, errors="replace", shell=True)
    env = {}
    for line in out.splitlines():
        if "=" in line and not line.startswith("="):
            k, v = line.split("=", 1)
            env[k] = v
    return env


def discover_toolchain(tools_dir: str = "") -> Toolchain:
    t = Toolchain()
    base_env = dict(os.environ)
    if IS_WIN:
        t.vs = find_vs()
        if t.vs:
            vc = t.vs / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
            if vc.is_file():
                t.vcvars = vc
                try:
                    base_env = capture_vcvars(vc)
                except (OSError, subprocess.CalledProcessError):
                    pass
    extra: list[Path] = []
    if t.vs:
        extra += [t.vs / "VC" / "Tools" / "Llvm" / "x64" / "bin",
                  t.vs / "Common7" / "IDE" / "CommonExtensions" / "Microsoft" / "CMake" / "CMake" / "bin",
                  t.vs / "Common7" / "IDE" / "CommonExtensions" / "Microsoft" / "CMake" / "Ninja"]
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    extra += [Path(pf) / "LLVM" / "bin", Path(pf) / "CMake" / "bin",
              Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links"]
    t.clang_cl = _which("clang-cl", extra) or (_which("clang", extra) if not IS_WIN else None)
    t.cmake = _which("cmake", extra)
    t.ninja = _which("ninja", extra)
    t.git = _which("git")
    td = Path(tools_dir) if tools_dir else None
    dn_dirs = ([td / "dotnet"] if td else []) + [Path(pf) / "dotnet"]
    t.dotnet = _which("dotnet", dn_dirs)
    if t.dotnet:
        try:
            out = subprocess.check_output([t.dotnet, "--list-sdks"], text=True, errors="replace")
            t.dotnet_ok = any(line.split(".")[0].strip() == "10" for line in out.splitlines() if line.strip())
        except (OSError, subprocess.CalledProcessError):
            pass
    # make the discovered tool folders reachable by child processes
    dirs = {str(Path(p).parent) for p in (t.clang_cl, t.cmake, t.ninja, t.dotnet) if p}
    base_env["PATH"] = os.pathsep.join(sorted(dirs) + [base_env.get("PATH", "")])
    base_env.setdefault("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
    base_env["DOTNET_NOLOGO"] = "1"
    t.env = base_env
    return t


# ---- CPU baseline ----------------------------------------------------------------------------------------------------
ARCH_FLAGS = {"avx2": "/arch:AVX2", "avx": "/arch:AVX", "sse42": "/arch:SSE4.2"}
ARCH_LINE = re.compile(r"add_compile_options\(/arch:[A-Za-z0-9.]+\)")


def cpu_features() -> dict:
    """{'name': str, 'avx': bool|None, 'avx2': bool|None} for the machine the app runs on."""
    info = {"name": "", "avx": None, "avx2": None}
    if IS_WIN:
        try:
            import ctypes
            k = ctypes.windll.kernel32  # type: ignore[attr-defined]
            info["avx"] = bool(k.IsProcessorFeaturePresent(39))   # PF_AVX_INSTRUCTIONS_AVAILABLE
            info["avx2"] = bool(k.IsProcessorFeaturePresent(40))  # PF_AVX2_INSTRUCTIONS_AVAILABLE
        except Exception:  # noqa
            pass
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                info["name"] = str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        except Exception:  # noqa
            pass
    else:
        try:
            txt = Path("/proc/cpuinfo").read_text()
            flags = next((ln for ln in txt.splitlines() if ln.startswith("flags")), "").split()
            info["avx"], info["avx2"] = "avx" in flags, "avx2" in flags
            info["name"] = next((ln.split(":", 1)[1].strip() for ln in txt.splitlines() if ln.startswith("model name")), "")
        except OSError:
            pass
    return info


def resolve_baseline(setting: str, feats: dict) -> str:
    setting = (setting or "auto").strip().lower()
    if setting in ARCH_FLAGS:
        return setting
    if feats.get("avx2") is False:  # unknown (None) is treated as modern
        return "avx" if feats.get("avx") else "sse42"
    return "avx2"


def exit_hint(rc: int, secs: float, tail: list) -> str:
    """Plain-language reading of the common ways p5r.exe stops."""
    code = rc & 0xFFFFFFFF
    text = "\n".join(tail)
    for line in reversed(tail):
        if "FATAL" in line:
            return "The game stopped itself: " + line.split("FATAL:", 1)[-1].strip()
    if code == 0xC0000135 or code == 0xC0000139:
        return "A DLL is missing (usually the Visual C++ runtime): install 'Microsoft Visual C++ Redistributable x64' and retry."
    if code == 0xC000001D:
        f = cpu_features()
        if f.get("avx2") is False:
            return ("Illegal instruction: your CPU has no AVX2 but the game was built for it. Set 'CPU baseline' to auto "
                    "(or avx / sse42) and run step 6 again: it rebuilds for your CPU.")
        return ("Illegal instruction. Your CPU reports AVX2, so it is another instruction. Send the CPU name and "
                "the lines above.")
    if code == 0xC0000005:
        return "Crash (access violation) inside the game. Send the last lines above when asking for help."
    if code == 0xC00000FD:
        return "Stack overflow: the exe was built without the large stack. Rebuild step 6 with 'Redo finished steps'."
    if "memory" in text.lower() and ("limit" in text.lower() or "exceed" in text.lower()):
        return "The memory guard stopped it: raise 'Memory guard (GB)' (try 16) or close other programs."
    if "vulkan" in text.lower() and ("fail" in text.lower() or "no " in text.lower()):
        return "Vulkan problem: update the graphics driver; if you have two GPUs try GPU = integrated."
    if secs < 5 and code != 0:
        return "It quit almost immediately. Run it from a console to see more: set NX_DATA_ROOT to the data folder, then start p5r.exe."
    return ""


# ---- the pipeline engine ---------------------------------------------------------------------------------------------
class Engine:
    def __init__(self, st: Settings, log: Callable[[str], None]):
        self.st = st
        self.log = log
        self.L = Layout(Path(st.repo))
        self.tc: Optional[Toolchain] = None
        self._proc: Optional[subprocess.Popen] = None
        self._cancel = threading.Event()
        self.progress: Callable[[str, float], None] = lambda stage, frac: None

    # -- control
    def cancel(self):
        self._cancel.set()
        p = self._proc
        if p and p.poll() is None:
            try:
                if IS_WIN:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
                else:
                    p.terminate()
            except OSError:
                pass

    def _check_cancel(self):
        if self._cancel.is_set():
            raise Cancelled()

    # -- running things
    def run(self, argv: list, cwd: Optional[Path] = None, env: Optional[dict] = None, quiet_args: bool = False):
        argv = [str(a) for a in argv]
        shown = " ".join(f'"{a}"' if " " in a else a for a in argv)
        self.log(f"$ {shown}")
        if self.st.dry_run:
            return
        self._check_cancel()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WIN else 0
        self._proc = subprocess.Popen(
            argv, cwd=str(cwd or self.L.repo), env=env or (self.tc.env if self.tc else None),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
            creationflags=flags, bufsize=1)
        assert self._proc.stdout
        last = 0.0
        for line in self._proc.stdout:
            line = line.rstrip("\r\n")
            # progress bars rewrite the same line with \r: keep only the last frame
            line = line.split("\r")[-1]
            now = time.time()
            if line and (now - last > 0.05 or not line.startswith("[")):
                self.log(line)
                last = now
        rc = self._proc.wait()
        self._proc.stdout.close()
        self._proc = None
        self._check_cancel()
        if rc != 0:
            raise StageError(f"command failed (exit {rc}): {Path(argv[0]).name}")

    def py(self, *args, **kw):
        self.run([self.L.py, *args], **kw)

    def download(self, url: str, dest: Path):
        self.log(f"download {url}")
        if self.st.dry_run:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": "P5RStudio"})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            got = 0
            while True:
                self._check_cancel()
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if total:
                    self.progress("download", got / total)
        tmp.replace(dest)

    def untar(self, archive: Path, into: Path, strip: int = 0):
        self.log(f"extract {archive.name} -> {into}")
        if self.st.dry_run:
            return
        into.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive) as tf:
            root = into.resolve()
            for m in tf.getmembers():
                parts = Path(m.name).parts[strip:]
                if not parts:
                    continue
                target = (into / Path(*parts)).resolve()
                if root != target and root not in target.parents:  # no path traversal
                    raise StageError(f"unsafe path in archive: {m.name}")
                m.name = str(Path(*parts))
                tf.extract(m, into, filter="data") if sys.version_info >= (3, 12) else tf.extract(m, into)
        archive.unlink(missing_ok=True)

    # -- state checks (each stage knows if its output is there already)
    def is_done(self, stage: str) -> bool:
        L = self.L
        if stage == "tools":
            return False  # cheap, always re-checked
        if stage == "setup":
            return (L.setup_marker.exists() and L.py.exists() and (L.vk_headers / "include" / "vulkan" / "vulkan.h").exists()
                    and (L.ryubing / "src" / "Ryujinx.Graphics.Shader").exists())
        if stage == "import":
            return all(p.exists() for p in (L.data / "exefs" / "main", L.data / "exefs" / "sdk",
                                            L.data / "analysis" / "main.bin", L.data / "extract" / "romfs"))
        if stage == "recomp":
            mains = L.data / "exefs" / "main"
            outs = [L.gen / n / "report.txt" for n, _ in MODULES]
            return all(o.exists() for o in outs) and mains.exists() and all(
                o.stat().st_mtime >= mains.stat().st_mtime for o in outs)
        if stage == "shaders":
            return L.shaders_marker.exists() and (L.data / "spirv").is_dir()
        if stage == "build":
            return L.exe.exists() and self.built_baseline() == resolve_baseline(self.st.cpu_baseline, cpu_features())
        return False

    # -- stages
    def stage_tools(self):
        self.log("Looking for the toolchain...")
        f = cpu_features()
        self.log(f"  CPU: {f['name'] or 'unknown'}  AVX={f['avx']}  AVX2={f['avx2']}  -> game built for "
                 f"{resolve_baseline(self.st.cpu_baseline, f)}")
        self.tc = discover_toolchain(self.st.tools_dir)
        t = self.tc
        for label, val in (("Visual Studio", t.vs), ("vcvars64.bat", t.vcvars), ("clang-cl", t.clang_cl),
                           ("CMake", t.cmake), ("Ninja", t.ninja), (".NET SDK 10", t.dotnet if t.dotnet_ok else None)):
            self.log(f"  {'OK     ' if val else 'MISSING'} {label}" + (f"  {val}" if val else ""))
        if not self.st.dry_run:
            repo = self.L.repo
            if not (repo / "CMakeLists.txt").exists() or not (repo / "recomp").is_dir():
                raise StageError(f"'{repo}' is not the p5r-android repository (no CMakeLists.txt / recomp)")
            missing = t.missing() if IS_WIN else [m for m in t.missing() if "Visual Studio" not in m]
            if missing:
                raise StageError("Missing: " + "; ".join(missing) + ".  Use 'Install missing tools'.")
        elif not self.tc.env:
            self.tc.env = dict(os.environ)

    def stage_setup(self):
        L = self.L
        L.p5r.mkdir(parents=True, exist_ok=True) if not self.st.dry_run else None
        # Python venv + packages for the recompiler and shader extractor
        if not L.py.exists():
            self.run([sys.executable, "-m", "venv", L.venv])
        self.py("-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "pip")
        self.py("-m", "pip", "install", "--disable-pip-version-check", *PIP_PACKAGES)
        # Vulkan headers (the registry version runtime/src/vk_gen.h was generated from)
        if not (L.vk_headers / "include" / "vulkan" / "vulkan.h").exists():
            arc = L.third_party / "vulkan-headers.tar.gz"
            self.download(VULKAN_HEADERS_URL, arc)
            self.untar(arc, L.vk_headers, strip=1)
        # Ryujinx translator source (MIT)
        if not (L.ryubing / "src" / "Ryujinx.Graphics.Shader").exists():
            arc = L.third_party / "ryubing.tar.gz"
            self.download(RYUBING_URL, arc)
            self.untar(arc, L.ryubing, strip=1)
        if not self.st.dry_run:
            L.setup_marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))

    def stage_import(self):
        L, st = self.L, self.st
        if not st.dry_run:
            for label, p in (("game file (.nsp/.xci)", st.nsp), ("prod.keys", st.keys)):
                if not p or not Path(p).is_file():
                    raise StageError(f"Choose your {label} first.")
            if st.title_keys and not Path(st.title_keys).is_file():
                raise StageError("title.keys path does not exist (leave it empty if you have none).")
        if not L.importer_exe.exists():
            # The importer's CMakeLists uses MSVC-style flags (/O2 /EHsc /utf-8): it needs clang-cl (or cl), never
            # plain clang++. A cache left by a failed attempt with another compiler is removed first.
            if L.importer_build.exists() and not self.st.dry_run:
                shutil.rmtree(L.importer_build, ignore_errors=True)
            cc = self.tc.clang_cl or "clang-cl"
            self.run([self.tc.cmake or "cmake", "-S", L.repo / "games/p5r/tools/win_compat", "-B", L.importer_build,
                      "-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release", f"-DCMAKE_C_COMPILER={cc}",
                      f"-DCMAKE_CXX_COMPILER={cc}", f"-DCMAKE_MAKE_PROGRAM={self.tc.ninja or 'ninja'}"])
            self.run([self.tc.cmake or "cmake", "--build", L.importer_build, "--target", "nximport"])
        # nximport.exe tells its inputs apart by FILE NAME (prod.keys, title.keys) and only splits paths at '/':
        # a Windows path with backslashes would make the whole path the "name". Hand it forward slashes.
        fwd = lambda x: str(x).replace("\\", "/")  # noqa: E731
        if not st.dry_run:
            if Path(st.keys).name.lower() not in ("prod.keys", "keys.txt", "keys.dat"):
                raise StageError(f"The keys file must be named prod.keys (it is '{Path(st.keys).name}'): rename a copy.")
            if st.title_keys and Path(st.title_keys).name.lower() != "title.keys":
                raise StageError("The title keys file must be named title.keys: rename a copy.")
        args = [fwd(L.importer_exe), "--out", fwd(L.data), "--title", TITLE_ID, "--exefs", fwd(st.keys)]
        if st.title_keys:
            args.append(fwd(st.title_keys))
        args.append(fwd(st.nsp))
        self.run(args)
        self._check_build_id()

    def _check_build_id(self):
        if self.st.dry_run:
            return
        main = self.L.data / "exefs" / "main"
        try:
            have = main.read_bytes()[0x40:0x48].hex().upper()
        except OSError:
            raise StageError("the import produced no exefs/main")
        if have not in KNOWN_BUILDS:
            raise StageError(
                f"exefs/main is build {have}, which this port does not know. It supports Persona 5 Royal 1.0.0 "
                f"(base game, no update patch NSP merged in). Known builds: {', '.join(KNOWN_BUILDS)}.")
        self.log(f"game build {have}: supported")

    def stage_recomp(self):
        L = self.L
        for name, base in MODULES:
            self._check_cancel()
            self.py("-m", "recomp", L.data / "exefs" / name, L.gen / name, "--name", name, "--base", base,
                    cwd=L.repo)

    def msbuild_repo(self) -> Path:
        """The repo path to give MSBuild: the real one, or a junction without special characters when the real
        path has an apostrophe, '%', ';', '$', '@', '*' or '?' (the translator's csproj breaks on those)."""
        repo = self.L.repo
        if not msbuild_unsafe(repo):
            return repo
        base = Path(self.st.tools_dir) if self.st.tools_dir else Path(repo.anchor or "C:\\")
        link = base / "p5r_repo_link"
        self.log(f"The repository path contains a character MSBuild cannot handle; using the folder link {link}")
        if self.st.dry_run:
            return link
        try:
            if link.exists() and os.path.samefile(link, repo):
                return link
            if link.exists() or os.path.lexists(link):
                os.rmdir(link)  # removes a junction without touching its target
        except OSError as e:
            raise StageError(f"cannot reuse {link}: {e}. Delete that folder link and retry.")
        base.mkdir(parents=True, exist_ok=True)
        if IS_WIN:
            self.run(["cmd", "/c", "mklink", "/J", link, repo])
        else:
            os.symlink(repo, link, target_is_directory=True)
        if not link.exists():
            raise StageError(f"could not create the folder link {link}")
        return link

    def stage_shaders(self):
        L, st = self.L, self.st
        cpk = L.data / "extract" / "romfs" / "CPK" / "ALL_USEU.CPK"
        if not st.dry_run and not cpk.exists():
            raise StageError(f"{cpk} not found: the import did not extract the game's CPK files.")
        self.py("games/p5r/tools/gsc_shaders.py", "--cpk", cpk, "--main", L.data / "analysis" / "main.bin",
                "--out", L.shaders_extracted)
        if not L.harness_dll.exists():
            repo = self.msbuild_repo()
            args = [self.tc.dotnet or "dotnet", "build", repo / "tools/maxwell/spirv_harness/SpirvHarness.csproj",
                    "-c", "Release", "-m:2"]
            if repo == L.repo:
                args.append(f"-p:PatchPython={L.py}")
            # else: the project finds private/venv's python itself, relative to its own (safe) path
            else:
                shutil.rmtree(L.harness_build / "obj", ignore_errors=True) if not st.dry_run else None  # stale restore
            self.run(args)
        self.run([self.tc.dotnet or "dotnet", L.harness_dll, "--batch", L.shaders_extracted, "--out", L.data / "spirv",
                  "--jobs", str(st.jobs), "--no-val"])
        if not st.dry_run:
            if not any((L.data / "spirv").glob("*.spv")):
                raise StageError("the translator produced no .spv files")
            L.shaders_marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))

    def built_baseline(self) -> str:
        m = self.L.build / ".p5r_arch"
        try:
            return m.read_text().strip() or "avx2"
        except OSError:
            return "avx2"  # builds made before this option existed

    def apply_arch(self, baseline: str):
        """The repo's CMakeLists hard-codes add_compile_options(/arch:AVX2). Swap that one flag for the chosen level
        (the original file is kept once as CMakeLists.txt.p5rstudio.bak). CMake/ninja then rebuild what changed."""
        cm = self.L.repo / "CMakeLists.txt"
        flag = ARCH_FLAGS[baseline]
        self.log(f"CPU baseline: {baseline} ({flag})")
        if self.st.dry_run:
            return
        txt = cm.read_text(encoding="utf-8")
        if len(ARCH_LINE.findall(txt)) != 1:
            raise StageError("CMakeLists.txt has no single 'add_compile_options(/arch:...)' line: the repo changed, "
                             "cannot set the CPU baseline.")
        new = ARCH_LINE.sub(f"add_compile_options({flag})", txt)
        if new != txt:
            bak = cm.with_name(cm.name + ".p5rstudio.bak")
            if not bak.exists():
                bak.write_text(txt, encoding="utf-8")
            cm.write_text(new, encoding="utf-8")
            self.log("  CMakeLists.txt updated: the game will be compiled again (about as long as the first build).")

    def stage_build(self):
        L, st, tc = self.L, self.st, self.tc
        if not st.dry_run and not any((L.gen / "main").glob("*.cpp")):
            raise StageError("no generated code in private\\p5r\\gen\\main: run step 4 first.")
        compiler = tc.clang_cl or "clang-cl"
        base = resolve_baseline(st.cpu_baseline, cpu_features())
        self.apply_arch(base)
        if not (L.build / "build.ninja").exists():
            cfg = [tc.cmake or "cmake", "-S", L.repo, "-B", L.build, "-G", "Ninja", "-DNX_GAME=p5r", "-DCMAKE_BUILD_TYPE=Release",
                   "-DNX_RELEASE=ON", f"-DCMAKE_C_COMPILER={compiler}", f"-DCMAKE_CXX_COMPILER={compiler}",
                   f"-DCMAKE_MAKE_PROGRAM={tc.ninja or 'ninja'}", f"-DNX_VULKAN_SDK={L.vk_headers}"]
            self.run(cfg)
        # ~1.4 GB of generated C++: a lot of RAM per compiler. Cap the parallelism by CPU count and settings.
        self.run([tc.ninja or "ninja", "-C", L.build, f"-j{max(1, st.jobs)}"])
        if not st.dry_run and not L.exe.exists():
            raise StageError("the build finished but p5r.exe is missing")
        if not st.dry_run:
            (L.build / ".p5r_arch").write_text(base)

    # -- orchestration
    def run_stages(self, ids: list[str], force: bool = False) -> bool:
        self._cancel.clear()
        fn = {"tools": self.stage_tools, "setup": self.stage_setup, "import": self.stage_import,
              "recomp": self.stage_recomp, "shaders": self.stage_shaders, "build": self.stage_build}
        label = dict(STAGES)
        try:
            # tools must have run for any later stage
            order = [s for s, _ in STAGES if s in ids or (s == "tools" and ids)]
            for i, sid in enumerate(order):
                self._check_cancel()
                if sid != "tools" and not force and self.is_done(sid) and not self.st.dry_run:
                    self.log(f"-- {label[sid]}: already done, skipping (tick 'Redo finished steps' to run again)")
                    self.progress(sid, 1.0)
                    continue
                self.log(f"\n==== {label[sid]} ====")
                self.progress(sid, 0.0)
                t0 = time.time()
                fn[sid]()
                self.progress(sid, 1.0)
                self.log(f"-- done in {time.time() - t0:.0f}s")
            self.log("\nAll selected steps finished." if order else "Nothing to do.")
            return True
        except Cancelled:
            self.log("\nCancelled.")
        except StageError as e:
            self.log(f"\nERROR: {e}")
        except Exception as e:  # noqa
            self.log(f"\nERROR: {type(e).__name__}: {e}")
        return False

    # -- play
    def play_env(self) -> dict:
        s = self.st
        env = dict(os.environ)
        env.update({"NX_DATA_ROOT": str(self.L.data), "NX_GPU": s.gpu or "discrete",
                    "NX_MEM_LIMIT_GB": s.mem_limit_gb or "10"})
        if s.fps_cap:
            env["NX_FPS_CAP"] = s.fps_cap
        if s.handheld:
            env["NX_HANDHELD"] = "1"
        if s.fullscreen:
            env["NX_FULLSCREEN"] = "1"
        if s.resolution.strip():
            env["NX_RESOLUTION"] = s.resolution.strip()
        if s.language.strip():
            env["NX_LANGUAGE"] = s.language.strip()
        return env

    def play(self) -> subprocess.Popen:
        """Start p5r.exe and keep watching it: its output goes to the log pane and to private\\p5r\\last_run.log, and
        when it exits the exit code is explained. (Started with no console it would otherwise die silently.)"""
        L = self.L
        if not L.exe.exists():
            raise StageError("p5r.exe is not built yet.")
        for need in (L.data / "exefs" / "main", L.data / "analysis" / "main.bin", L.data / "extract" / "romfs",
                     L.data / "spirv"):
            if not need.exists():
                raise StageError(f"Missing {need}: run the earlier steps first.")
        env = self.play_env()
        f = cpu_features()
        self.log(f"\nstarting {L.exe}\n  data: {env['NX_DATA_ROOT']}\n  CPU: {f['name'] or 'unknown'}  AVX2={f['avx2']}  "
                 f"build baseline: {self.built_baseline()}")
        run_log = L.p5r / "last_run.log"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WIN else 0
        proc = subprocess.Popen([str(L.exe)], cwd=str(L.exe.parent), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                creationflags=flags, bufsize=1)
        t0 = time.time()

        def watch():
            tail: list[str] = []
            try:
                with open(run_log, "w", encoding="utf-8") as f:
                    for line in proc.stdout:  # type: ignore[union-attr]
                        line = line.rstrip("\r\n")
                        f.write(line + "\n")
                        f.flush()
                        tail = (tail + [line])[-40:]
                        self.log("  game: " + line)
            except OSError:
                pass
            rc = proc.wait()
            secs = time.time() - t0
            self.log(f"\nthe game exited with code {rc} (0x{rc & 0xFFFFFFFF:08X}) after {secs:.0f}s. "
                     f"Full output: {run_log}")
            hint = exit_hint(rc, secs, tail)
            if hint:
                self.log("  " + hint)

        threading.Thread(target=watch, daemon=True).start()
        return proc


# ---- installing missing tools (winget) ------------------------------------------------------------------------------
VS_OVERRIDE = ("--passive --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools "
               "--add Microsoft.VisualStudio.Component.VC.Llvm.Clang "
               "--add Microsoft.VisualStudio.Component.VC.Llvm.ClangToolset "
               "--add Microsoft.VisualStudio.Component.VC.CMake.Project --includeRecommended")


def winget_plan(tc: Toolchain, tools_dir: str = "") -> list[list[str]]:
    """Commands that install what is missing. With tools_dir (e.g. D:\\P5RTools) everything big goes there:
    - Visual Studio Build Tools via --installPath (it already bundles CMake and Ninja, which the app finds itself),
    - CMake / Ninja only if there is no Visual Studio install to carry them, with winget --location,
    - .NET 10 through Microsoft's dotnet-install script into <tools_dir>\\dotnet (the winget package ignores --location).
    """
    common = ["--accept-package-agreements", "--accept-source-agreements", "-e"]
    td = tools_dir.strip().strip('"')
    plan = []
    installing_vs = not tc.vcvars or not tc.clang_cl
    if installing_vs:
        override = VS_OVERRIDE
        if td:
            override += f' --installPath "{td}\\VS2022BuildTools"'
        plan.append(["winget", "install", "--id", "Microsoft.VisualStudio.2022.BuildTools", *common,
                     "--override", override])
    bundled = installing_vs or bool(tc.vcvars)  # VS ships CMake and Ninja (VC.CMake.Project component)
    if not tc.cmake and not bundled:
        plan.append(["winget", "install", "--id", "Kitware.CMake", *common] + (["--location", f"{td}\\CMake"] if td else []))
    if not tc.ninja and not bundled:
        plan.append(["winget", "install", "--id", "Ninja-build.Ninja", *common] + (["--location", f"{td}\\Ninja"] if td else []))
    if not tc.dotnet_ok:
        if td:
            d = f"{td}\\dotnet"
            ps = ("[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;"
                  "$f=Join-Path $env:TEMP 'dotnet-install.ps1';"
                  "Invoke-WebRequest https://dot.net/v1/dotnet-install.ps1 -OutFile $f;"
                  f"& $f -Channel 10.0 -InstallDir '{d}'")
            plan.append(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps])
        else:
            plan.append(["winget", "install", "--id", "Microsoft.DotNet.SDK.10", *common])
    return plan


# ---- CLI -------------------------------------------------------------------------------------------------------------
def cli(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="P5R Recomp Studio (command line)")
    ap.add_argument("--cli", action="store_true")
    ap.add_argument("--repo", default=str(default_repo()))
    ap.add_argument("--nsp", default="")
    ap.add_argument("--keys", default="")
    ap.add_argument("--title-keys", default="")
    ap.add_argument("--jobs", type=int, default=Settings().jobs)
    ap.add_argument("--stages", default="all", help="comma list of 1-6 or names (tools,setup,import,recomp,shaders,build)")
    ap.add_argument("--force", action="store_true", help="redo finished steps")
    ap.add_argument("--dry-run", action="store_true", help="print the commands, run nothing")
    ap.add_argument("--play", action="store_true")
    a = ap.parse_args(argv)
    st = Settings(repo=a.repo, nsp=a.nsp, keys=a.keys, title_keys=a.title_keys, jobs=a.jobs, dry_run=a.dry_run)
    names = [s for s, _ in STAGES]
    if a.stages == "all":
        ids = names
    else:
        ids = [names[int(x) - 1] if x.isdigit() else x for x in a.stages.split(",")]
    eng = Engine(st, print)
    ok = eng.run_stages(ids, force=a.force)
    if ok and a.play and not a.dry_run:
        eng.play()
    return 0 if ok else 1


# ---- GUI -------------------------------------------------------------------------------------------------------------
def gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    settings_path = app_data_dir() / "settings.json"
    st = Settings.load(settings_path)
    if not st.repo or not Path(st.repo).exists():
        st.repo = str(default_repo())

    root = tk.Tk()
    root.title("P5R Recomp Studio")
    root.geometry("980x760")
    root.minsize(820, 620)

    BG, FG, ACC, PANEL, MUTED = "#14141a", "#ececf1", "#e5223b", "#1d1d26", "#9a9aa8"
    root.configure(bg=BG)
    sty = ttk.Style()
    try:
        sty.theme_use("clam")
    except tk.TclError:
        pass
    sty.configure(".", background=BG, foreground=FG, fieldbackground=PANEL, font=("Segoe UI", 10))
    sty.configure("TFrame", background=BG)
    sty.configure("Panel.TFrame", background=PANEL)
    sty.configure("TLabel", background=BG, foreground=FG)
    sty.configure("Muted.TLabel", foreground=MUTED)
    sty.configure("H.TLabel", font=("Segoe UI Semibold", 11), foreground=FG)
    sty.configure("Title.TLabel", font=("Segoe UI Black", 18), foreground=ACC)
    sty.configure("TEntry", fieldbackground=PANEL, foreground=FG, insertcolor=FG)
    sty.configure("TCheckbutton", background=BG, foreground=FG)
    sty.configure("TButton", background=PANEL, foreground=FG, padding=(10, 5), borderwidth=0)
    sty.map("TButton", background=[("active", "#2a2a36")])
    sty.configure("Accent.TButton", background=ACC, foreground="white", font=("Segoe UI Semibold", 10))
    sty.map("Accent.TButton", background=[("active", "#c41a30"), ("disabled", "#5a2630")])
    sty.configure("Horizontal.TProgressbar", background=ACC, troughcolor=PANEL, borderwidth=0)

    if not st.tools_dir and IS_WIN and os.path.isdir("D:\\"):
        st.tools_dir = "D:\\P5RTools"
    v = {k: tk.StringVar(value=str(getattr(st, k))) for k in
         ("repo", "nsp", "keys", "title_keys", "jobs", "fps_cap", "resolution", "gpu", "mem_limit_gb", "language", "tools_dir", "cpu_baseline")}
    b = {k: tk.BooleanVar(value=getattr(st, k)) for k in ("handheld", "fullscreen")}
    redo = tk.BooleanVar(value=False)

    def collect() -> Settings:
        s = Settings()
        for k, var in v.items():
            val = var.get().strip()
            if k == "jobs":
                try:
                    val = max(1, int(val))
                except ValueError:
                    val = Settings().jobs
            setattr(s, k, val)
        for k, var in b.items():
            setattr(s, k, var.get())
        return s

    outer = ttk.Frame(root, padding=16)
    outer.pack(fill="both", expand=True)
    ttk.Label(outer, text="P5R Recomp Studio", style="Title.TLabel").pack(anchor="w")
    ttk.Label(outer, style="Muted.TLabel",
              text="Turns your own Persona 5 Royal (Switch, 1.0.0) dump into a native Windows build. Nothing is included or downloaded from the game.").pack(anchor="w", pady=(0, 10))

    # inputs
    inp = ttk.Frame(outer, style="Panel.TFrame", padding=12)
    inp.pack(fill="x")
    inp.columnconfigure(1, weight=1)

    def pick(var, title, types):
        p = filedialog.askopenfilename(title=title, filetypes=types)
        if p:
            var.set(os.path.normpath(p))

    def pick_dir(var):
        p = filedialog.askdirectory(title="Choose folder")
        if p:
            var.set(os.path.normpath(p))

    rows = [("Game (.nsp / .xci)", "nsp", lambda: pick(v["nsp"], "Persona 5 Royal 1.0.0", [("Switch dump", "*.nsp *.xci"), ("All", "*.*")])),
            ("prod.keys", "keys", lambda: pick(v["keys"], "prod.keys", [("keys", "*.keys"), ("All", "*.*")])),
            ("title.keys (optional)", "title_keys", lambda: pick(v["title_keys"], "title.keys", [("keys", "*.keys"), ("All", "*.*")])),
            ("Repository folder", "repo", lambda: pick_dir(v["repo"])),
            ("Install tools to", "tools_dir", lambda: pick_dir(v["tools_dir"]))]
    for i, (label, key, cmd) in enumerate(rows):
        ttk.Label(inp, text=label).grid(row=i, column=0, sticky="w", padx=(0, 10), pady=3)
        ttk.Entry(inp, textvariable=v[key]).grid(row=i, column=1, sticky="ew", pady=3)
        ttk.Button(inp, text="Browse…", command=cmd).grid(row=i, column=2, padx=(8, 0), pady=3)

    # stages
    mid = ttk.Frame(outer)
    mid.pack(fill="x", pady=10)
    left = ttk.Frame(mid, style="Panel.TFrame", padding=12)
    left.pack(side="left", fill="both", expand=True)
    ttk.Label(left, text="Steps", style="H.TLabel").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))
    sel = {}
    status = {}
    bars = {}
    for i, (sid, label) in enumerate(STAGES):
        sel[sid] = tk.BooleanVar(value=True)
        ttk.Checkbutton(left, text=label, variable=sel[sid]).grid(row=i + 1, column=0, sticky="w", pady=2)
        status[sid] = ttk.Label(left, text="", style="Muted.TLabel", width=12)
        status[sid].grid(row=i + 1, column=1, padx=8)
        bars[sid] = ttk.Progressbar(left, length=120, maximum=1.0)
        bars[sid].grid(row=i + 1, column=2, pady=2)
    ttk.Checkbutton(left, text="Redo finished steps", variable=redo).grid(row=len(STAGES) + 1, column=0, columnspan=3, sticky="w", pady=(8, 0))

    right = ttk.Frame(mid, style="Panel.TFrame", padding=12)
    right.pack(side="left", fill="y", padx=(10, 0))
    ttk.Label(right, text="Play settings", style="H.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
    opts = [("FPS cap", "fps_cap"), ("Window size (e.g. 1920x1080)", "resolution"), ("GPU (discrete / integrated)", "gpu"),
            ("Memory guard (GB)", "mem_limit_gb"), ("Language code (e.g. en-US)", "language"), ("Build threads", "jobs"), ("CPU baseline (auto/avx2/avx/sse42)", "cpu_baseline")]
    for i, (label, key) in enumerate(opts):
        ttk.Label(right, text=label).grid(row=i + 1, column=0, sticky="w", pady=2)
        ttk.Entry(right, textvariable=v[key], width=10).grid(row=i + 1, column=1, padx=(8, 0), pady=2)
    ttk.Checkbutton(right, text="Handheld mode (720p, lighter)", variable=b["handheld"]).grid(row=len(opts) + 1, column=0, columnspan=2, sticky="w", pady=(6, 0))
    ttk.Checkbutton(right, text="Start fullscreen", variable=b["fullscreen"]).grid(row=len(opts) + 2, column=0, columnspan=2, sticky="w")

    # buttons
    bar = ttk.Frame(outer)
    bar.pack(fill="x")
    btn_run = ttk.Button(bar, text="▶  Run selected steps", style="Accent.TButton")
    btn_run.pack(side="left")
    btn_cancel = ttk.Button(bar, text="Cancel", state="disabled")
    btn_cancel.pack(side="left", padx=6)
    btn_tools = ttk.Button(bar, text="Install missing tools")
    btn_tools.pack(side="left", padx=6)
    btn_play = ttk.Button(bar, text="Play", style="Accent.TButton")
    btn_play.pack(side="right")
    btn_folder = ttk.Button(bar, text="Open data folder")
    btn_folder.pack(side="right", padx=6)

    # log
    logf = ttk.Frame(outer)
    logf.pack(fill="both", expand=True, pady=(10, 0))
    txt = tk.Text(logf, bg="#0d0d12", fg="#cfd0d8", insertbackground=FG, relief="flat", wrap="none",
                  font=("Consolas", 9), height=12)
    sb = ttk.Scrollbar(logf, command=txt.yview)
    txt.configure(yscrollcommand=sb.set, state="disabled")
    sb.pack(side="right", fill="y")
    txt.pack(side="left", fill="both", expand=True)

    q: "queue.Queue[tuple]" = queue.Queue()
    state = {"engine": None, "busy": False}

    def log(line: str):
        q.put(("log", line))

    def pump():
        try:
            while True:
                kind, *rest = q.get_nowait()
                if kind == "log":
                    txt.configure(state="normal")
                    txt.insert("end", rest[0] + "\n")
                    if int(txt.index("end-1c").split(".")[0]) > 6000:
                        txt.delete("1.0", "1000.0")
                    txt.see("end")
                    txt.configure(state="disabled")
                elif kind == "progress":
                    sid, frac = rest
                    if sid in bars:
                        bars[sid]["value"] = frac
                        status[sid].configure(text="running…" if frac < 1 else "done")
                elif kind == "idle":
                    set_busy(False)
                    refresh_status()
        except queue.Empty:
            pass
        root.after(80, pump)

    def set_busy(on: bool):
        state["busy"] = on
        btn_run.configure(state="disabled" if on else "normal")
        btn_tools.configure(state="disabled" if on else "normal")
        btn_cancel.configure(state="normal" if on else "disabled")

    def refresh_status():
        s = collect()
        try:
            eng = Engine(s, log)
        except Exception:
            return
        for sid, _ in STAGES:
            if sid == "tools":
                status[sid].configure(text="")
                bars[sid]["value"] = 0
                continue
            d = eng.is_done(sid)
            status[sid].configure(text="done" if d else "to do")
            bars[sid]["value"] = 1.0 if d else 0.0
        btn_play.configure(state="normal" if eng.L.exe.exists() else "disabled")

    def start_run():
        s = collect()
        s.save(settings_path)
        ids = [sid for sid, _ in STAGES if sel[sid].get()]
        if not ids:
            return
        if "import" in ids and not (s.nsp and s.keys):
            messagebox.showinfo("P5R Recomp Studio", "Choose your game file and prod.keys first (step 3).")
            return
        if "build" in ids:
            if not messagebox.askokcancel(
                    "P5R Recomp Studio",
                    "Building compiles about 1.4 GB of generated C++. Expect 30–90 minutes and heavy RAM use "
                    "(roughly 1.5–2 GB per thread). Lower 'Build threads' if the PC struggles.\n\nContinue?"):
                return
        eng = Engine(s, log)
        eng.progress = lambda sid, frac: q.put(("progress", sid, frac))
        state["engine"] = eng
        set_busy(True)

        def work():
            try:
                eng.run_stages(ids, force=redo.get())
            finally:
                q.put(("idle",))
        threading.Thread(target=work, daemon=True).start()

    def do_cancel():
        if state["engine"]:
            state["engine"].cancel()

    def install_tools():
        s = collect()
        eng = Engine(s, log)
        tc = discover_toolchain(s.tools_dir)
        plan = winget_plan(tc, s.tools_dir)
        if not IS_WIN:
            messagebox.showinfo("P5R Recomp Studio", "Installing tools is only supported on Windows.")
            return
        if not plan:
            messagebox.showinfo("P5R Recomp Studio", "All tools were found.")
            return
        names = "\n".join(" • " + (p[p.index("--id") + 1] if "--id" in p else ".NET SDK 10 (dotnet-install script)") for p in plan)
        where = f"\n\nInstall location: {s.tools_dir}" if s.tools_dir else "\n\nInstall location: Windows default (C: drive)"
        names += where
        if not shutil.which("winget"):
            messagebox.showerror("P5R Recomp Studio", "winget was not found. Install 'App Installer' from the Microsoft Store, or install manually:\n\n" + "\n".join(tc.missing()))
            return
        if not messagebox.askokcancel("P5R Recomp Studio", f"Install with winget (Windows will ask for permission):\n\n{names}\n\nVisual Studio Build Tools is several GB."):
            return
        set_busy(True)

        def work():
            try:
                for cmd in plan:
                    eng.run(cmd, env=dict(os.environ))
                log("\nInstall finished. Close and reopen this app so the new tools are found, then run the steps.")
            except Exception as e:  # noqa
                log(f"\nERROR: {e}")
            finally:
                q.put(("idle",))
        threading.Thread(target=work, daemon=True).start()

    def play():
        s = collect()
        s.save(settings_path)
        try:
            Engine(s, log).play()
        except Exception as e:  # noqa
            messagebox.showerror("P5R Recomp Studio", str(e))

    def open_folder():
        p = Layout(Path(collect().repo)).p5r
        p.mkdir(parents=True, exist_ok=True)
        if IS_WIN:
            os.startfile(str(p))  # noqa

    btn_run.configure(command=start_run)
    btn_cancel.configure(command=do_cancel)
    btn_tools.configure(command=install_tools)
    btn_play.configure(command=play)
    btn_folder.configure(command=open_folder)

    log("Choose your game file and prod.keys, then press 'Run selected steps'.")
    log("First run: step 1 tells you which tools are missing; 'Install missing tools' installs them with winget.")
    refresh_status()
    pump()

    def on_close():
        collect().save(settings_path)
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


def main():
    if "--cli" in sys.argv:
        sys.exit(cli(sys.argv[1:]))
    try:
        import tkinter  # noqa: F401
    except ImportError:
        print("tkinter is missing. Install Python from python.org (tick 'tcl/tk') or use --cli.")
        sys.exit(2)
    gui()


if __name__ == "__main__":
    main()
