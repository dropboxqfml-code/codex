@echo off
setlocal EnableExtensions DisableDelayedExpansion
call "%~dp0RUN_WINDOWS_TEST.cmd" --save-as-compare --edge
exit /b %ERRORLEVEL%
