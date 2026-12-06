"""Recharge target entities for Zendure Totals."""
from .recharge_controls import MANUAL_TARGET, STORM_TARGET, RechargeTargetNumber


async def async_setup_entry(hass, entry, async_add_entities):
    from .official_mirror import setup_mirrors
    setup_mirrors(hass, entry, async_add_entities, 'number')
    if entry.options.get("experimental_priority_charge") is not True:
        return
    async_add_entities([
        RechargeTargetNumber(MANUAL_TARGET, "recharge_target_manual", "Cible de recharge manuelle"),
        RechargeTargetNumber(STORM_TARGET, "recharge_target_storm", "Cible avant tempête"),
    ])
