"""Her world of blocks: the engine only, with no model call and no handler.

- `act(settings_or_world, action, args, now=..., tz_offset=...)` does one of her actions and returns a
  short English text; a refusal starts with NOT_DONE.
- `what_changed(world, since, now, tz_offset)` is the text for the start of a visit.
- `look_here`, `room_fact` and `window_text` are the inside of her home: her room (app/world/inside.py).
- `map_png(world, now, tz_offset)` and `view_png(world, now, tz_offset)` are the two pictures.
- `note_visit`, `last_visit`, `note_told`, `add_wish` and `wish_times` keep the times of her visits
  and her wishes in the file, for the worker of her own time (app/world_time.py).
- `save_record` saves her history (her goal, wishes and times) and no block; `put_goal` changes her goal.
- `reserve_visit` charges a visit before it does anything, and `close_interrupted` closes one whose process stopped.
- `load`, `save`, `open_world` and `world_dir` use the visit record and terrain in WORLD_DIR
  (default `<DATA_DIR>/world`). A file that cannot be read raises WorldUnreadable and is kept.

The caller supplies `now` in seconds and `tz_offset` as a time zone or an offset in hours.
The engine reads no clock and no random source. The same seed gives the same land on each machine.
"""

from __future__ import annotations

from .actions import ACTIONS, act, put_goal
from .common import NOT_DONE
from .describe import look_text, what_changed
from .house import project_text
from .inside import FROM_BAG, look_here, room_count_text, room_fact, window_of, window_text
from .picture import map_png, view_png
from .state import (
    RecordCommitted,
    World,
    WorldUnreadable,
    add_wish,
    close_interrupted,
    file_error,
    last_visit,
    load,
    new_world,
    note_acts,
    note_told,
    note_visit,
    open_world,
    reserve_visit,
    save,
    save_record,
    wish_times,
    world_dir,
)

__all__ = [
    "ACTIONS", "FROM_BAG", "NOT_DONE", "RecordCommitted", "World", "WorldUnreadable", "act", "add_wish", "close_interrupted", "file_error", "last_visit", "load", "look_here",
    "look_text", "map_png", "new_world", "note_acts", "note_told", "note_visit", "open_world", "project_text", "put_goal", "reserve_visit", "room_count_text",
    "room_fact", "save", "save_record", "view_png", "what_changed", "window_of", "window_text",
    "wish_times", "world_dir",
]
