@echo off
rem stile launcher. Canonical bytes: bin/stile.cmd in the stile repo. install.ps1 copies this file and `stile install`
rem writes the same bytes. STILE_PYTHON overrides the interpreter (tests).
setlocal
set "PYTHONPATH=%LOCALAPPDATA%\stile\app\current"
if not defined STILE_PYTHON set "STILE_PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
"%STILE_PYTHON%" -P -m stile %*
exit /b %ERRORLEVEL%
