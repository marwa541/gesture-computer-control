# Hand Gesture Controller

Runs in the background. The camera (and its light) stays **off** until you turn it on.

## Turn the camera on
- Say **"computer"**, or
- **double-snap** (two of your recorded snaps within a second), or
- **tap the table 3 times** (three short knocks, a moment apart, works on any table).

The camera turns off 5 seconds after your hand leaves the view.

## While the camera is on
| Gesture | What it does |
|---|---|
| RIGHT hand: pinch thumb + index, move up/down | Lighting (brightness) |
| LEFT hand: pinch thumb + index, move up/down | Sound (volume) |
| RIGHT hand snap | Closes the window you are on |
| LEFT hand snap | Minimizes the window you are on |

## Voice, any time
- **"computer close"**: closes the window you are on.
- **"computer minimize"**: minimizes it.

## Setup (once)
1. Double-click **install.bat**.
2. Double-click **calibrate_snap.bat** and snap 6 times when it says GO. This records what *your*
   snap sounds like, so other sounds (typing, talking, knocks) are ignored. Snaps don't work until you do this.
   Do it again any time to re-record.
3. Double-click **test_with_camera.bat** to try it with the camera view visible.

## Run in the background
Double-click **start_in_background.vbs**. A blue icon appears near the clock.
Right-click it to **Pause**, **Quit**, or tick **Start with Windows** (off unless you tick it).

## Settings (top of `hand_controller.py`)
- `TAP_COUNT`, `TAP_GAP`, `TAP_LOUD` - number, timing and loudness of the table taps.
- `CAMERA_OFF_AFTER` - seconds before the camera turns off (5).
- `SNAP_MATCH` - how closely a sound must match your snap (e.g. 0.8). Leave `None` to use your recording's value.
- `PINCH_GAIN` - how fast volume/light change.
- `hand_controller.log` shows what it heard, e.g. "click sounds 92% like your snap".
