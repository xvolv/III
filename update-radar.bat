@echo off
title Company Radar update
cd /d "%~dp0"
python -m radar morning %*
echo.
pause
