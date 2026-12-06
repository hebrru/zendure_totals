"""Allocate SolarFlow input power after household demand."""
from __future__ import annotations

MIN_CHARGE = 300
STEP = 100
PER_DEVICE_CAP = 2400
RAMP = 300
HEADROOM = 1200
EMERGENCY_HEADROOM = 600


def available_charge(
    ceiling: int, apparent: float, measured_charge: float, commanded_charge: int,
) -> int:
    """Budget for all controlled chargers, including those already drawing power."""
    if apparent >= ceiling - EMERGENCY_HEADROOM:
        return 0
    confirmed_charge = min(measured_charge, commanded_charge)
    return max(0, int((ceiling - HEADROOM - apparent + confirmed_charge) // STEP) * STEP)


def allocate(budget: int, limits: dict[str, int], previous: dict[str, int], *, allow_increase: bool) -> dict[str, int]:
    """Priority allocation, with per-device ceilings and an aggregate ramp."""
    powers = dict.fromkeys(limits, 0)
    caps = {k: max(0, min(v, previous.get(k, 0)) if not allow_increase else v) for k,v in limits.items()}
    remaining = max(0, min(budget, sum(previous.values()) + (RAMP if allow_increase else 0)))
    for k, cap in caps.items():
        if remaining < MIN_CHARGE:
            break
        if cap >= MIN_CHARGE:
            powers[k] = MIN_CHARGE
            remaining -= MIN_CHARGE
    while remaining >= STEP:
        progressed = False
        for k,cap in caps.items():
            if powers[k] and powers[k]+STEP <= cap and remaining>=STEP:
                powers[k]+=STEP
                remaining-=STEP
                progressed=True
        if not progressed:
            break
    return powers
