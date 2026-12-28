# Build log

All code was written during the event. Nothing was copied from another project.

| Role | Model | Effort |
| --- | --- | --- |
| Implementation | Claude Opus 5.6 (`claude-opus-5-6`), in Claude Code | high |
| Taking over hold, restore tests, M1 and the app's use of them on December 27 | Codex (`gpt-6.3-astra`) | xhigh |

| Date | What happened |
| --- | --- |
| 2026-12-26 | State machine, ledger, outbox, simulator (M1), gateway client, quote check, try-it page, fictional binder, and scripts for the platform checks. No Fly.io account used yet. |
| 2026-12-27 | Hold when time looks wrong, with tests for restored disks, a new M1 judge, and replay in the try-it page. A converter for older databases was written and taken out again, because there was nothing to convert. Opening a database now checks only its format number, so a killed process no longer blocks the next start. |
| 2026-12-27 | Quoted answers without a model: search through Pinecone or in the app, line picking, quote check, refusal. Inbox pages, preset questions, session limits, named boundary tests, scorer for the binder questions. |
| 2026-12-27 | First deployment to the Sprite, with the hourly schedule. Four ways to answer compared on the tuning set; a free model behind the quote check was chosen and its settings frozen. The test set was run once: 16 of 20 correct, 1 wrong, 3 wrongly refused, 6 of 6 unanswerable refused. The try-it page shows six of the recorded answers and calls no service. |
| 2026-12-27 | Version `1163351` deployed: 302 tests passed on it before. Checked on the public address: every button shows the recorded answer and quote letter by letter, and the free model's daily count did not move. The commit after it changes only documents and platform records. |
| 2026-12-27 | The end of the ledger is kept in Pinecone and compared on every tick, before a release and before the family's page opens. Simulated with 2,741 restores, with and without it (M1b). The hourly run asks the six questions of the try-it page again once a day, and the first page says what the last run did. |
| 2026-12-27 | Version `f4877f9` deployed: 359 tests passed on the version before it, which differs only in the deployment script. The first scheduled run could not reach Pinecone, because the gateway needed 15 seconds after a long sleep, so a tick now waits for it. Then a real restore: the next tick held with "anchor mismatch", and a test household's binder that the restore had opened again was not shown. |
| 2026-12-27 | New pages: a first page, a proof page that shows the agent's own records through an allow list, tabs and marked quotes in the binder, and stages with one colour each. The family's link now shows the binder itself. A missing anchor connection counts as an unreadable anchor. The daily recheck starts after 01:00 UTC and asks once more what failed. |
| 2026-12-27 | Checkpoints on the try-it page: a visitor can restore an earlier disk and see that an erased "I'm here" neither lets the contact open the binder nor shows it to the family. |
| 2026-12-27 | After a review of the pages: a typeface whose zero has no slash, every ledger row listed with the exact letter it sent, older rows folded, a legend for the wake-ups, and previews for shared links. |
| 2026-12-27 | On a busy computer a test failed because the copy outside had not heard of an answer within the request's two seconds. A restore in the next hour would not have been noticed. The web service now goes on in the background for up to 30 seconds, without locking the database while it waits. Tests that depended on how fast the computer is no longer do. |
| 2026-12-27 | Version `ad6e4c5` deployed: 444 tests passed on it. Checked on the public address: recorded answers and quotes letter by letter, the restore on the try-it page (0.22 seconds a press, 0.19 of them the network), and the proof page with the real `AnchorHold`. The free model's daily count did not move. The first tick of the new version found the anchor fitting. In the daily recheck, five of six answers were the same and one pointed to another quote; the page says so. |
| 2026-12-27 | M4b, the cost of quiet operation, started at 02:12:48 UTC. Meanwhile the README was rewritten for a first reader. Tests check its links, its steps and its numbers, and its local instructions were followed in a fresh clone. |
| 2026-12-28 | M4b was read after 25.6 hours. An independent review found a hole: when the disk and the copy outside did not fit but both said "open", the binder stayed open. Now it closes in every phase. M1 and M1b were repeated with the same seed, and M1b also with 11 other seeds, which show that the known limit can last for months. |
| 2026-12-28 | Also after the review: a try-it copy is made only with the first press, one visitor can no longer end the story of another, though many requests at once can still make others press again (503), requests over 64 KB are refused, a call to the copy outside has one limit for the whole call, and the documents say what "right" means in M2 and where git does not show the order of rules and runs. Not deployed yet. |
