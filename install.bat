@echo off
cd /d "%~dp0"
rem opencv-python clashes with the opencv-contrib-python that mediapipe uses
python -m pip uninstall -y opencv-python
python -m pip install -r requirements.txt
python -m pip install --force-reinstall --no-deps opencv-contrib-python
pause
