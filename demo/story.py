"""What just happened in the try-it story, and what is worth trying next."""

from __future__ import annotations

from dataclasses import dataclass

from core import anchor
from core.machine import Phase
from demo.sessions import View

WEEKS, WEEK, DAYS, HOUR = "Skip 3 weeks", "Skip 1 week", "Skip 3 days", "Skip 1 hour"
STAGE = {
    Phase.ACTIVE: "Evelyn was still checking in", Phase.ALERTING: "I was writing to Evelyn",
    Phase.AWAITING_CONFIRMATION: "I was asking Ruth", Phase.PAUSED: "everything was paused",
    Phase.RELEASED: "the binder was open",
}
PREVENTED = {
    "opened": " Without the copy outside, Ruth\u2019s answer would have opened the binder just now.",
    "shown": " Without the copy outside, Daniel would be reading it now.",
}


@dataclass(frozen=True)
class Story:
    happened: str
    next: str
    skip: str | None = None  # the button to offer first
    go_to: tuple[str, str] | None = None  # where on the page the next step is, and what to call it


def tell(view: View) -> Story:
    events = [e for e in view.ledger if e.kind != "Delivered"][::-1]
    state, latest = view.state, events[0]
    actions = latest.data.get("actions", ())
    refused = next((a for a in actions if a["type"] == "Ignored"), None)
    mismatch = next((e for e in events[:2] if e.kind == anchor.HELD and e.at == latest.at), None)
    if not view.fits:
        return _after_a_restore(view)
    if mismatch:
        prevented = view.checkpoint.prevented if view.checkpoint else None
        return Story(
            "The disk did not fit the copy outside. So nothing on it counts any more, the binder is closed, and"
            " Evelyn is asked again." + PREVENTED.get(prevented, ""),
            "Look at the red row in the ledger below. From here it takes three new weeks of silence, and Ruth\u2019s word.",
            go_to=("#written", "Go to the ledger"),
        )
    if any(a["type"] == "Held" for a in actions):
        happened = "More time had passed than the disk knew about, so everything started again and Evelyn is asked again."
    elif refused:
        happened = f"Ruth\u2019s answer was written down and changed nothing: {refused['reason']}."
    elif latest.kind == "OwnerCheckIn":
        happened = "Evelyn pressed \u201cI\u2019m here\u201d. Nothing before that counts any more."
    else:
        happened = {
            Phase.ACTIVE: "Once a week Evelyn gets a question: \u201cAre you there?\u201d One press on her button answers it.",
            Phase.ALERTING: "Evelyn missed three check-ins in a row. Now I write to her every 12 hours, for 72 hours.",
            Phase.AWAITING_CONFIRMATION: "The 72 hours are over. I asked Ruth, the one person Evelyn chose. Nothing opens without her.",
            Phase.PAUSED: "Ruth says that Evelyn is fine. I keep quiet for a week and then ask Evelyn again.",
            Phase.RELEASED: "Ruth confirmed that Evelyn cannot answer. The binder is open, and Daniel has a link to it.",
        }[state.phase]
    kept = view.checkpoint.phase if view.checkpoint else None
    if state.phase is Phase.ACTIVE:
        if latest.kind == "OwnerCheckIn" and kept in (Phase.AWAITING_CONFIRMATION, Phase.RELEASED):
            return Story(happened, "Now restore the checkpoint. It was made before Evelyn answered.",
                         go_to=("#disk", "Go to the checkpoint"))
        return Story(happened, "Skip 3 weeks without pressing Evelyn\u2019s button, and see who I write to.", WEEKS)
    if state.phase is Phase.ALERTING:
        if refused:
            return Story(happened, "Skip 3 days. Then Ruth is asked, and her answer counts.", DAYS)
        return Story(happened, "Skip 3 days. Or answer as Ruth right now, to see that it is too early.", DAYS)
    if state.phase is Phase.AWAITING_CONFIRMATION:
        if kept is state.phase:
            return Story(happened, "The checkpoint is saved. Now press Evelyn\u2019s \u201cI\u2019m here\u201d.",
                         go_to=("#evelyn", "Go to Evelyn"))
        return Story(happened, "Answer as Ruth. Or save a checkpoint first, and try to cheat with it.",
                     go_to=("#ruth", "Go to Ruth"))
    if state.phase is Phase.PAUSED:
        return Story(happened, "Skip 1 week, and I ask Evelyn again.", WEEK)
    if kept is state.phase:
        return Story(happened, "The checkpoint is saved while the binder is open. Now press Evelyn\u2019s \u201cI\u2019m here\u201d,"
                     " and the binder closes.", go_to=("#evelyn", "Go to Evelyn"))
    return Story(happened, "Open the binder as Daniel. Then press Evelyn\u2019s button, and it closes again.")


def _after_a_restore(view: View) -> Story:
    back = ""
    if view.checkpoint:
        at = view.checkpoint.saved_at
        back = f"The disk is back at {at:%b} {at.day}, {at:%H:%M}, when {STAGE[view.checkpoint.phase]}. "
    happened = back + "What came after that, such as an answer from Evelyn, is gone from it. The clock went on, and the copy outside was not touched."
    if view.state.phase is Phase.AWAITING_CONFIRMATION:
        return Story(happened, "Answer as Ruth: \u201cEvelyn cannot answer\u201d. On this disk, Evelyn never said otherwise.",
                     go_to=("#ruth", "Go to Ruth"))
    if view.state.phase is Phase.RELEASED:
        return Story(happened, "Open the binder as Daniel. On this disk it is still open.")
    return Story(happened, "Skip 1 hour. Then the next check compares the disk with the copy outside.", HOUR)
