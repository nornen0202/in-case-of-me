"""The words in every message. Fixed text, no model."""

from __future__ import annotations

from dataclasses import dataclass

from core.engine import Profile


@dataclass(frozen=True)
class Text:
    subject: str
    body: str


def render(template: str, recipient: str, profile: Profile) -> Text:
    owner, contact = profile.owner_name, profile.contact_name
    if template == "owner_check_in":
        return Text("Are you there?", f"Hi {owner}. Your weekly check-in is ready. Open it and press the button.")
    if template == "owner_alert":
        return Text(
            "Please check in",
            f"{owner}, you have missed three check-ins. Press the button to stop this. "
            f"If you do not answer within three days, I will ask {contact} about you.",
        )
    if template == "contact_confirm_request":
        return Text(
            f"Is {owner} all right?",
            f"{contact}, {owner} has not answered for more than three weeks and named you as the person to ask. "
            "Please try to reach them first. Then tell me whether they are fine or cannot answer. "
            "Nothing is opened unless you say they cannot answer.",
        )
    if template == "family_release":
        name = profile.family_names.get(recipient, recipient)
        return Text(
            f"{owner}'s family binder is open to you",
            f"{name}, {owner} prepared this binder for you. {contact} has confirmed that {owner} cannot answer. "
            "Start with the note called \"First things to do\". Take your time.",
        )
    if template == "false_alarm":
        return Text(
            f"{owner} is all right",
            f"{owner} has just checked in. The binder is closed again and the earlier links no longer work.",
        )
    raise ValueError(f"unknown template: {template}")
