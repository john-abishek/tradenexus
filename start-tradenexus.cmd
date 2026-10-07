@echo off
rem Double-click to start the TradeNexus live service and dashboard.
rem Keep this window open while the bot should run; close it (or press Ctrl+C) to stop.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo No .venv found. Create it first:  python -m venv .venv  then  .venv\Scripts\pip install -e ".[dev]"
  pause
  exit /b 1
)
title TradeNexus
".venv\Scripts\python.exe" -m tradenexus serve %*
pause
