@echo off
setlocal
cd /d "%~dp0"
if not defined NCLL_BUILD_PYTHON set "NCLL_BUILD_PYTHON=python"
"%NCLL_BUILD_PYTHON%" -m pip install -r requirements-build.txt || exit /b 1
"%NCLL_BUILD_PYTHON%" -m PyInstaller --noconfirm --distpath dist\NCLL_Tracker --workpath build NCLL_Tracker.spec || exit /b 1
if not exist "dist\NCLL_Tracker\config" mkdir "dist\NCLL_Tracker\config" || exit /b 1
if not exist "dist\NCLL_Tracker\config\search_grid_3900.csv" copy /b "config\search_grid_3900.csv" "dist\NCLL_Tracker\config\search_grid_3900.csv" || exit /b 1
"%NCLL_BUILD_PYTHON%" -c "from pathlib import Path; from ncll_tracker.workflow import validated_grid; validated_grid(Path('dist/NCLL_Tracker'))" || exit /b 1
if not exist "dist\NCLL_Tracker\config\settings.json" copy /b "config\settings.json" "dist\NCLL_Tracker\config\settings.json" || exit /b 1
copy /y "DISTRIBUTION_README.txt" "dist\NCLL_Tracker\README.txt" >nul || exit /b 1
