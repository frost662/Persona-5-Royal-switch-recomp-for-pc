# Changelog

## Unreleased

First public version of **P5R Recomp Studio**, the Windows app in `winapp/`.

- Six resumable steps: check tools, set up, import, recompile, translate shaders, build `p5r.exe`; Play button.
- Installs missing tools with `winget`, optionally on another drive (*Install tools to*).
- Handles folder names with an apostrophe or other characters MSBuild cannot parse (folder link).
- Importer built with `clang-cl`; forward-slash paths for `nximport`; finds `spirv_harness.dll` in either output folder.
- Play captures the game's output and explains the exit code; writes `private\p5r\last_run.log`.
- CPU detection and a *CPU baseline* setting (`auto`, `avx2`, `avx`, `sse42`).
- Command-line mode with `--dry-run`, and unit tests that run without Windows or a game (`winapp/tests`).

Known issue: on the test PC the game window opens but stays white and silent (see README, Status).
