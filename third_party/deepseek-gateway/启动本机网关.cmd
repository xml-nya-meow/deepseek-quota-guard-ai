@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONNOUSERSITE=1"
set "DEEPSEEK_UPSTREAM_KEY="
set "TEMP=%CD%\.work"
set "TMP=%TEMP%"
if not exist "%TEMP%" mkdir "%TEMP%" || goto failed
if exist ".venv\Scripts\python.exe" goto dependencies
echo Preparing a private Python 3.12 environment in this folder.
if not "%~1"=="" goto custom_python
py -3.12 -I -B -m venv ".venv" 2>nul && goto dependencies
python -I -B -c "import sys; sys.exit(sys.version_info[:2] != (3,12))" 2>nul || goto need_python
python -I -B -m venv ".venv" || goto failed
goto dependencies

:custom_python
"%~1" -I -B -c "import sys; sys.exit(sys.version_info[:2] != (3,12))" || goto need_python
"%~1" -I -B -m venv ".venv" || goto failed

:dependencies
if exist ".venv\gateway-ready-0db3001" goto start
echo First use downloads pinned dependencies from PyPI to this folder.
".venv\Scripts\python.exe" -I -B -m pip --isolated --disable-pip-version-check install --no-cache-dir --only-binary=:all: --index-url https://pypi.org/simple -r "requirements-local.txt" || goto failed
type nul >".venv\gateway-ready-0db3001" || goto failed

:start
echo Keep this window open while using the gateway. Press Ctrl+C to stop.
".venv\Scripts\python.exe" -u -B "run.py"
if errorlevel 1 goto failed
exit /b 0

:need_python
echo This optional gateway needs Python 3.12. Install it or pass its full path as the first argument.
:failed
echo Gateway startup stopped. The previous database is kept.
pause
exit /b 1
