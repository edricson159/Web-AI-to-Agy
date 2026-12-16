@echo off
set "TARGET=%USERPROFILE%\.gemini\config\skills\browseread"
if not exist "%TARGET%" mkdir "%TARGET%"
copy /Y "%~dp0skills\browseread\SKILL.md" "%TARGET%\SKILL.md" >nul
copy /Y "%~dp0browseread_cli.py" "%TARGET%\browseread_cli.py" >nul
echo Installed /browseread skill to %TARGET%
pause
