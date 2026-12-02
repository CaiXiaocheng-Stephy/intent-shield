@echo off
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  python -m venv .venv
) else (
  py -3 -m venv .venv
)
if errorlevel 1 goto fail
call .venv\Scripts\activate.bat
python -m pip install -r requirements.txt
if errorlevel 1 goto fail
python app.py
pause
exit /b
:fail
 echo Setup failed. Please install Python 3.10+ and check the terminal message.
 pause
 exit /b 1
