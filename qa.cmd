@echo off
rem qa.cmd - lets PowerShell and cmd run the same short commands: .\qa ticket PROJ-123
rem Runs the bash launcher "qa" under Git Bash. Deliberately NOT a bare "bash": on Windows that can
rem resolve to System32's WSL launcher, which stalls and fails when no WSL distro is installed.
setlocal
set "QA_GITBASH=%ProgramFiles%\Git\bin\bash.exe"
if defined QA_BASH set "QA_GITBASH=%QA_BASH%"
if not exist "%QA_GITBASH%" (
  echo qa: Git Bash not found at "%QA_GITBASH%". Install Git for Windows, or set QA_BASH to bash.exe. 1>&2
  exit /b 2
)
"%QA_GITBASH%" "%~dp0qa" %*
exit /b %ERRORLEVEL%
