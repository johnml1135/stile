@echo off
rem stile launcher. Canonical bytes: bin/stile.cmd in the stile repo. install.ps1 copies this file and `stile install`
rem writes the same bytes. STILE_PYTHON overrides the interpreter (tests).
setlocal
rem agy runs this before every model call: start no Python while no warning waits for any conversation
if "%~1 %~2"=="hook pre-invocation" if not exist "%LOCALAPPDATA%\stile\state\guard\agy-warnings\*.jsonl" (
    echo {}
    exit /b 0
)
set "PYTHONPATH=%LOCALAPPDATA%\stile\app\current"
if not defined STILE_PYTHON set "STILE_PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
"%STILE_PYTHON%" -P -m stile %*
exit /b %ERRORLEVEL%
