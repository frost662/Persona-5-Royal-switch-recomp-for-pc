# winapp

The Windows app **P5R Recomp Studio**. Start it with `Start-P5R-Studio.bat`. Usage, requirements and troubleshooting are in the [main README](../README.md).

- `p5r_studio.py`: the app (GUI and `--cli`), standard library only
- `Start-P5R-Studio.bat`: launcher
- `tests/`: unit tests, no Windows or game needed: `python -I -m unittest discover -s winapp/tests`
