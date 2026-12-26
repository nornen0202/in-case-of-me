"""What just happened in the try-it story, and what is worth trying next."""

from __future__ import annotations

from dataclasses import dataclass

from core.machine import Phase
from demo.sessions import View


@dataclass(frozen=True)
class Story:
    happened: str
    next: str
    days: int | None = None  # the button to offer first


def tell(view: View) -> Story:
    state, latest = view.state, view.history[0]
    refused = next((a for a in latest.data.get("actions", ()) if a["type"] == "Ignored"), None)
    if refused:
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
    if state.phase is Phase.ACTIVE:
        return Story(happened, "Skip 3 weeks without pressing Evelyn\u2019s button, and see who I write to.", 21)
    if state.phase is Phase.ALERTING:
        if refused:
            return Story(happened, "Skip 3 days. Then Ruth is asked, and her answer counts.", 3)
        return Story(happened, "Skip 3 days. Or answer as Ruth right now, to see that it is too early.", 3)
    if state.phase is Phase.AWAITING_CONFIRMATION:
        return Story(happened, "Answer as Ruth. Or press Evelyn\u2019s button, and everything stops.")
    if state.phase is Phase.PAUSED:
        return Story(happened, "Skip 1 week, and I ask Evelyn again.", 7)
    return Story(happened, "Open the binder as Daniel. Then press Evelyn\u2019s button, and it closes again.")
