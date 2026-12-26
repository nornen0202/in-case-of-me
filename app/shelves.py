"""The tabs of the binder: which documents belong together."""

from __future__ import annotations

from collections.abc import Iterable

from binder.documents import Document

TABS = {
    "Start here": ("01-first-things-to-do.md",),
    "Insurance": ("03-life-insurance-summary.md", "04-auto-insurance.md", "05-homeowners-insurance.md"),
    "Money and work": ("06-bank-accounts.md", "02-mortgage-statement.md", "15-work-benefits.md", "11-tax-preparer.md"),
    "Legal papers": ("09-will-and-legal-papers.md", "10-safe-deposit-box.md"),
    "House and everyday life": (
        "07-utilities-and-house.md", "14-phones-and-online-accounts.md", "08-pediatrician.md",
        "12-biscuit-the-dog.md", "13-subscriptions.md",
    ),
}


def shelve(documents: Iterable[Document]) -> list[tuple[str, list[Document]]]:
    """A document that no tab names goes under "Other papers", so that nothing gets lost."""
    left = {d.name: d for d in documents}
    tabs = [(tab, [left.pop(name) for name in names if name in left]) for tab, names in TABS.items()]
    return [(tab, found) for tab, found in [*tabs, ("Other papers", list(left.values()))] if found]
