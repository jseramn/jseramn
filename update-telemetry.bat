@echo off
cd /d "%~dp0"
python scripts\publish_telemetry.py %*
exit /b %ERRORLEVEL%
