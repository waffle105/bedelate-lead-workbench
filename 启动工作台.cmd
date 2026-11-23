@echo off
chcp 65001 > nul
cd /d "%~dp0"
python "%~dp0workbench_server.py" --lan --open
if errorlevel 1 pause
