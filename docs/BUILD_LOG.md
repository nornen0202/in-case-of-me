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
