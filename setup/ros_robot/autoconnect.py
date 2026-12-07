"""Wait for DJI USB, verify eligible recovery, then exec the sole SDK driver."""
import json
import os
from pathlib import Path
import socket
import sys
import time


def usb_ready():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(('192.168.42.3', 0))
        return True
    except OSError:
        return False


def prepare(session):
    marker = session.mode_file
    recovery_marker = marker.with_name('ros-driver-recovery-original-mode.json')
    if recovery_marker.exists():
        raise RuntimeError('Previous recovery incomplete; inspection required')
    if marker.exists():
        data = json.loads(marker.read_text())
        mode = data.get('original_mode')
        if data.get('auto_recoverable') is not True or type(mode) is not int or not 0 <= mode <= 255:
            raise RuntimeError('SDK marker is not eligible for automatic recovery; inspection required')
        from recover_after_power_cycle import recover
        recover(session)  # Zero-only, mode comparison, full cleanup, then archive; never delete blindly.


def main():
    print('AUTOCONNECT: waiting for DJI USB address 192.168.42.3', flush=True)
    while not usb_ready():
        time.sleep(2)
    from transport import Session
    try:
        prepare(Session(Path(__file__).resolve().parents[1]))
        from lidar_startup import DEVICE, wait
        if DEVICE.exists():
            wait()
    except Exception as error:
        print('AUTOCONNECT BLOCKED: ' + str(error), flush=True)
        return 78
    os.execv(sys.executable, [sys.executable, str(Path(__file__).with_name('driver.py'))])


if __name__ == '__main__':
    sys.exit(main())
