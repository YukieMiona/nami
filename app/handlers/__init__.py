"""Package facade of app.handlers: the router, and the names that other modules and the tests import from here."""

from __future__ import annotations

# 1. Re-export verified symbols from sub-modules
from .bg import (  # noqa: F401
    drain_background,
    sweep_channel_pins,
)

# 2. Re-export verified symbols from core dispatch loop (router must be authoritative)
from .core import (  # noqa: F401
    AppContext,
    ChatState,
    CommandCatchupMiddleware,
    PendingTurn,
    on_new_topic,
    on_pacing,
    on_price,
    on_taboo,
    on_tone,
    router,
)
from .hub import (  # noqa: F401
    on_help,
    on_hub_callback,
)
from .joins import (  # noqa: F401
    on_her_place,
)
from .memory import (  # noqa: F401
    on_forget_id,
    on_memories,
)
from .panel import (  # noqa: F401
    on_panel,
)
from .stats import (  # noqa: F401
    on_stats,
)
from .whoami import (  # noqa: F401
    on_whoami,
    on_whoami_callback,
)
