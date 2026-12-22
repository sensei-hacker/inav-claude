#!/usr/bin/env python3
"""
RTH remaining-flight-time estimator on a REAL FC (GFH7) via MSP_SIMULATOR (v3) HITL,
with a synthetic kinematic plant that injects a KNOWN vertical wind.

Re-uses claude/developer/scripts/testing/inav/sitl/hitl_msp_serial.py (single-owner
serial thread rule: this script's PlantSender subclasses HitlSender and is the ONLY
thing touching the port while running; it also polls MSP2_INAV_DEBUG itself).

Plant: airspeed vector = V * h(psi, theta), ground velocity = V*h + wind.  The attitude
sent to the FC is the attitude of h, so the FC's wind estimator (wind_estimator.c,
turning flight -> eq. 6-12) sees exactly what it would see in a real wind.
Vertical wind +up in the plant.  A level, constantly turning flight (25 deg/s) is
used; vertical ground speed then equals the injected updraft.

Writes CSV rows (t, phase, true wind, debug[0..7], arming flags) to the path given.
"""
import csv
import math
import os
import struct
import sys
import time

sys.path.insert(0, "/home/raymorris/Documents/planes/inavflight/claude/developer/scripts/testing/inav/sitl")
from hitl_msp_serial import (  # noqa: E402
    MspSerialClient, HitlState, HitlSender, check_connection, connect_with_retry,
    exit_cli_if_stuck, wait_for_gyro_calibration, wait_armable, arm, safe_shutdown,
    latlon_from_ne, FLAG_ARMED, MSP_REBOOT, MSP_SET_RAW_RC,
)

MSP2_INAV_DEBUG = 0x2019
HITL_ENABLE, HITL_BATT, HITL_MUTE, HITL_NEWGPS, HITL_CURRENT = 1, 1 << 1, 1 << 2, 1 << 4, 1 << 10

V_AIR = 15.0          # m/s, = nav_fw_cruise_speed 1500
YAW_RATE = 25.0       # deg/s constant circle
G = 9.80665
ALT0_CM = 100000      # start 1000 m MSL (baro/GPS consistent)
PITCH_SIGN = float(os.environ.get("PITCH_SIGN", "1"))   # attitude.pitch = sign * nose-up angle
AMPS_DA = 80          # 8.0 A

# (name, duration_s, wup_start, wup_end, theta_up_deg, yaw_rate_dps, {setting: bytes})
def phases(scale=1.0):
    if os.environ.get("PLAN") == "diag":
        return [("climbout", 10, 0, 0, 19.47, 0, {}), ("diag_base", 70, 0, 0, 0, YAW_RATE, {}),
                ("diag_up", 60, 3.0, 3.0, 0, YAW_RATE, {})]
    s = lambda d: d * scale
    th_climb = math.degrees(math.asin(5.0 / V_AIR))
    return [
        ("climbout",        s(10), 0, 0, th_climb, 0, {}),
        ("1_baseline",      s(80), 0, 0, 0, YAW_RATE, {}),
        ("pitchcheck_up8",  s(30), 0, 0, 8, YAW_RATE, {}),
        ("pitchcheck_lvl",  s(15), 0, 0, 0, YAW_RATE, {}),
        ("2_updraft_ramp",  s(10), 0, 3.0, 0, YAW_RATE, {}),
        ("2_updraft_hold",  s(70), 3.0, 3.0, 0, YAW_RATE, {}),
        ("4_recover_ramp",  s(5), 3.0, 0, 0, YAW_RATE, {}),
        ("4_recover_hold",  s(60), 0, 0, 0, YAW_RATE, {}),
        ("3_down_ramp",     s(30), 0, -6.0, 0, YAW_RATE, {}),
        ("3_down_hold",     s(50), -6.0, -6.0, 0, YAW_RATE, {}),
        ("back_ramp",       s(30), -6.0, 0, 0, YAW_RATE, {}),
        ("back_hold",       s(20), 0, 0, 0, YAW_RATE, {}),
        ("5_up_ramp",       s(15), 0, 3.0, 0, YAW_RATE, {}),
        ("5_up_hold_ON",    s(40), 3.0, 3.0, 0, YAW_RATE, {}),
        ("5_up_hold_OFF",   s(30), 3.0, 3.0, 0, YAW_RATE, {"osd_estimations_wind_compensation": b"\x00"}),
        ("5_up_hold_ON2",   s(20), 3.0, 3.0, 0, YAW_RATE, {"osd_estimations_wind_compensation": b"\x01"}),
    ]


def pack_v3(gps_new, fix, sats, lat, lon, alt_cm, speed_cms, course_dd, vn, ve, vd,
            roll_dd, pitch_dd, yaw_dd, acc, gyro, baro_pa):
    flags = HITL_ENABLE | HITL_BATT | HITL_MUTE | HITL_CURRENT | (HITL_NEWGPS if gps_new else 0)
    p = struct.pack("<BH", 3, flags)
    p += struct.pack("<BBiiihhhhh", fix, sats, lat, lon, alt_cm, speed_cms, course_dd, vn, ve, vd)
    p += struct.pack("<hhh", roll_dd, pitch_dd, yaw_dd)
    p += struct.pack("<hhh", *acc)
    p += struct.pack("<hhh", *gyro)
    p += struct.pack("<I", int(baro_pa))
    p += struct.pack("<hhh", 0, 0, 0)               # mag (sensor none)
    p += struct.pack("<HH", 0xFFFF, AMPS_DA)        # rangefinder none, current
    p += struct.pack("<8H", *([1500] * 8))          # sim RC ignored (no HITL_SIM_RC_INPUT)
    p += struct.pack("<H", 1000)
    return p


class PlantSender(HitlSender):
    def __init__(self, msp, state, plan, writer):
        super().__init__(msp, state)
        self.plan = plan
        self.writer = writer
        self.mode = "ground"
        self.phase_name = "ground"
        self.done = False
        self.t0_flight = None
        self.psi = 0.0
        self.x = self.y = 0.0
        self.alt_cm = float(ALT0_CM)
        self.phase_idx = -1
        self.dbg = [0] * 8
        self.ana = (0,) * 6
        self.wind = (0, 0, 0)
        self.set_fail = 0
        self.rows = 0

    def start_flight(self):
        self.mode = "flying"
        self.t0_flight = time.perf_counter()

    def _phase_at(self, tf):
        acc_t = 0.0
        for i, ph in enumerate(self.plan):
            if tf < acc_t + ph[1]:
                return i, tf - acc_t
            acc_t += ph[1]
        return None, None

    def _loop(self):
        last = time.perf_counter()
        last_gps = 0.0
        last_dbg = 0.0
        while self.running:
            t0 = time.perf_counter()
            dt = min(t0 - last, 0.05)
            last = t0
            wup = 0.0
            theta = 0.0
            ymega = 0.0
            if self.mode == "flying":
                tf = t0 - self.t0_flight
                idx, tph = self._phase_at(tf)
                if idx is None:
                    self.done = True
                    self.mode = "ground_hold"
                    self.phase_name = "end"
                else:
                    ph = self.plan[idx]
                    if idx != self.phase_idx:
                        self.phase_idx = idx
                        self.phase_name = ph[0]
                        for k, v in ph[6].items():
                            try:
                                self.msp.set_setting(k, v)
                                print(f"  [phase {ph[0]}] set {k} = {v!r} OK", flush=True)
                            except Exception as e:  # noqa
                                self.set_fail += 1
                                print(f"  [phase {ph[0]}] set {k} FAILED: {e}", flush=True)
                    frac = tph / ph[1] if ph[1] > 0 else 1.0
                    wup = ph[2] + (ph[3] - ph[2]) * frac
                    theta = math.radians(ph[4])
                    ymega = ph[5]
            if self.mode in ("flying",):
                self.psi += math.radians(ymega) * dt
                h = (math.cos(theta) * math.cos(self.psi), math.cos(theta) * math.sin(self.psi), math.sin(theta))
                gn, ge, gu = V_AIR * h[0], V_AIR * h[1], V_AIR * h[2] + wup
            else:
                gn = ge = gu = 0.0
            self.x += gn * dt
            self.y += ge * dt
            self.alt_cm += gu * 100 * dt
            self.true_wup = wup
            lat, lon = latlon_from_ne(self.x, self.y)
            spd = math.hypot(gn, ge) * 100
            course = (math.degrees(math.atan2(ge, gn)) % 360) * 10
            alt_m = self.alt_cm / 100.0
            baro_pa = 101325.0 * (1 - alt_m / 44330.0) ** 5.255
            roll = math.atan(V_AIR * math.radians(ymega) / G) if self.mode == "flying" else 0.0
            yaw_dd = int((math.degrees(self.psi) % 360) * 10) if self.mode == "flying" else 0
            gps_new = (t0 - last_gps) >= 0.1
            if gps_new:
                last_gps = t0
            payload = pack_v3(gps_new, 3 if self.mode != "x" else 0, 12, lat, lon, int(self.alt_cm),
                              int(spd), int(course), int(gn * 100), int(ge * 100), int(-gu * 100),
                              int(math.degrees(roll) * 10), int(PITCH_SIGN * math.degrees(theta) * 10), yaw_dd,
                              (0, 0, int(1000 / max(0.3, math.cos(roll)))),
                              (0, 0, int(ymega * 16)), baro_pa)
            s = self.state.snapshot()
            try:
                self.msp.simulator(payload)
                self.msp.send_rc(s["rc"])
                self.tick_count += 1
                if self.tick_count % 20 == 0:
                    af = self.msp.arming_flags()
                    mf = self.msp.flight_mode_flags()
                    with self._status_lock:
                        self._arming_flags, self._flight_mode_flags, self._have_status = af, mf, True
                if t0 - last_dbg >= 0.25:
                    last_dbg = t0
                    p = self.msp.request(MSP2_INAV_DEBUG)
                    self.dbg = list(struct.unpack("<8i", p[:32]))
                    a = self.msp.request(0x2002)
                    wv = self.msp.request(0x2231)
                    self.wind = struct.unpack_from("<HHB", wv, 0)  # speed cm/s, angle deg, valid
                    self.ana = struct.unpack_from("<BHHIIII", a, 0)[1:]  # vbat cV, amps cA, power, mAh, mWh, remaining
                    self.writer.writerow([f"{t0 - (self.t0_flight or t0):.2f}", self.phase_name,
                                          f"{wup:.2f}", f"{self.alt_cm/100:.1f}"] + self.dbg + list(self.ana) + list(self.wind)
                                         + [f"0x{self._arming_flags:X}", f"{dt*1000:.1f}"])
                    self.rows += 1
            except (IOError, ConnectionError, OSError, TimeoutError, struct.error) as e:
                self.fail_count += 1
                self.last_exc = e
            rem = 0.008 - (time.perf_counter() - t0)
            if rem > 0:
                time.sleep(rem)


def main():
    scale = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0
    out_csv = sys.argv[1] if len(sys.argv) > 1 else "hitl2_run.csv"
    port = check_connection("/dev/ttyACM0")
    # check_connection leaves FC possibly rebooted from CLI exit; wait and reconnect
    time.sleep(4.0)
    msp = connect_with_retry(port)
    print("  connected; waiting for boot gyro calibration (no HITL traffic)")
    wait_for_gyro_calibration(3.5)
    print("  firmware settings (runtime only, not saved):")
    msp.set_setting("nav_rth_altitude", struct.pack("<H", 60000)); print("    nav_rth_altitude = 60000")
    msp.set_setting("battery_capacity_unit", b"\x01"); print("    battery_capacity_unit = MWH")
    msp.set_setting("battery_capacity", struct.pack("<I", 60000)); print("    battery_capacity = 60000")
    msp.set_setting("osd_estimations_wind_compensation", b"\x01"); print("    osd_estimations_wind_compensation = ON")
    msp.set_setting("debug_mode", struct.pack("<B", 8)); print("    debug_mode = 8 (REM_FLIGHT_TIME, verify)")
    state = HitlState()
    f = open(out_csv, "w", newline="")
    w = csv.writer(f)
    w.writerow(["t", "phase", "true_wup_mps", "alt_m", "d0_alt_change_cm", "d1_dist_home_cm", "d2_rth_speed_cms",
                "d3_horiz_wind_cms", "d4_vwind_raw_cms", "d5_vwind_after_discount_cms", "d6_energy_or_err_x1000",
                "d7_time_s", "vbat_cV", "amps_cA", "power", "mAh", "mWh", "remaining_cap", "wind_hspeed_cms", "wind_angle_deg", "wind_valid", "arming_flags", "dt_ms"])
    sender = PlantSender(msp, state, phases(scale), w)
    sender.start()
    rc = 1
    try:
        sender.wait_for_status()
        fl = wait_armable(sender)
        print(f"  armable, flags=0x{fl:X}")
        arm(state, sender)
        print("  ARMED")
        time.sleep(2.0)
        sender.start_flight()
        total = sum(p[1] for p in sender.plan)
        t_start = time.time()
        while not sender.done and time.time() - t_start < total + 30:
            time.sleep(5)
            print(f"  t={time.time()-t_start:5.0f}s phase={sender.phase_name:16s} dbg={sender.dbg} fails={sender.fail_count} flags=0x{sender.get_arming_flags():X}", flush=True)
        rc = 0 if sender.done else 2
    finally:
        safe_shutdown(sender, state)
        f.flush(); f.close()
        print(f"  rows={sender.rows} send failures={sender.fail_count} last_exc={sender.last_exc} set_fail={sender.set_fail}")
        try:
            msp.request(MSP_REBOOT, timeout=2.0)
        except Exception:
            pass
    return rc


if __name__ == "__main__":
    sys.exit(main())
