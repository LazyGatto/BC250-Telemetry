#!/usr/bin/env python3
"""Extra cooling/temperature collector. No third-party Python dependencies.

The main apu_telemetry daemon (C++) owns /run/apu_telemetry.json and its
PMIC/hwmon readings; it deliberately does not know about the Arctic Fan
Controller's three radiator fans or the nct6686 VRM-MOS temperature. This
separate daemon fills that gap, writing /run/apu_telemetry_extra.json every
2 seconds. web/server.py merges that file into the served /api/telemetry
snapshot, so nothing here touches the main daemon's output.

It runs as root: the /run file and the sysfs pwm writes both need it.
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HWMON_ROOT = Path('/sys/class/hwmon')
OUTPUT = Path('/run/apu_telemetry_extra.json')
POLL_SECONDS = 2

# The BC-250's amdgpu edge sensor (hwmon temp1_input) is dead and always reads
# 0 — which the Kyty performance overlay, MangoHud and friends then display as
# "GPU 0 C". The cyan-skillfish governor fixes the same class of problem for
# gpu_metrics with a bind mount, so do the same here: keep a live file with the
# GPU VRM temperature and bind-mount it over the dead sysfs node.
EDGE_FILE = Path('/dev/shm/bc250_edge_temp')
EDGE_FAIL_LIMIT = 5  # consecutive bad VRM reads before reporting 0 C again
STOP = False

# Arctic Fan Controller pwm channels sit at the factory ~40% duty. Reading a
# pwmN file returns the driver's cached (last written) value, which is 0 right
# after a driver load even though the hardware runs at ~40%. Write 102 once at
# startup so every later cache read reports the real duty instead of 0.
SYNC_PWM = 102

STOP = False


def _signal_handler(*_):
    # The main loop polls STOP on every tick; a plain flag keeps shutdown to a
    # single clean write rather than a mid-write interruption.
    global STOP
    STOP = True


# Look the hwmon up by its name file, not its number: hwmon0/hwmon1/... are
# assigned by load order and shift between boots, so only the name is stable.
def find_hwmon(name):
    if not HWMON_ROOT.is_dir():
        return None
    for entry in HWMON_ROOT.iterdir():
        try:
            if entry.joinpath('name').read_text().strip() == name:
                return entry
        except OSError:
            continue
    return None


def read_int(path):
    try:
        value = int(Path(path).read_text().strip())
        return value if value >= 0 else None
    except (OSError, ValueError):
        return None


def read_temp_c(path):
    # hwmon temperatures are millidegrees; missing file reads as -1 (skip it).
    raw = read_int(path)
    return round(raw / 1000.0, 1) if raw is not None else None


def pwm_pct(path):
    # 0-255 duty -> integer percent.
    raw = read_int(path)
    return round(raw * 100 / 255) if raw is not None else None


def edge_mounted(target):
    # Is the fake edge file already bind-mounted over this sysfs node?
    try:
        with open('/proc/self/mounts') as mounts:
            for line in mounts:
                fields = line.split()
                if len(fields) >= 2 and fields[1] == str(target):
                    return True
    except OSError:
        pass
    return False


def ensure_edge_mount(amdgpu_dir):
    # Bind-mount the live file over the dead sensor. Idempotent: /proc/mounts
    # is checked first, so a repeated mount attempt is skipped.
    target = amdgpu_dir.joinpath('temp1_input') if amdgpu_dir else None
    if target is None or not target.exists() or edge_mounted(target):
        return
    result = subprocess.run(
        ['mount', '--bind', str(EDGE_FILE), str(target)],
        capture_output=True, text=True)
    if result.returncode != 0:
        print(f'extra telemetry: edge bind-mount failed: {result.stderr.strip()}',
              file=sys.stderr)


def unmount_edge(amdgpu_dir):
    # On shutdown remove the mount so the dead node is not left serving a
    # stale temperature from a file nobody updates any more.
    target = amdgpu_dir.joinpath('temp1_input') if amdgpu_dir else None
    if target is not None and edge_mounted(target):
        subprocess.run(['umount', str(target)],
                       capture_output=True, text=True)


def update_edge_temperature(vrm_dir):
    # Feed the fake edge file from the GPU VRM sensor and keep the bind mount
    # alive. Returns the number of consecutive failed VRM reads (for the
    # caller's stop-after-N-failures honesty fallback).
    raw = read_int(vrm_dir.joinpath('temp2_input')) if vrm_dir else None
    if raw is None:
        return None
    try:
        EDGE_FILE.write_text(str(raw))
    except OSError as error:
        print(f'extra telemetry: cannot write {EDGE_FILE}: {error}', file=sys.stderr)
        return None
    ensure_edge_mount(find_hwmon('amdgpu'))
    return raw


def sync_arctic_pwm(arctic_dir):
    # One-time: prime the pwm cache to the factory duty so reads are honest.
    try:
        for channel in (1, 2, 3):
            pwm = arctic_dir.joinpath(f'pwm{channel}')
            if pwm.exists():
                pwm.write_text(str(SYNC_PWM))
    except OSError:
        # Not fatal: a failed prime just means an honest 0 read this boot.
        pass


def build_snapshot():
    arctic_dir = find_hwmon('arctic_fan')
    nct_dir = find_hwmon('nct6686')

    arctic = []
    vrm_rpm = None
    vrm_pwm = None
    if arctic_dir is not None:
        # Channel 3 is the VRM/backplate fan (the other two are the radiator).
        for channel in (1, 2, 3):
            rpm = read_int(arctic_dir.joinpath(f'fan{channel}_input'))
            pwm = pwm_pct(arctic_dir.joinpath(f'pwm{channel}'))
            arctic.append({'channel': channel, 'rpm': rpm, 'pwm_pct': pwm})
            if channel == 3:
                vrm_rpm = rpm
                vrm_pwm = pwm

    return {
        'cooling': {
            'vrm_fan_rpm': vrm_rpm,
            'vrm_fan_pwm_pct': vrm_pwm,
            'arctic': arctic,
        },
        'extra_temps': {
            # temp3_input is the nct6686 "VRM MOS" channel; temp2 is "System".
            'vrm_mos_c': read_temp_c(nct_dir.joinpath('temp3_input')) if nct_dir else None,
            'nct_system_c': read_temp_c(nct_dir.joinpath('temp2_input')) if nct_dir else None,
        },
    }


def write_snapshot(data):
    # Atomic like the main daemon: never expose a half-written file to readers.
    temporary = OUTPUT.with_suffix('.tmp')
    with temporary.open('w') as output:
        json.dump(data, output, allow_nan=False)
        output.write('\n')
    temporary.chmod(0o644)
    os.replace(temporary, OUTPUT)


def main():
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _signal_handler)

    # Prime the fan duty once, before the first published snapshot, so the very
    # first reading already reflects the real (non-zero) duty.
    arctic_dir = find_hwmon('arctic_fan')
    if arctic_dir is not None:
        sync_arctic_pwm(arctic_dir)

    print(f'extra telemetry: writing {OUTPUT} every {POLL_SECONDS}s')
    edge_fails = 0
    try:
        while not STOP:
            try:
                write_snapshot(build_snapshot())
            except Exception as error:
                # One bad tick must not kill the collector; the next tick, or
                # the main daemon's own snapshot, still serves the dashboard.
                print(f'extra telemetry: tick failed: {error}', file=sys.stderr)
            # Dead-edge replacement: publish the live GPU VRM temperature under
            # the amdgpu edge node. After EDGE_FAIL_LIMIT bad reads in a row,
            # report 0 C again instead of a stale value.
            fail = update_edge_temperature(find_hwmon('bc250_vrm')) is None
            edge_fails = edge_fails + 1 if fail else 0
            if edge_fails == EDGE_FAIL_LIMIT:
                try:
                    EDGE_FILE.write_text('0')
                except OSError:
                    pass
            time.sleep(POLL_SECONDS)
    finally:
        unmount_edge(find_hwmon('amdgpu'))
        print('extra telemetry: stopped')


if __name__ == '__main__':
    main()
