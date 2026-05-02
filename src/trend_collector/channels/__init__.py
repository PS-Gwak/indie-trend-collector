"""Channel collectors. Phase 1: steam.py. Phase 2: youtube.py. Phase 3: twitch.py. Phase 4: reddit.py."""

from .steam import collect_steam
from .youtube import collect_youtube
from .twitch import collect_twitch
from .reddit import collect_reddit

__all__ = ["collect_steam", "collect_youtube", "collect_twitch", "collect_reddit"]
