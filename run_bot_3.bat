@echo off
TITLE ACC Daily Bot 3
REM Runs main.py from this script's own folder, wherever the project is placed
set SCRIPT_PATH=%~dp0main.py
python "%SCRIPT_PATH%" --workflow daily --bot-number 3
TIMEOUT /T 21600
