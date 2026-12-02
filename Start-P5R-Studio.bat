@echo off
rem P5R Recomp Studio - double-click to start. Needs Python 3.11+ (python.org installer, with tcl/tk).
setlocal
cd /d "%~dp0"
where py >nul 2>nul && (py -3 "%~dp0p5r_studio.py" %* & goto :end)
where python >nul 2>nul && (python "%~dp0p5r_studio.py" %* & goto :end)
echo Python 3.11 or newer was not found.
echo Install it from https://www.python.org/downloads/ (keep "tcl/tk" ticked, tick "Add python.exe to PATH"),
echo or run:  winget install -e --id Python.Python.3.12
pause
:end
