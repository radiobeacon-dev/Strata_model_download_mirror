@echo off
rem ---------------------------------------------------------------------------
rem  Re-apply the Strata Hugging Face mirror patch after `strata update`.
rem  Windows one-click entry point for strata_hfmirror_patch.py
rem
rem  Usage:
rem    double-click                        -> patch + verify (default)
rem    strata_hfmirror_patch.bat --check     -> report status only
rem    strata_hfmirror_patch.bat --dry-run   -> show what would change
rem    strata_hfmirror_patch.bat --set-env   -> also write user env vars
rem
rem  Undo:
rem    strata_hfmirror_patch.bat --restore              -> revert the 3 patched .py files only
rem    strata_hfmirror_patch.bat --unset-env            -> delete the 8 mirror env vars only
rem    strata_hfmirror_patch.bat --restore --unset-env  -> fully revert both layers
rem ---------------------------------------------------------------------------
setlocal

rem Show the Chinese messages correctly: the default console code page on a
rem zh-CN Windows is GBK, while this script prints UTF-8.
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

set "SCRIPT_DIR=%~dp0"
set "PY_SCRIPT=%SCRIPT_DIR%strata_hfmirror_patch.py"

rem Prefer a Python that is on PATH; fall back to the one bundled with Strata.
set "PYTHON="
where python >nul 2>nul
if not errorlevel 1 set "PYTHON=python"

if not defined PYTHON (
    if exist "%LOCALAPPDATA%\Programs\Strata\control\python\python.exe" (
        set "PYTHON=%LOCALAPPDATA%\Programs\Strata\control\python\python.exe"
    )
)

if not defined PYTHON (
    echo [ERROR] No python.exe found. Install Python 3, or run this script with:
    echo         ^<path-to-python^> "%PY_SCRIPT%" %*
    pause
    exit /b 2
)

if not exist "%PY_SCRIPT%" (
    echo [ERROR] Missing %PY_SCRIPT%
    pause
    exit /b 2
)

echo Using %PYTHON%
echo.
"%PYTHON%" "%PY_SCRIPT%" %*
set "RC=%ERRORLEVEL%"

echo.
echo Exit code: %RC%
pause
exit /b %RC%
