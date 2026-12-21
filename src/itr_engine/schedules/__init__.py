"""Registry of schedule modules. Add a module here to expose it as ``itr schedule <id>``."""

from typing import Dict

from .base import ScheduleModule
from .schedule_fa import MODULE as SCHEDULE_FA

REGISTRY: Dict[str, ScheduleModule] = {
    module.schedule_id: module for module in (SCHEDULE_FA,)
}


def get_module(schedule_id: str) -> ScheduleModule:
    try:
        return REGISTRY[schedule_id]
    except KeyError:
        raise ValueError(
            "Unknown schedule %r; supported: %s" % (schedule_id, ", ".join(sorted(REGISTRY)))
        )
