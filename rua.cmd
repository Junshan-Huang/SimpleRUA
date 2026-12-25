@echo off
setlocal
pushd "%~dp0"
set "PYTHONUTF8=1"
set "PATH=%CD%\.venv\Lib\site-packages\ffmpeg\binaries\bin;%CD%\.venv\Scripts;%PATH%"
if defined PYTHONPATH (
  set "PYTHONPATH=%CD%\examples;%PYTHONPATH%"
) else (
  set "PYTHONPATH=%CD%\examples"
)
if not exist ".venv\Scripts\python.exe" (
  echo Run py setup_windows.py first.
  popd
  exit /b 1
)
".venv\Scripts\python.exe" -m simple_rua.cli %*
set "exitcode=%ERRORLEVEL%"
popd
exit /b %exitcode%
