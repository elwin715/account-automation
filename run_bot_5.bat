@echo off
TITLE ACC Expenses Bot 5
REM Runs main.py from this script's own folder, wherever the project is placed
set SCRIPT_PATH=%~dp0main.py
python "%SCRIPT_PATH%" --workflow expenses --bot-number 5
TIMEOUT /T 21600
