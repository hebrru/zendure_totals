"""Official Zendure binary sensors in Zendure Totals."""
from .official_mirror import setup_mirrors

async def async_setup_entry(hass, entry, async_add_entities):
    setup_mirrors(hass, entry, async_add_entities, "binary_sensor")
