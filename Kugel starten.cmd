@echo off
rem Kugel starten (ohne Konsolenfenster)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0kugel_app.py"
