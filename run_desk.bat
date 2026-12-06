@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d C:\Users\DELL\apex-options-desk
python dhan_live_executor.py >> daily_execution.log 2>&1
python dhan_position_manager.py >> daily_execution.log 2>&1