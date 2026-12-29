@echo off
rem Weekly net cash screener for netcash.html (Saturday, after margin_weekly)
cd /d C:\Users\ichik\Documents\minervini
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
echo [%date% %time%] netcash start >> netcash_log.txt
python -X utf8 netcash_screen.py >> netcash_log.txt 2>&1
echo [%date% %time%] netcash end >> netcash_log.txt
