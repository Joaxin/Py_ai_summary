@echo off
rem ============================================================
rem ai-summary launcher (python-summarize-text)
rem   ai-summary                       = summarize the current dir
rem   ai-summary -d D:\code\my-proj    = summarize that project
rem   ai-summary -e py,md -x "venv/"   = any flag is passed through
rem   drag a folder onto this .bat     = ai-summary -d <that folder>
rem
rem Output location rule: %~dp0 only locates summarize_text_forAI.py. The
rem working directory is NEVER changed here, and summarize_text_forAI.py
rem resolves a relative -o against -d (default: the caller's CWD), so
rem summary.txt always lands in the project, never in this tool folder.
rem
rem NOTE: no "chcp" here on purpose. Python 3.6+ writes to a real Windows
rem console through the wide Unicode API, so box-drawing glyphs render
rem correctly whatever the active codepage is, and "chcp 65001" would
rem permanently change the *caller's* console codepage. Nothing is left in
rem the pipe except ASCII produced by this file itself.
rem
rem IMPORTANT: keep THIS FILE 100% ASCII with CRLF endings and no BOM.
rem cmd re-reads batch files by byte offset, so any multi-byte character
rem shifts that offset and the following lines stop parsing.
rem ============================================================
setlocal

set "SCRIPT=%~dp0summarize_text_forAI.py"

rem ---- pick a working interpreter: python first, then the py launcher ----
rem A functional probe, not just "where python": the Microsoft Store stub is
rem on PATH by default and would otherwise be "found" but do nothing.
set "PY="
python -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY (
    py -3 -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PY=py -3"
)
if defined PY goto pyok

echo [ai-summary] ERROR: no usable Python found (tried "python" and "py -3").
echo              Install Python 3 and tick "Add Python to PATH", disable the
echo              "App Execution Alias" python.exe stub, or run
echo              summarize_text_forAI.py in this folder directly.
pause
exit /b 1

:pyok
rem ---- CWD as "drive:\path\" so it can be compared with %~dp0 verbatim ----
for %%A in ("%CD%\ai-summary.sentinel") do set "CUR=%%~dpA"

rem ---- a single existing directory argument means -d (drag and drop) ----
if "%~1"=="" goto nocli
if not "%~2"=="" goto run
set "TARGET=%~1"
if "%TARGET:~-1%"=="\" (
    if not exist "%TARGET%." goto run
    set "TARGET=%TARGET%."
) else (
    if not exist "%TARGET%\." goto run
)
echo [ai-summary] target directory: "%~1"
%PY% "%SCRIPT%" -d "%TARGET%"
set "RC=%ERRORLEVEL%"
goto finish

:nocli
rem ---- plain double-click without -d: Windows makes CWD this tool dir ----
if /i not "%~dp0"=="%CUR%" goto run

echo [ai-summary] You double-clicked this .bat without arguments.
echo              Windows then sets the working directory to the folder
echo              holding this script, so summary.txt would be written
echo              NEXT TO THE TOOL instead of into your project.
echo.
echo Pick one of these instead:
echo    cd /d D:\your\project  ^&^&  ai-summary
echo    ai-summary -d D:\your\project
echo    drag and drop a project folder onto this .bat
echo    add this folder to PATH, then run "ai-summary" inside any project
echo.
echo See README.md in this folder for all options (--help as well).
pause
endlocal
exit /b 2

:run
%PY% "%SCRIPT%" %*
set "RC=%ERRORLEVEL%"

:finish
rem ---- started from the tool dir (double-click): keep the window open ----
if /i not "%~dp0"=="%CUR%" exit /b %RC%
echo.
echo ================ ai-summary finished, exit code %RC% ================
pause
exit /b %RC%
