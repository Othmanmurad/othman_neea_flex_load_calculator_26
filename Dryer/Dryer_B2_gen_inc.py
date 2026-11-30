# -*- coding: utf-8 -*-
"""
FLC INC (shed) test, motor-only version. Every dryer cycle runs at a flat AVG_KW (same energy as the schedule,
the element cycling on/off). Two ways to give reduction, both picked by the normal dispatch logic:
  - DEFER: a cycle that is due to start during the event waits (full baseline power counts as reduction) and
    starts after the event, released in groups.
  - SHED: a running dryer drops to SHED_FRACTION * RATED_KW, set by the level (SHED 0.5, CP 0.25, GE 0.1 = motor only).
    Every minute in shed is added to the end of the cycle, so the clothes still get dried.
Reduction = baseline - controlled, held at a target during the event. Dryers can't load up.
"""

import os
import json
import math
import copy
import random
import shutil
import tempfile
import threading
import datetime as dt
import concurrent.futures
from pathlib import Path

import pandas as pd
import ochre
from ochre import Dwelling
from ochre.utils.schedule import ALL_SCHEDULE_NAMES
from run_context import save_filename, save_input_folder

#########################################
# PATHS (same in every B file)
#########################################

WORKING_DIR = os.path.dirname(os.path.abspath(__file__))
WEATHER_FILE = os.path.join(WORKING_DIR, "Weather", "USA_OR_Portland.Intl.AP.726980_TMY3.epw")
METADATA_FILE = os.path.join(WORKING_DIR, "..", "HPWH", "Metadata", "OR_upgrade9.csv")
XML_NAME = "home.xml"
SCHEDULE_NAME = "in.schedules.csv"

#########################################
# USER SETTINGS
#########################################

# Test name; each test gets its own folder in Ready_data.
filename = os.environ.get('OCHRE_FILENAME', 'FLC_Dryer_INC_Motor')
PIPELINE = "FLC_Dryer_INC"
LOAD_NAME = "Dryer"

# Input folder with every home of the fleet.
INPUT_FOLDER = "All Input Files"
MAX_HOMES = int(os.environ.get('FLC_MAX_HOMES', 0))  # 0 = every home; a small number for a quick test

# Day 1 is warm-up, the event happens on day 2.
START = dt.datetime(2018, 1, 11, 0, 0)
DURATION_DAYS = 2
T_RES = int(os.environ.get('OCHRE_TIMESTEP_MIN', 1))  # minutes

# Event start time, length, and the reduction target (kW, positive) with its tolerance band.
if 'reserve_event' not in globals():
    reserve_event = {
        'dispatch_time': os.environ.get('OCHRE_DISPATCH_TIME', '14:00'),
        'duration': float(os.environ.get('OCHRE_DURATION_HR', 1.0)),
    }
TARGET_KW = float(os.environ.get('OCHRE_TARGET_REDUCTION_KW', 5.0))
BAND_KW = float(os.environ.get('OCHRE_BAND_KW', 2.0))  # one dryer moves 1.2-3.2 kW (shed by level, or deferred)
SIGN = -1  # fleet change = SIGN * (controlled - baseline), positive when the fleet is doing its job

# Control level sent to dispatched units: "SHED", "CP" or "GE".
LEVEL = os.environ.get('OCHRE_LEVEL', 'SHED')

# Dispatch settings (same logic as the HPWH tests; each unit's expected change comes from its own baseline power).
RAMP_STEPS = max(1, round(3 / T_RES))  # a new unit counts as "pending" for this many steps
RAMP_BATCH_SIZE = 10 ** 6               # no cap on ramp batches, only the spacing below
RAMP_BATCH_SPACING_MIN = 1
MAX_ADMISSIONS_SAFETY_CAP = 20   # max units dispatched per step after the ramp
ALLOW_OVERSHOOT_RELEASE = True   # above the band, park some active units
RELEASE_GROUP_SIZE = 20          # after the event, units go back to idle in groups of this size
RELEASE_GROUP_SPACING_MIN = 15   # minutes between release groups

#########################################
# DERIVED VALUES (same in every B file)
#########################################

INPUT_DIR = os.path.join(WORKING_DIR, INPUT_FOLDER, "bldg")
RESULTS_DIR = os.path.join(WORKING_DIR, "Ready_data", filename)
DT = dt.timedelta(minutes=T_RES)

EVENT_DATE = (START + dt.timedelta(days=DURATION_DAYS - 1)).date()
dispatch_t = pd.to_datetime(f"{EVENT_DATE} {reserve_event['dispatch_time']}")
event_end = dispatch_t + pd.Timedelta(hours=reserve_event['duration'])


def f_to_c(temp_f):
    return (temp_f - 32) * 5 / 9


def f_to_c_delta(delta_f):
    return delta_f * 5 / 9


def metadata_homes(column, values):
    """Home IDs (e.g. 'bldg0000062') whose ResStock metadata column has one of these values."""
    df = pd.read_csv(METADATA_FILE, usecols=["bldg_id", column], low_memory=False)
    return {f"bldg{int(b):07d}" for b in df.loc[df[column].isin(values), "bldg_id"]}

#########################################
# DEVICE SETTINGS (the part that differs between loads)
#########################################

POWER = "Clothes Dryer Electric Power (kW)"
STATE_LOG_COL = "Dryer Cycle Minutes Left (min)"
SAVE_COLS = ["Time", "Total Electric Power (kW)", POWER]
# Homes with an electric dryer in the ResStock metadata.
HOME_IDS = metadata_homes("in.clothes_dryer", ["Electric"])
ON_KW = 0.1  # a dryer counts as running when its power is above this

# Every dryer gets the same rating; OCHRE then uses it instead of the ResStock annual kWh.
AVG_KW = 3.2                           # normal cycle power (element cycling), from the first INC motor test
RATED_KW = 4.0                         # element power
# Power during the event as a fraction of RATED_KW, per level. GE leaves only the drum motor on.
LEVELS = {"SHED": 0.5, "CP": 0.25, "GE": 0.1}
SHED_FRACTION = LEVELS[LEVEL]
SHED_KW = SHED_FRACTION * RATED_KW     # SHED 2.0, CP 1.0, GE 0.4 kW
MAX_SHED_MIN = 30                # total shed minutes allowed per cycle (over every shed of that cycle)
REST_MIN = 10                    # a parked dryer runs at full power at least this long before it is shed again
MIN_ACTIVE_BEFORE_PARK_MIN = 5   # a dispatched dryer isn't parked for overshoot before this
RESPONSE_MIN_S = 0  # no response time given for dryers
RESPONSE_MAX_S = 0

EQUIPMENT_ARGS = {"Clothes Dryer": {"Max Electric Power (W)": RATED_KW * 1000}}
DWELLING_ARGS = {}
BASELINE_CTRL = {}                                     # baseline = the dryer cycles from the home's schedule
SHED_CTRL = {"Clothes Dryer": {"P Setpoint": SHED_KW}}  # reduced power for the level
CONFIG_EXTRA = {"avg_kw": AVG_KW, "rated_kw": RATED_KW, "shed_fraction": SHED_FRACTION, "shed_kw": SHED_KW, "flat_cycles": True, "defer_starting_cycles": True,
                "cycle_extended_by_shed_time": True, "max_shed_min": MAX_SHED_MIN, "rest_min": REST_MIN,
                "min_active_before_park_min": MIN_ACTIVE_BEFORE_PARK_MIN}
CACHE_NAME = "FLC_Dryer_Motor_Avg"  # same baseline as Dryer_B1_gen_dec.py (flat AVG_KW cycles, no control)


#########################################
# DEVICE RULES (how a unit is controlled, dispatched and released)
#########################################

def get_device(dwelling):
    return dwelling.equipment.get("Clothes Dryer")


def flatten_cycles(dev):
    """Every cycle runs at AVG_KW with the same energy as the schedule, kept equal to the schedule's.
    OCHRE would otherwise average the partly-on first and last 15-min steps over the whole cycle (~2.9 kW)."""
    ev = dev.all_events
    hours = (ev["end_time"] - ev["start_time"]).dt.total_seconds() / 3600
    minutes = (ev["power"] * hours / AVG_KW * 60 / T_RES).round().clip(lower=1) * T_RES
    ev["end_time"] = ev["start_time"] + pd.to_timedelta(minutes, unit="min")
    ev["power"] = AVG_KW
    if "duration" in ev:
        ev["duration"] = ev["end_time"] - ev["start_time"]
    if "energy" in ev:
        ev["energy"] = AVG_KW * minutes / 60
    dev.event_start = ev.loc[dev.event_index, "start_time"]
    dev.event_end = ev.loc[dev.event_index, "end_time"]
    if dev.in_event:
        dev.p_setpoint = AVG_KW


def running(u):
    return u["dev"].in_event


def cycle_due(u, t):
    """The home's next cycle should be running now but hasn't started (a deferral candidate)."""
    dev = u["dev"]
    return not dev.in_event and dev.event_start <= pd.Timestamp(t) < dev.event_end


def cycle_info(u):
    """Per-cycle counters, reset when the home moves on to its next cycle."""
    info = u["info"]
    if info.get("cycle") != u["dev"].event_index:
        info.update(cycle=u["dev"].event_index, shed_total=0, last_shed_t=None)
    return info


def state_value(u, t):
    """Minutes left in the current cycle (0 when idle)."""
    if not running(u):
        return 0.0
    return (u["dev"].event_end - pd.Timestamp(t)).total_seconds() / 60


def expected_kw(u, t, base_p):
    """Expected reduction if dispatched now: deferring removes the whole baseline power, shedding all but the motor."""
    return max(0.0, base_p if not running(u) else base_p - SHED_KW)


def on_start(u, t):
    u["info"]["mode"] = "shed" if running(u) else "defer"
    u["info"]["active_since"] = pd.Timestamp(t)
    cycle_info(u)


def push_cycle(dev, start_by, end_by):
    """Moves the current cycle's start/end later; if it now runs into the home's next cycle, that cycle moves too."""
    dev.event_start += start_by
    dev.event_end += end_by
    dev.all_events.loc[dev.event_index, "start_time"] = dev.event_start
    dev.all_events.loc[dev.event_index, "end_time"] = dev.event_end
    nxt = dev.event_index + 1
    if nxt < len(dev.all_events):
        overlap = dev.event_end - dev.all_events.loc[nxt, "start_time"]
        if overlap > pd.Timedelta(0):
            dev.all_events.loc[nxt:, ["start_time", "end_time"]] += overlap


def control(u, state, t):
    """DEFER: the due cycle waits one more step. SHED: motor only, cycle end one step later.
    After a shed: the cycle's own power again."""
    dev, info, t = u["dev"], u["info"], pd.Timestamp(t)
    if state == "active":
        if info["mode"] == "defer" and not running(u):
            wait = t + DT - dev.event_start  # the cycle now starts next step at the earliest
            if wait > pd.Timedelta(0):
                push_cycle(dev, wait, wait)
            return BASELINE_CTRL
        if info["mode"] == "shed" and running(u):
            ci = cycle_info(u)
            ci["shed_total"] += T_RES
            ci["last_shed_t"] = t
            info["restore"] = True
            push_cycle(dev, pd.Timedelta(0), DT)
            return SHED_CTRL
    if info.pop("restore", False) and running(u):
        return {"Clothes Dryer": {"P Setpoint": dev.all_events.loc[dev.event_index, "power"]}}
    return BASELINE_CTRL


def limit_reached(u, t):
    if u["info"]["mode"] == "defer":
        return "started" if running(u) else None  # a deferred cycle waits until it is released
    if not running(u):
        return "cycle_end"
    return "max_shed" if cycle_info(u)["shed_total"] >= MAX_SHED_MIN else None


def can_shed(u, t):
    return running(u) and cycle_info(u)["shed_total"] < MAX_SHED_MIN


def can_start_fresh(u, t, base_p):
    return base_p > ON_KW and (cycle_due(u, t) or can_shed(u, t))


def can_recycle(u, t, base_p):
    """A parked dryer can be used again: its next cycle is due (defer), or it has rested and has shed time left."""
    if base_p <= ON_KW:
        return False
    if cycle_due(u, t):
        return True
    last = cycle_info(u)["last_shed_t"]
    rested = last is None or pd.Timestamp(t) - last >= pd.Timedelta(minutes=REST_MIN)
    return can_shed(u, t) and rested


def can_park(u, t):
    return pd.Timestamp(t) - u["info"]["active_since"] >= pd.Timedelta(minutes=MIN_ACTIVE_BEFORE_PARK_MIN)


def priority(u, t):
    return (0 if cycle_due(u, t) else 1, -state_value(u, t))  # deferrals first, then longest remaining cycle


def overshoot_priority(u, t):
    return u["info"]["active_since"]  # longest-active units are parked first

# OCHRE seeds the global random generator while building a Dwelling, so only one is built at a time.
_dwelling_lock = threading.Lock()

#########################################
# HELPERS (same in every B file)
#########################################

def find_homes(base_dir):
    """Every folder that has a home.xml and an in.schedules.csv (and is in HOME_IDS, if set)."""
    homes = []
    for item in sorted(os.listdir(base_dir)):
        path = os.path.join(base_dir, item)
        if HOME_IDS is not None and item.split("-")[0] not in HOME_IDS:
            continue
        if os.path.isfile(os.path.join(path, XML_NAME)) and os.path.isfile(os.path.join(path, SCHEDULE_NAME)):
            homes.append(path)
    return homes


def filter_schedules(home_path):
    """Writes a temporary copy of the schedule file with only the columns OCHRE understands (outside the input folder)."""
    df = pd.read_csv(os.path.join(home_path, SCHEDULE_NAME))
    df = df[[c for c in df.columns if c in ALL_SCHEDULE_NAMES]]
    tmp_dir = os.path.join(tempfile.gettempdir(), "flc_schedules")
    os.makedirs(tmp_dir, exist_ok=True)
    out_file = os.path.join(tmp_dir, f"{os.path.basename(home_path)}_{os.getpid()}_{threading.get_ident()}.csv")
    df.to_csv(out_file, index=False)
    return out_file


def make_dwelling(home_path, name):
    sched_file = filter_schedules(home_path)  # temporary, removed once the dwelling is built
    args = {
        "start_time": START,
        "time_res": DT,
        "duration": dt.timedelta(days=DURATION_DAYS),
        "hpxml_file": os.path.join(home_path, XML_NAME),
        "hpxml_schedule_file": sched_file,
        "weather_file": WEATHER_FILE,
        "verbosity": 7,
        "save_results": False,  # OCHRE keeps its results in memory; nothing is written to the home folder
        "seed": home_path,
        "Equipment": copy.deepcopy(EQUIPMENT_ARGS),
        **copy.deepcopy(DWELLING_ARGS),
    }
    try:
        with _dwelling_lock:
            return Dwelling(name=name, **args)
    finally:
        os.remove(sched_file)  # OCHRE has read it; nothing stays behind


def make_unit(home_path, name):
    """Builds the dwelling and finds the device; homes without the device are skipped."""
    dwelling = make_dwelling(home_path, name)
    dev = get_device(dwelling)
    if dev is None:
        raise ValueError(f"no {LOAD_NAME} in this home")
    flatten_cycles(dev)
    return {"name": os.path.basename(home_path), "path": home_path, "dwelling": dwelling, "dev": dev,
            "sim_times": list(dwelling.sim_times), "state_log": [], "info": {}}


def drop_first_day(df):
    if 'Time' not in df.columns:
        df = df.reset_index().rename(columns={'index': 'Time'})
    df['Time'] = pd.to_datetime(df['Time'])
    return df[df['Time'] >= START + pd.Timedelta(days=1)].copy()


def results_file(home_path, case):
    """Per-home baseline cache (for FLC_SKIP_BASELINE_SIM=1), kept outside the input folders."""
    return os.path.join(WORKING_DIR, "Baseline_cache", CACHE_NAME, f"{os.path.basename(home_path)}_{case}.csv")

#########################################
# BASELINE RUN (every home, full simulation)
#########################################

def run_baseline(home_path):
    u = make_unit(home_path, f"{filename} Baseline")
    for t in u["sim_times"]:
        u["dwelling"].update(control_signal=control(u, "idle", t))
    df, _, _ = u["dwelling"].finalize()
    if 'Time' in df.columns:
        df = df.set_index('Time')
    df.index = pd.to_datetime(df.index)
    return df


def load_cached_baseline(home_path):
    """Reuses the baseline saved by an earlier run (set FLC_SKIP_BASELINE_SIM=1)."""
    cache = results_file(home_path, "baseline")
    if not os.path.exists(cache):
        return None
    return pd.read_csv(cache, parse_dates=['Time']).set_index('Time')

#########################################
# CONTROLLED RUN, PART 1: baseline control up to the event start
#########################################

def run_until_dispatch(home_path):
    u = make_unit(home_path, f"{filename} Controlled")
    for i, t in enumerate(u["sim_times"]):
        u["dwelling"].update(control_signal=control(u, "idle", t))
        u["state_log"].append((t, state_value(u, t)))
        if t >= dispatch_t:
            break
    u["resume_idx"] = i + 1
    return u

#########################################
# CONTROLLED RUN, PART 2: dispatch loop (all homes step together)
#########################################

def run_dispatch(units, base_kw):
    """Each step: check unit limits, pick units to dispatch or release, then step every home once."""
    units = {u["name"]: u for u in units}
    names = sorted(units)
    sim_times = units[names[0]]["sim_times"]
    resume_idx = units[names[0]]["resume_idx"]
    event_end_idx = next((i for i, t in enumerate(sim_times) if t >= event_end), len(sim_times))

    state = {n: "idle" for n in names}  # "idle" (baseline), "active" (reserve state), or "parked"
    ever_dispatched = {n: False for n in names}
    admission_order = {}
    last_dispatch_idx = {}
    release_idx = {}
    release_scheduled = False
    active_start = {}  # start time of each unit's current active episode
    respond_idx = {}   # step from which a dispatched unit follows its new command (response time)
    wait_state = {}    # state whose command the unit keeps until then
    episodes = []
    log_rows = []
    ramp_complete = False
    next_ramp_idx = resume_idx
    change_prev = 0.0

    def response_steps(n, i):
        """Random response time between RESPONSE_MIN_S and RESPONSE_MAX_S seconds, rounded up to whole steps."""
        if RESPONSE_MAX_S <= 0:
            return 0
        seconds = random.Random(f"{n}-{i}").uniform(RESPONSE_MIN_S, RESPONSE_MAX_S)
        return math.ceil(seconds / (60 * T_RES))

    exp_kw = {}  # expected reduction of each unit when it was dispatched

    def admit(cands, i, projected, cap):
        """Dispatch the best candidates, each counted at its own expected kW, until the target is reached.
        Once inside the band, a unit that would push the fleet above the band is skipped."""
        n_admitted = 0
        for n in cands:
            if projected >= TARGET_KW or n_admitted >= cap:
                break
            kw = expected_kw(units[n], sim_times[i], base_kw[n].get(sim_times[i], 0.0))
            if projected >= TARGET_KW - BAND_KW and projected + kw > TARGET_KW + BAND_KW:
                continue
            start(n, i)
            exp_kw[n] = kw
            projected += kw
            n_admitted += 1

    def start(n, i):
        if not ever_dispatched[n]:
            ever_dispatched[n] = True
            admission_order[n] = len(admission_order)
        wait_state[n] = state[n]
        respond_idx[n] = i + response_steps(n, i)
        state[n] = "active"
        last_dispatch_idx[n] = i
        active_start[n] = sim_times[i]
        on_start(units[n], sim_times[i])

    def end(n, new_state, t, reason):
        state[n] = new_state
        episodes.append({"Home": n, "Command_Time": active_start.pop(n), "End_Time": t, "End_Reason": reason})

    for i in range(resume_idx, len(sim_times)):
        t = sim_times[i]
        in_event = t < event_end

        # 1) Active units that reached their limit are parked (during the event) or go idle (after).
        #    A unit is checked only after it has run at least one step on its new command.
        for n in names:
            if state[n] == "active" and i > respond_idx[n]:
                reason = limit_reached(units[n], t)
                if reason:
                    end(n, "parked" if in_event else "idle", t, reason)

        # 2) At the event end, schedule every unit still out (active or parked) to go back to idle in groups.
        if not release_scheduled and i >= event_end_idx:
            still_out = sorted([n for n in names if state[n] in ("active", "parked")], key=lambda n: admission_order[n])
            for k, n in enumerate(still_out):
                delay_min = (k // RELEASE_GROUP_SIZE) * RELEASE_GROUP_SPACING_MIN
                release_idx[n] = event_end_idx + round(delay_min / T_RES)
            release_scheduled = True

        # 3) Candidates: never-dispatched units that qualify right now, plus parked units that can be reused.
        fresh = [n for n in names if not ever_dispatched[n] and can_start_fresh(units[n], t, base_kw[n].get(t, 0.0))]
        recycled = [n for n in names if state[n] == "parked" and can_recycle(units[n], t, base_kw[n].get(t, 0.0))]
        candidates = sorted(fresh + recycled, key=lambda n: priority(units[n], t))

        active = [n for n in names if state[n] == "active"]
        pending_kw = sum(exp_kw[n] for n in active if i - last_dispatch_idx[n] < RAMP_STEPS)

        if in_event and not ramp_complete and change_prev >= TARGET_KW - BAND_KW:
            ramp_complete = True

        # 4) Ramp: dispatch a batch of the best candidates every RAMP_BATCH_SPACING_MIN.
        if in_event and not ramp_complete:
            if i >= next_ramp_idx and candidates:
                admit(candidates, i, change_prev + pending_kw, RAMP_BATCH_SIZE)
                next_ramp_idx = i + max(1, round(RAMP_BATCH_SPACING_MIN / T_RES))

        # 5) Hold, below the band: dispatch just enough of the best candidates to close the gap.
        elif in_event and change_prev < TARGET_KW - BAND_KW:
            admit(candidates, i, change_prev + pending_kw, MAX_ADMISSIONS_SAFETY_CAP)

        # 6) Hold, above the band: park units (active at least MIN_ACTIVE_BEFORE_PARK_MIN) by their own
        #    contribution, without dropping the fleet below the band.
        elif in_event and ALLOW_OVERSHOOT_RELEASE and change_prev > TARGET_KW + BAND_KW:
            change = change_prev
            for n in sorted([n for n in active if can_park(units[n], t)],
                            key=lambda n: overshoot_priority(units[n], t)):
                contrib = base_kw[n].get(t, 0.0) - units[n]["dev"].electric_kw
                if contrib <= 0 or change - contrib < TARGET_KW - BAND_KW:
                    continue
                end(n, "parked", t, "overshoot")
                change -= contrib
                if change <= TARGET_KW + BAND_KW:
                    break

        # 7) Step every home forward one timestep with the command for its current state.
        for n in names:
            if state[n] in ("active", "parked") and n in release_idx and i >= release_idx[n]:
                if state[n] == "active":
                    end(n, "idle", t, "released")
                else:
                    state[n] = "idle"
            s = state[n]
            if s == "active" and i < respond_idx[n]:
                s = wait_state[n]  # still within its response time: keeps the previous command
            units[n]["dwelling"].update(control_signal=control(units[n], s, t))
            units[n]["state_log"].append((t, state_value(units[n], t)))

        # 8) Fleet change after this step, over every unit dispatched so far (positive when working).
        dispatched = [n for n in names if ever_dispatched[n]]
        delta_p = sum(units[n]["dev"].electric_kw - base_kw[n].get(t, 0.0) for n in dispatched)
        log_rows.append({
            "Time": t,
            "DeltaP_kW": delta_p,
            "Change_kW": SIGN * delta_p,
            "Dispatched_Count": len(dispatched),
            "Active_Count": sum(1 for n in names if state[n] == "active"),
            "Parked_Count": sum(1 for n in names if state[n] == "parked"),
            "Candidates_Available": len(candidates),
            "Total_Fleet_Power_kW": sum(units[n]["dev"].electric_kw for n in names),
        })
        change_prev = SIGN * delta_p

    # Close any active episode still open when the simulation ends.
    for n in list(active_start):
        end(n, "active", sim_times[-1] + pd.Timedelta(minutes=T_RES), "sim_end")

    return episodes, log_rows, sum(ever_dispatched.values())

#########################################
# FINALIZE EACH HOME
#########################################

def finalize_home(unit, df_base_full):
    """Collects the controlled results, checks they match baseline before the event, and saves both per home."""
    df_ctrl, _, _ = unit["dwelling"].finalize()
    df_ctrl = drop_first_day(df_ctrl)
    df_base = drop_first_day(df_base_full.reset_index())

    log = pd.DataFrame(unit["state_log"], columns=["Time", STATE_LOG_COL])
    log["Time"] = pd.to_datetime(log["Time"])
    df_ctrl = df_ctrl.merge(log, on="Time", how="left")

    # Same seed and same control before the event, so the power must be identical.
    pre_ctrl = df_ctrl[df_ctrl['Time'] < dispatch_t].set_index('Time')[POWER]
    pre_base = df_base.set_index('Time')[POWER].reindex(pre_ctrl.index)
    max_diff = (pre_ctrl - pre_base).abs().max() if len(pre_ctrl) else 0.0
    problem = f"{unit['name']}: max |diff| = {max_diff:.6f} kW" if max_diff > 1e-6 else None

    df_ctrl = df_ctrl[[c for c in SAVE_COLS + [STATE_LOG_COL] if c in df_ctrl.columns]]
    df_base = df_base[[c for c in SAVE_COLS if c in df_base.columns]]

    os.makedirs(os.path.dirname(results_file(unit["path"], "baseline")), exist_ok=True)
    df_base.to_csv(results_file(unit["path"], "baseline"), index=False)

    df_ctrl["Home"] = unit["name"]
    df_base["Home"] = unit["name"]
    return df_ctrl, df_base, problem

#########################################
# MAIN
#########################################

#########################################
# CONSOLE: one progress bar and nothing else; Ctrl+C quits at once
#########################################

import sys
import signal
import warnings
from tqdm import tqdm
from ochre.Simulator import Simulator

warnings.filterwarnings("ignore")
Simulator.print = lambda self, *msg: None               # OCHRE status lines and warnings
signal.signal(signal.SIGINT, lambda *a: os._exit(130))  # quit without waiting for worker threads
STEPS = int(dt.timedelta(days=DURATION_DAYS) / dt.timedelta(minutes=T_RES))  # time steps in one home run
BAR = tqdm(total=0, desc="Simulation", bar_format="{l_bar}{bar}| {elapsed}<{remaining}", file=sys.__stderr__,
           ncols=min(80, shutil.get_terminal_size().columns - 1), mininterval=1)  # narrower than the window, so it never wraps


class _Console:
    """Only this script's prints are shown (above the bar); OCHRE's prints and 'Baseline skipped' lines are dropped."""
    def write(self, text):
        from_script = sys._getframe(1).f_globals.get("__name__") == "__main__"
        if from_script and text.strip() and not text.startswith("Baseline skipped"):
            tqdm.write(text.rstrip("\n"), file=sys.__stderr__)  # same stream as the bar, so it redraws below

    def flush(self):
        sys.__stdout__.flush()


def _as_completed(futures):
    """concurrent.futures.as_completed that wakes every 0.5 s, so Windows sees Ctrl+C."""
    pending = set(futures)
    while pending:
        done, pending = concurrent.futures.wait(pending, timeout=0.5, return_when=concurrent.futures.FIRST_COMPLETED)
        yield from done


# Progress counts home time steps: each home has a baseline run and a controlled run of STEPS each.
_update, _find_homes, _load_cached = Dwelling.update, find_homes, load_cached_baseline
_run_baseline, _finalize_home = run_baseline, finalize_home


def _update_counted(self, *args, **kwargs):
    if "control_signal" in kwargs:  # our steps only, not OCHRE's initialization
        BAR.update(1)
    return _update(self, *args, **kwargs)


def find_homes(base_dir):
    homes = _find_homes(base_dir)
    BAR.total = 2 * STEPS * len(homes)
    return homes


def load_cached_baseline(home_path):
    df = _load_cached(home_path)
    if df is not None:
        BAR.update(STEPS)  # a reused baseline counts as done
    return df


def run_baseline(home_path):
    try:
        return _run_baseline(home_path)
    except Exception:
        BAR.update(2 * STEPS)  # a skipped home has no baseline or controlled run
        raise


def finalize_home(*args):
    BAR.n = BAR.total  # all simulation steps are done once finalizing starts
    BAR.close()
    return _finalize_home(*args)


Dwelling.update = _update_counted
concurrent.futures.as_completed = _as_completed
sys.stdout = _Console()


if __name__ == "__main__":
    save_filename(filename, pipeline=PIPELINE)
    save_input_folder(INPUT_FOLDER, pipeline=PIPELINE)
    os.makedirs(RESULTS_DIR, exist_ok=True)
    if not os.path.exists(WEATHER_FILE):
        os.makedirs(os.path.dirname(WEATHER_FILE), exist_ok=True)
        shutil.copy(Path(ochre.__file__).parent / "defaults" / "Weather" / os.path.basename(WEATHER_FILE), WEATHER_FILE)

    homes = find_homes(INPUT_DIR)
    if MAX_HOMES:
        homes = homes[:MAX_HOMES]
    print(f"Found {len(homes)} homes in {INPUT_DIR}")
    print(f"{LOAD_NAME} {PIPELINE} level {LEVEL}: target {TARGET_KW} +/- {BAND_KW} kW, event {dispatch_t} to {event_end}")

    # Baseline: reuse saved results if FLC_SKIP_BASELINE_SIM=1, otherwise simulate.
    baselines = {}
    if os.environ.get('FLC_SKIP_BASELINE_SIM', '0') == '1':
        for h in homes:
            cached = load_cached_baseline(h)
            if cached is not None:
                baselines[h] = cached
        print(f"Reused cached baseline for {len(baselines)}/{len(homes)} homes.")
    to_simulate = [h for h in homes if h not in baselines]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(run_baseline, h): h for h in to_simulate}
        for f in concurrent.futures.as_completed(futures):
            try:
                baselines[futures[f]] = f.result()
            except Exception as e:
                print(f"Baseline skipped for {os.path.basename(futures[f])}: {e}")
    base_kw = {os.path.basename(h): df[POWER].to_dict() for h, df in baselines.items()}
    print(f"Baseline ready for {len(baselines)} homes.")

    # Controlled: every home runs baseline control up to the event start.
    units = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(run_until_dispatch, h): h for h in homes if h in baselines}
        for f in concurrent.futures.as_completed(futures):
            try:
                units.append(f.result())
            except Exception as e:
                print(f"Controlled run failed for {os.path.basename(futures[f])}: {e}")

    print(f"Starting dispatch for {len(units)} homes...")
    episodes, log_rows, n_dispatched = run_dispatch(units, base_kw)
    print(f"Dispatch complete: {n_dispatched}/{len(units)} homes dispatched.")

    # Finalize every home and stop if any home fails the before-event check.
    all_ctrl, all_base, problems = [], [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(finalize_home, u, baselines[u["path"]]): u["name"] for u in units}
        for f in concurrent.futures.as_completed(futures):
            try:
                df_ctrl, df_base, problem = f.result()
                all_ctrl.append(df_ctrl)
                all_base.append(df_base)
                if problem:
                    problems.append(problem)
            except Exception as e:
                print(f"Finalize failed for {futures[f]}: {e}")
    if problems:
        print("Controlled and baseline power differ before the event:\n  " + "\n  ".join(problems))
        raise RuntimeError(f"{len(problems)} home(s) failed the before-event check; no results written.")

    # Save the run's files.
    config = {**reserve_event, "load": LOAD_NAME, "level": LEVEL, "dispatch_start": str(dispatch_t),
              "event_end": str(event_end), "target_kw": TARGET_KW, "band_kw": BAND_KW,
              "response_s": [RESPONSE_MIN_S, RESPONSE_MAX_S], **CONFIG_EXTRA,
              "input_folder": INPUT_FOLDER, "n_homes": len(units)}
    with open(os.path.join(RESULTS_DIR, filename + "_config.json"), "w") as f:
        json.dump(config, f, indent=2)
    pd.concat(all_ctrl).sort_values(["Home", "Time"]).to_csv(
        os.path.join(RESULTS_DIR, filename + "_controlled.csv"), index=False)
    pd.concat(all_base).sort_values(["Home", "Time"]).to_csv(
        os.path.join(RESULTS_DIR, filename + "_baseline.csv"), index=False)
    pd.DataFrame(log_rows).to_csv(os.path.join(RESULTS_DIR, filename + "_log.csv"), index=False)
    pd.DataFrame(episodes, columns=["Home", "Command_Time", "End_Time", "End_Reason"]).sort_values(
        ["Home", "Command_Time"]).to_csv(os.path.join(RESULTS_DIR, filename + "_episodes.csv"), index=False)

    # Short console summary (the results script makes the full one).
    log_df = pd.DataFrame(log_rows)
    ev = log_df[(log_df['Time'] >= dispatch_t) & (log_df['Time'] < event_end)]['Change_kW']
    print(f"Fleet change during event: mean {ev.mean():.2f}, min {ev.min():.2f}, max {ev.max():.2f} kW")
    print(f"Results saved to {RESULTS_DIR}")
