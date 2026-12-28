@echo off
rem Finds Python 3.9 or later on this PC and starts verse_panel.py with it.
cd /d "%~dp0"
set "PY="
call :try py -3
call :try python
if exist "%USERPROFILE%\radioconda\python.exe" if not defined PY set "PATH=%USERPROFILE%\radioconda\Library\bin;%PATH%"
call :try "%USERPROFILE%\radioconda\python.exe"
if not defined PY (
  echo Python 3.9 or later was not found. Install it from https://www.python.org/downloads/ and start again.
  pause
  exit /b 1
)
%PY% verse_panel.py %*
if errorlevel 1 pause
exit /b

:try
if defined PY exit /b 0
%* -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if errorlevel 1 exit /b 0
if not errorlevel 0 exit /b 0
set PY=%*
exit /b 0
