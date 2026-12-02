import io, os, sys, tarfile, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import p5r_studio as S

class T(unittest.TestCase):
    def mk(self, d):
        (Path(d)/"CMakeLists.txt").write_text(""); (Path(d)/"recomp").mkdir()
        lines=[]; return S.Engine(S.Settings(repo=d), lines.append), lines

    def test_build_id(self):
        with tempfile.TemporaryDirectory() as d:
            e,_=self.mk(d); m=e.L.data/"exefs"/"main"; m.parent.mkdir(parents=True)
            m.write_bytes(b"\0"*0x40+bytes.fromhex("708BCACA873EA32B")+b"\0"*16)
            e._check_build_id()
            m.write_bytes(b"\0"*0x40+bytes.fromhex("0011223344556677")+b"\0"*16)
            with self.assertRaises(S.StageError): e._check_build_id()

    def test_is_done(self):
        with tempfile.TemporaryDirectory() as d:
            e,_=self.mk(d)
            self.assertFalse(any(e.is_done(s) for s,_ in S.STAGES))
            for p in ("exefs/main","exefs/sdk","analysis/main.bin"):
                f=e.L.data/p; f.parent.mkdir(parents=True,exist_ok=True); f.write_bytes(b"x")
            (e.L.data/"extract"/"romfs").mkdir(parents=True)
            self.assertTrue(e.is_done("import"))
            self.assertFalse(e.is_done("recomp"))
            for n,_ in S.MODULES:
                r=e.L.gen/n/"report.txt"; r.parent.mkdir(parents=True); r.write_text("x")
            self.assertTrue(e.is_done("recomp"))
            os.utime(e.L.data/"exefs"/"main",(r.stat().st_mtime+100,)*2)   # exefs newer than output -> redo
            self.assertFalse(e.is_done("recomp"))

    def test_tar_traversal_blocked(self):
        with tempfile.TemporaryDirectory() as d:
            e,_=self.mk(d); a=Path(d)/"a.tar.gz"
            with tarfile.open(a,"w:gz") as tf:
                i=tarfile.TarInfo("top/../../evil.txt"); i.size=1; tf.addfile(i,io.BytesIO(b"x"))
            with self.assertRaises(S.StageError): e.untar(a, Path(d)/"out", strip=1)
            self.assertFalse((Path(d)/"evil.txt").exists())

    def test_tar_ok(self):
        with tempfile.TemporaryDirectory() as d:
            e,_=self.mk(d); a=Path(d)/"a.tar.gz"
            with tarfile.open(a,"w:gz") as tf:
                i=tarfile.TarInfo("top/include/vulkan/vulkan.h"); i.size=1; tf.addfile(i,io.BytesIO(b"x"))
            e.untar(a, Path(d)/"out", strip=1)
            self.assertTrue((Path(d)/"out/include/vulkan/vulkan.h").exists())

    def test_play_env_and_keys_not_leaked(self):
        with tempfile.TemporaryDirectory() as d:
            e,_=self.mk(d); e.st.fullscreen=True; e.st.resolution="1920x1080"
            env=e.play_env()
            self.assertEqual(env["NX_DATA_ROOT"], str(e.L.data)); self.assertEqual(env["NX_FULLSCREEN"],"1")
            self.assertEqual(env["NX_RESOLUTION"],"1920x1080"); self.assertEqual(env["NX_HANDHELD"],"1")
            added={k for k in env if k not in os.environ}; self.assertFalse(any("keys" in k.lower() or "keys" in env[k].lower() for k in added))

    def test_import_args_and_missing_inputs(self):
        with tempfile.TemporaryDirectory() as d:
            e,lines=self.mk(d); e.tc=S.discover_toolchain()
            with self.assertRaises(S.StageError): e.stage_import()   # no nsp chosen
            e.st.dry_run=True; e.st.nsp="g.nsp"; e.st.keys="prod.keys"; e.st.title_keys="t.keys"; e.stage_import()
            cmd=[l for l in lines if "nximport" in l and "--exefs" in l][0]
            self.assertIn(S.TITLE_ID,cmd); self.assertTrue(cmd.rstrip().endswith("g.nsp\"") or cmd.rstrip().endswith("g.nsp"))
            cfg=[l for l in lines if "win_compat" in l][0]
            self.assertIn("-DCMAKE_CXX_COMPILER=", cfg); self.assertIn("-DCMAKE_C_COMPILER=", cfg)
            self.assertTrue(any("--target nximport" in l for l in lines))
            self.assertNotIn("\\", cmd.split("--exefs",1)[1])  # forward slashes only after --exefs
            self.assertLess(cmd.index("prod.keys"), cmd.index("t.keys")); self.assertLess(cmd.index("t.keys"), cmd.index("g.nsp"))

    def test_import_windows_paths_use_forward_slashes(self):
        with tempfile.TemporaryDirectory() as d:
            e,lines=self.mk(d); e.tc=S.discover_toolchain(); e.st.dry_run=True
            e.st.keys="D:\\Atik's Games\\x\\prod.keys"; e.st.nsp="D:\\Atik's Games\\x\\Persona 5 Royal [01005CA01580E000][USA](eShop).nsp"
            e.stage_import()
            cmd=[l for l in lines if "--exefs" in l and "nximport" in l][0]
            self.assertIn("D:/Atik's Games/x/prod.keys", cmd); self.assertIn("(eShop).nsp", cmd)
            self.assertNotIn("\\", cmd.split("--exefs",1)[1])

    def test_keys_file_must_be_named_prod_keys(self):
        with tempfile.TemporaryDirectory() as d:
            e,_=self.mk(d); e.tc=S.discover_toolchain()
            (Path(d)/"mykeys.txt2").write_text("x"); (Path(d)/"g.nsp").write_text("x")
            e.st.keys=str(Path(d)/"mykeys.txt2"); e.st.nsp=str(Path(d)/"g.nsp")
            e.L.importer_exe.parent.mkdir(parents=True); e.L.importer_exe.write_text("")  # skip the importer build
            with self.assertRaises(S.StageError) as c: e.stage_import()
            self.assertIn("prod.keys", str(c.exception))

    def test_msbuild_unsafe_paths_use_link(self):
        self.assertTrue(S.msbuild_unsafe(r"D:\Atik's Games\None VN\p5r-android-main"))
        self.assertFalse(S.msbuild_unsafe(r"D:\Games\p5r (copy)\repo"))
        with tempfile.TemporaryDirectory() as d:
            repo=Path(d)/"Atik's Games"/"repo"; repo.mkdir(parents=True)
            (repo/"CMakeLists.txt").write_text(""); (repo/"recomp").mkdir()
            tools=Path(d)/"tools"
            lines=[]; e=S.Engine(S.Settings(repo=str(repo), tools_dir=str(tools)), lines.append)
            link=e.msbuild_repo()
            self.assertEqual(link, tools/"p5r_repo_link"); self.assertFalse(S.msbuild_unsafe(link))
            self.assertTrue(os.path.samefile(link, repo))
            self.assertEqual(e.msbuild_repo(), link)          # idempotent
            # the dotnet build goes through the link and does not pass an apostrophe-path PatchPython
            e.tc=S.Toolchain(env=dict(os.environ)); e.st.dry_run=True; e.stage_shaders()
            b=[l for l in lines if " build " in l][0]
            self.assertIn("p5r_repo_link", b); self.assertNotIn("PatchPython", b)

    def test_harness_dll_found_in_x64_folder(self):
        with tempfile.TemporaryDirectory() as d:
            e,_=self.mk(d)
            self.assertFalse(e.L.harness_dll.exists())
            f=e.L.harness_build/"bin"/"x64"/"Release"/"net10.0"/"spirv_harness.dll"
            f.parent.mkdir(parents=True); f.write_bytes(b"x")
            self.assertEqual(e.L.harness_dll, f)
            g=e.L.harness_build/"bin"/"Release"/"net10.0"/"spirv_harness.dll"
            g.parent.mkdir(parents=True); g.write_bytes(b"x")
            self.assertEqual(e.L.harness_dll, g)

    def test_exit_hints(self):
        self.assertIn("DLL", S.exit_hint(0xC0000135 - (1<<32) if False else 0xC0000135, 1, []))
        self.assertIn("AVX2", S.exit_hint(-1073741795, 1, []))   # 0xC000001D as a signed Windows exit code
        self.assertIn("stopped itself", S.exit_hint(1, 1, ["x","FATAL: exefs/main not found"]))
        self.assertEqual(S.exit_hint(0, 100, []), "")

    def test_play_captures_output_and_exit(self):
        with tempfile.TemporaryDirectory() as d:
            e,lines=self.mk(d)
            for p in ("exefs/main","analysis/main.bin"):
                f=e.L.data/p; f.parent.mkdir(parents=True,exist_ok=True); f.write_bytes(b"x")
            (e.L.data/"extract"/"romfs").mkdir(parents=True); (e.L.data/"spirv").mkdir(parents=True)
            exe=e.L.exe; exe.parent.mkdir(parents=True)
            exe.write_text("#!/bin/sh\necho 'FATAL: boom' >&2\nexit 1\n"); exe.chmod(0o755)
            pr=e.play(); pr.wait(); import time; time.sleep(0.5)
            out="\n".join(lines)
            self.assertIn("game: FATAL: boom", out); self.assertIn("exited with code 1", out)
            self.assertIn("The game stopped itself: boom", out)
            self.assertIn("FATAL: boom",(e.L.p5r/"last_run.log").read_text())

    def test_baseline_resolution(self):
        self.assertEqual(S.resolve_baseline("auto", {"avx": True, "avx2": True}), "avx2")
        self.assertEqual(S.resolve_baseline("auto", {"avx": True, "avx2": False}), "avx")
        self.assertEqual(S.resolve_baseline("auto", {"avx": False, "avx2": False}), "sse42")
        self.assertEqual(S.resolve_baseline("auto", {"avx": None, "avx2": None}), "avx2")
        self.assertEqual(S.resolve_baseline("SSE42", {"avx2": True}), "sse42")

    def test_apply_arch_patches_once_and_keeps_backup(self):
        with tempfile.TemporaryDirectory() as d:
            e,_=self.mk(d); cm=Path(d)/"CMakeLists.txt"
            orig="if(MSVC)\n    add_compile_options(/arch:AVX2)\nendif()\n"; cm.write_text(orig)
            e.apply_arch("avx"); self.assertIn("add_compile_options(/arch:AVX)", cm.read_text())
            self.assertEqual((Path(d)/"CMakeLists.txt.p5rstudio.bak").read_text(), orig)
            e.apply_arch("sse42"); self.assertIn("/arch:SSE4.2", cm.read_text())
            self.assertEqual((Path(d)/"CMakeLists.txt.p5rstudio.bak").read_text(), orig)  # backup is the ORIGINAL
            e.apply_arch("avx2"); self.assertEqual(cm.read_text(), orig)
            cm.write_text("nothing here")
            with self.assertRaises(S.StageError): e.apply_arch("avx")

    def test_real_cmakelists_has_exactly_one_arch_line(self):
        r=Path("/tmp/claude-0/-home-claude/db23caf6-6fe2-5f4c-b8ea-2df0703841ac/scratchpad/p5r/p5r-android-main/CMakeLists.txt")
        if r.exists(): self.assertEqual(len(S.ARCH_LINE.findall(r.read_text())), 1)

    def test_build_done_depends_on_baseline(self):
        with tempfile.TemporaryDirectory() as d:
            e,_=self.mk(d); e.st.cpu_baseline="avx"
            e.L.exe.parent.mkdir(parents=True); e.L.exe.write_text("x")
            self.assertFalse(e.is_done("build"))            # old build = avx2, wanted avx
            (e.L.build/".p5r_arch").write_text("avx"); self.assertTrue(e.is_done("build"))
            e.st.cpu_baseline="avx2"; self.assertFalse(e.is_done("build"))

    def test_settings_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"s.json"; s=S.Settings(repo="r",nsp="n",keys="k",jobs=3); s.save(p)
            l=S.Settings.load(p); self.assertEqual((l.repo,l.nsp,l.keys,l.jobs),("r","n","k",3))

    def test_winget_plan(self):
        tc=S.Toolchain(); plan=S.winget_plan(tc); ids=[p[p.index("--id")+1] for p in plan]
        self.assertEqual(ids,["Microsoft.VisualStudio.2022.BuildTools","Microsoft.DotNet.SDK.10"])
        tc=S.Toolchain(vcvars=Path("x"),clang_cl="c",cmake="c",ninja="n",dotnet_ok=True); self.assertEqual(S.winget_plan(tc),[])

    def test_winget_plan_custom_dir(self):
        plan=S.winget_plan(S.Toolchain(), r"D:\P5RTools")
        self.assertIn(r'--installPath "D:\P5RTools\VS2022BuildTools"', plan[0][-1])
        self.assertEqual(len(plan),2)  # VS (bundles cmake/ninja) + dotnet-install script
        self.assertEqual(plan[1][0],"powershell"); self.assertIn(r"D:\P5RTools\dotnet", plan[1][-1])
        self.assertFalse(any("C:" + chr(92) in " ".join(p) for p in plan))

    def test_cancel_stops_run(self):
        with tempfile.TemporaryDirectory() as d:
            e,lines=self.mk(d); e.st.dry_run=True; e._cancel.set()
            # run_stages clears the flag at start, so cancel must be checked inside: simulate via stage hook
            def boom(): e._cancel.set(); e._check_cancel()
            e.stage_setup=boom
            self.assertFalse(e.run_stages(["setup"],force=True)); self.assertIn("Cancelled", "\n".join(lines))

    def test_real_subprocess_streaming_and_failure(self):
        with tempfile.TemporaryDirectory() as d:
            e,lines=self.mk(d); e.tc=S.Toolchain(env=dict(os.environ))
            e.run([sys.executable,"-c","print('hello');print('world')"]); self.assertIn("hello",lines)
            with self.assertRaises(S.StageError): e.run([sys.executable,"-c","import sys;sys.exit(3)"])

if __name__=="__main__": unittest.main(verbosity=2)
