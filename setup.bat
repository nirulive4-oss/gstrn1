@echo off
echo ========================================
echo  GSTR-1 App Setup - Trofeo Solution
echo ========================================
echo.
rem Prefer the Windows "py" launcher; fall back to "python" on PATH.
where py >nul 2>nul && (set "PY=py") || (set "PY=python")
echo Using interpreter: %PY%
echo.
echo Installing Python packages...
%PY% -m pip install -r requirements.txt
echo.
echo Creating database schema...
%PY% tally_xml_to_db.py --schema
echo.
echo ========================================
echo  Setup complete!
echo  Double-click launcher.py to start.
echo ========================================
pause
