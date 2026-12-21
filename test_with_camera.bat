@echo off
cd /d "%~dp0"
echo Camera test mode: press Q in the camera window to quit.
python hand_controller.py --show
pause
