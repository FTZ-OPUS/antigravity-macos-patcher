@echo off
rem 从源码启动反重力补丁图形界面（需要 Python 3.9+；优先用最新安装的 Python 3）
cd /d "%~dp0source"
pyw -3 gui_main.py
if errorlevel 1 pause
