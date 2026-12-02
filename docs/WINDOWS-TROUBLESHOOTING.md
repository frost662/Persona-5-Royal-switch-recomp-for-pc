# Windows troubleshooting

Every entry below was met in a real run of the app. The log pane shows the failing command as the last line that
starts with `$`; the same text is in the console if you run the app with `--cli`.

## Step 1: tools missing

Use **Install missing tools**. With *Install tools to* set (for example `D:\P5RTools`), Visual Studio Build Tools go to
`<folder>\VS2022BuildTools` and .NET 10 to `<folder>\dotnet`; the app finds them there without changing `PATH`. The
Visual Studio installer still keeps some shared files and a download cache on `C:`.

If you already have Visual Studio without the clang component, the app installs a second copy of the Build Tools
instead of modifying yours. Alternatively add *C++ Clang tools for Windows* in the Visual Studio Installer.

## Step 3: `clang++: error: no such file or directory: '/O2'` while building the importer

The importer's CMake file uses MSVC-style flags (`/O2`, `/EHsc`, `/utf-8`), which only `clang-cl` or `cl` accept. If CMake
picks plain `clang++` (it can, when LLVM's folder is first on `PATH`) you get this error. The app now passes `clang-cl`
explicitly and deletes `private\build\importer` when it was configured with another compiler. Update the app, or
delete that folder and run step 3 again.

## Step 3: `prod.keys not found in the chosen folder`

`nximport.exe` recognises its inputs by **file name** and only splits paths at `/`. A Windows path with `\` makes the
whole path the "name". The app passes forward-slash paths. The keys file must be named exactly `prod.keys` (optional
title keys: `title.keys`); rename a copy if yours has another name.

## Step 3: game build is not supported

The app accepts the Persona 5 Royal 1.0.0 builds this project knows. Other builds (a merged update patch, for example)
make the recompiler report `unhandled` instructions or fail the build-ID check. Use the plain 1.0.0 dump.

## Step 5: `MSB3191: Unable to create directory "@(ShaderPatch->...`

The translator's project files put paths inside quoted MSBuild expressions, so a folder name with an apostrophe (`'`),
or one of `% ; $ @ * ?`, breaks them. The app builds the translator through a folder link (junction) named
`p5r_repo_link` in your tools folder, which has a safe name. Nothing is copied. If you prefer, move the repository to a
path without those characters.

## Step 5: `spirv_harness.dll does not exist`

Depending on the .NET SDK the DLL is in `bin\Release\net10.0` or `bin\x64\Release\net10.0`. The app searches both.

## Step 6: out of memory, or the PC freezes

Lower *Build threads*. `ninja` continues where it stopped.

## Play: nothing happens

Update to the current app: it captures the game's output and exit code in the log pane and in
`private\p5r\last_run.log`.

## Play: exit code `0xC000001D` (illegal instruction)

The game was compiled for AVX2 and your CPU does not have it. Set *CPU baseline* to `auto` (or `avx` / `sse42`) and
run step 6 again; the whole game is recompiled, which takes as long as the first build. The app edits one line in
`CMakeLists.txt` (`add_compile_options(/arch:...)`) and keeps the original as `CMakeLists.txt.p5rstudio.bak`.
A rebuild for older CPUs has not been tested.

## Play: other exit codes

| Code | Likely cause |
|---|---|
| `0xC0000135` | A DLL is missing: install the *Microsoft Visual C++ Redistributable (x64)* |
| `0xC0000005` | Crash inside the game: report it with the log |
| `0xC00000FD` | Stack overflow: rebuild step 6 |
| a `FATAL:` line | The game stopped itself; the line says why |

## Play: white window, no sound

Open status: the window appears, frames are presented, memory use is steady (about 3.3 GB), but the picture stays white
and the audio is silent. Check, in this order:

1. `private\p5r\data\spirv` holds about 29,000 `.spv` files (if not, run step 5 again).
2. Wait a few minutes on the first start.
3. With two GPUs, make sure the discrete one is used (*GPU* = `discrete`). The upstream notes list Intel integrated
   graphics as having rendering problems.
4. Report it (see the README) with the first 60 lines of `private\p5r\last_run.log`, your GPU and your CPU.

The upstream project documents this PC route as a debugging build and only reports the Android port as verified, so
this may be a limitation of the PC build for this game rather than of your setup.
