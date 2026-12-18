@echo off
rem Double-click to open Meetchi. It asks for Administrator permission itself.
cd /d "%~dp0"
where pyw >nul 2>nul && (start "" pyw -3 "%~dp0meetchi.py" & exit /b)
where pythonw >nul 2>nul && (start "" pythonw "%~dp0meetchi.py" & exit /b)
echo Python is not installed.
echo Either download Meetchi-Windows.zip from the project's Releases page,
echo or install Python from https://www.python.org/downloads/ and run this again.
pause
