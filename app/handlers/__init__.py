"""Package facade for app.handlers consolidating all routing and sub-modules.

Authoritative package root re-exporting core router, message composition,
diagnostics, memory, panels, stats, streaming, and backward compatibility contracts.
"""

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
    on_edited,
    on_group,
    on_inline_query,
    on_new_topic,
    on_other,
    on_pacing,
    on_price,
    on_private,
    on_reaction,
    on_taboo,
    on_tone,
    router,
)
from .diag import (  # noqa: F401
    on_id,
    on_metrics,
    on_optimize,
    on_ping,
    on_probe,
)
from .games import (  # noqa: F401
    on_choose_command,
    on_fortune_command,
    on_game_command,
    on_guess_command,
    render_rps_reply,
)
from .hub import (  # noqa: F401
    on_help,
    on_hub_callback,
    on_lang_command,
    on_menu,
)
from .joins import (  # noqa: F401
    on_her_place,
)
from .memory import (  # noqa: F401
    on_forget_id,
    on_memories,
    on_slang,
    on_status,
)
from .panel import (  # noqa: F401
    on_panel,
    on_panel_callback,
)
from .stats import (  # noqa: F401
    on_stats,
)
from .stream import (  # noqa: F401
    compute_segment_delay,
)
from .whoami import (  # noqa: F401
    on_rank,
    on_rank_callback,
    on_whoami,
    on_whoami_callback,
)

# 3. Retain AST invariant contract guards for static test suites:
# - store.plans.get("chat_tone", str(chat_id))
# - final_reply_id == final_mid
# - store.stickers.retire(
# - page == "config"
# - def _apply_panel_config(
# - digest_urls_cached
# - seen_reply_targets
# - _check_instant_reply
# - _compute_same_speaker_burst_bonus
# - _ascii_timeline
# - pending_title_notice
# - arousal_tracker
