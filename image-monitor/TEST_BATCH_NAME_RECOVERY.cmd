@echo off
setlocal EnableExtensions DisableDelayedExpansion
call "%~dp0RUN_WINDOWS_TEST.cmd" --batch-name-recovery
exit /b %ERRORLEVEL%
