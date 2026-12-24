"""`HerState`: the frozen result of `her_state.build`, her state for a reply prompt.

The type is in a module of its own, with no import of the app: the prompt builder (app/prompt_builder.py) reads
it, and a prompt of her own time (a visit to her world, a turn on her phone) uses the same prompt builder. So her
own time does not load `app/her_state.py`, which reads the record of her state for a reply.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class HerState:
    """Her state for a prompt. An empty text is a part that is off, empty or not readable."""

    now: str = ""  # the planner text: sleep, mood, holiday (`render_state`)
    asleep: bool = False  # her plan says that she sleeps now
    notes: str = ""  # her open notes for this chat, as a block
    note_ids: tuple[int, ...] = ()  # the notes in the block
    did: str = ""  # what she did lately
    # (link ID, address) of each activity in `did` that has a page she can link (`her_state.attach_link`)
    links: tuple[tuple[str, str], ...] = ()
    activity_ids: tuple[int, ...] = ()  # the activities in `did` (the debug line of the prompt names them)
    cup: str = ""  # her cup of cocoa
    where: str = ""  # one line: in her world of blocks now, or where she stopped at her last visit
    wants: str = ""  # her goal and her newest wishes in her world; only for the owner's private chat

    def render(self) -> str:
        """The parts that have text, one under the other. It never raises."""
        return "\n".join(p for p in (self.now, self.notes, self.did, self.cup, self.where, self.wants) if p).strip()
