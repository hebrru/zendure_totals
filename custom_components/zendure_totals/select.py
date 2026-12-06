"""Contract power and recharge mode for Zendure Totals."""
from . import DOMAIN
from .recharge import SubscribedPowerSelect
from .recharge_controls import RechargeModeSelect


async def async_setup_entry(hass, entry, async_add_entities):
    from .official_mirror import setup_mirrors
    setup_mirrors(hass, entry, async_add_entities, 'select')
    manager = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([SubscribedPowerSelect(manager.recharge_monitoring)])
    if entry.options.get("experimental_priority_charge") is True:
        async_add_entities([RechargeModeSelect()])
