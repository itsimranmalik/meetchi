@echo off
rem Double-click to open HDD Recover. It asks for Administrator permission itself.
cd /d "%~dp0"
where pyw >nul 2>nul && (start "" pyw -3 "%~dp0hdd_recover.py" & exit /b)
where pythonw >nul 2>nul && (start "" pythonw "%~dp0hdd_recover.py" & exit /b)
echo Python is not installed.
echo Either download HDD-Recover-Windows.zip from the project's Releases page,
echo or install Python from https://www.python.org/downloads/ and run this again.
pause
