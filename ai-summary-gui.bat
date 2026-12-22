@echo off
rem ============================================================
rem ai-summary GUI launcher (python-summarize-text)
rem
rem Use this file when Windows does not have a working .pyw
rem association. It finds pythonw.exe (or pyw / python) and starts
rem ai-summary-gui.pyw without keeping a console window.
rem
rem Keep THIS FILE 100% ASCII with CRLF endings and no BOM.
rem ============================================================
setlocal

set "SCRIPT=%~dp0ai-summary-gui.pyw"
if not exist "%SCRIPT%" (
    echo [ai-summary] ERROR: ai-summary-gui.pyw not found next to this .bat.
    pause
    exit /b 1
)

rem Probe each interpreter exactly once. A single -c reports both facts:
rem   exit 0 -> Python + tkinter OK;  exit 3 -> Python OK, tkinter missing.
rem Comparing %ERRORLEVEL% as a string avoids cmd's signed comparison, where a
rem negative crash code (e.g. -1073741515 for a missing DLL) counts as success.
rem The Microsoft Store python.exe stub is bypassed by actually running Python.
set "PY="
set "HAS_PY="
call :probe pythonw
if not defined PY call :probe pyw -3
if not defined PY call :probe python

if not defined PY (
    if defined HAS_PY (
        echo [ai-summary] ERROR: Python was found, but tkinter is unavailable.
        echo              Re-run the Python installer and enable "tcl/tk and IDLE".
    ) else (
        echo [ai-summary] ERROR: no usable Python found; tried pythonw, pyw -3, python.
        echo              Install Python 3 and tick "Add Python to PATH".
    )
    pause
    exit /b 1
)

start "" %PY% "%SCRIPT%" %* >nul 2>nul <nul
if not "%ERRORLEVEL%"=="0" (
    echo [ai-summary] ERROR: failed to launch "%SCRIPT%" with %PY%.
    pause
    exit /b 1
)
exit /b 0

:probe
rem %* is the interpreter under test (e.g. "pyw -3"): one process per interpreter.
%* -c "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec('tkinter') else 3)" >nul 2>nul
set "PROBE_RC=%ERRORLEVEL%"
if "%PROBE_RC%"=="0" set "PY=%*"
if "%PROBE_RC%"=="3" set "HAS_PY=1"
exit /b 0
