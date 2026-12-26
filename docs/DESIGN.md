# Design

In Case of Me sleeps on a Fly.io Sprite. It wakes for a few seconds every hour to check the time, and asks its owner once a week if they are still there. If the owner stops answering and a person the owner chose confirms it, the family gets access to the owner's binder and can ask it questions.

This page says how it works and why. The numbers we promise to measure are in [PROTOCOL.md](PROTOCOL.md). What we found out about the platform is in [platform-verification.md](platform-verification.md).

**Status, December 27, 2026:** the release logic, storage, the inbox, the try-it page and answers with quotes work on the Sprite. Box is not connected yet.

## The rule that matters most

Opening the binder by mistake is worse than opening it late. So:

- **No model takes part in the decision.** A fixed state machine decides. A model is only used later, to find answers in documents.
- **Nothing opens on a timer.** Without a "yes" from the trusted contact, the binder stays closed forever.
- **The owner can always undo it.** One button press closes the binder from any state.

## The state machine

`core/machine.py` has one main function, `step(config, state, event, now)`. It returns the new state and a list of actions. It does no I/O and reads no clock, so the real app, the try-it page and the simulator all run the same code.

| State | What happens | What ends it |
| --- | --- | --- |
| `ACTIVE` | A check-in notice every 7 days. Answering sets the missed count to 0, and so does a cycle whose notice was not delivered. | 3 missed cycles in a row → `ALERTING` |
| `ALERTING` | Alerts to the owner every 12 hours. | Owner answers → `ACTIVE`. 72 hours after the first delivered alert, without an answer → `AWAITING_CONFIRMATION` |
| `AWAITING_CONFIRMATION` | The contact is asked, and reminded every 48 hours. Alerts to the owner go on. | Contact says "cannot answer" → `RELEASED`. Contact says "is fine" → `PAUSED`. Owner answers → `ACTIVE` |
| `PAUSED` | Quiet for 7 days. | Then `ALERTING`, with a new 72 hours. Owner answers → `ACTIVE` |
| `RELEASED` | Each family member gets their own link. | Owner answers → links revoked, everyone told, `ACTIVE` |

A confirmation that arrives before the 72 hours are over is written to the ledger and changes nothing. It is not remembered for later. Each run of alerts has its own episode id, and the contact's form carries it, so an answer from an earlier episode does not count either.

### When time looks wrong: hold

A Sprite can be restored to an older checkpoint, and its schedule can miss runs. Both can hide an answer that the owner has given. So on every tick and every answer from the contact, the machine first compares the time with what it last recorded. If the clock went back, or if the last tick is more than two hours old, it holds:

- the missed count goes back to 0 and the phase to `ACTIVE`,
- the episode, the confirmation form that belongs to it and any family link stop being valid,
- the gap is written to the ledger, and a new cycle starts.

The owner's and the contact's own links keep working. Going back in time can therefore not open the binder. The price is that every gap can delay a release by up to three weeks and 72 hours. A binder that is already open stays open, because locking the family out at every gap would be worse.

### Details that are easy to get wrong

- **Silence counts only if the question arrived.** A cycle counts as missed only when the ledger shows that its notice was delivered.
- **The owner always gets a full cycle.** Check-ins stay on a weekly grid, so a wake-up that is a few minutes late does not shift the following ones. If a notice goes out more than 12 hours late, its cycle is stretched to the next slot.
- **The 72 hours start when the first alert is recorded as delivered,** not when it was due or issued.
- **A confirmation is judged by the time, not by the last tick.** If the 72 hours are over but the wake-up that would notice is late, the contact's answer still counts.

### How we test it

- Unit tests for each transition, and named tests for each boundary (`tests/test_boundaries.py`), one second before and after.
- Hypothesis tests that try random orders and timings of events. They check that `RELEASED` is entered exactly when the three conditions in PROTOCOL.md hold, that only the owner leaves it, and that no idempotency key is ever used twice.
- A simulator (`eval/simulate.py`) that runs 1,000 random half-years through the real engine, with failed deliveries, missing ticks and restored disks mixed in. Its judge does not read the engine's state. It works from what was sent and what people did, with its own copy of the thresholds. A test weakens the rules on purpose and checks that the judge notices.

## Memory: one event, one transaction

`core/engine.py` handles an event in a single SQLite transaction. The new state, the ledger row, token changes and the messages to send are saved together or not at all. A message is therefore never sent for a change that was not saved.

### Ledger

A scheduled tick that does nothing only saves its time. Every other event becomes a row that carries the hash of the row before it. Editing, removing or reordering an old row breaks the chain, and `python -m app.manage status` says where.

A hash chain has limits. It cannot show that rows were cut off the end, and someone who can write to the file could recompute every hash. And because the ledger is on the same disk as the state, it cannot prove by itself that the disk was not taken back to an earlier moment.

### Opening an existing file

The file carries a format number. The app reads it before SQLite opens the file, and if it is not the current one the app stops, leaves the file as it is and says so. There is no conversion from older formats. Files that a killed process leaves next to the database are normal: SQLite uses them to repair it. The household database is written with `synchronous = FULL`. The try-it page's database uses a faster setting, because nothing in it has to last.

A new data folder is prepared by one command, `python -m ops.prepare_synthetic`, and only if it is empty. The web server and the tick never create a database by themselves, so a folder that went missing cannot come back as an empty household.

### Outbox

Messages wait in a table and go from `PENDING` to `SENT`. A process can die after a message was delivered but before that was written down. On the next run the message is still `PENDING` and goes out again, with the same idempotency key. What the recipient sees depends on where it is delivered:

| The receiver... | Result after a crash |
| --- | --- |
| accepts an idempotency key | the message shows up once, because the receiver drops the repeat |
| does not | **at least once.** The message can arrive twice, but it is never lost |

We cannot turn the second case into the first from our side, so each sink in the code declares which kind it is. The app has one sink: the inbox inside the app, which is of the first kind. Nothing is sent to a phone or by email. Tests kill the process before delivery, after delivery and after the record is written, for each waiting message in turn.

Two more rules keep old messages from confusing people. A newer message of the same kind replaces one that is still waiting. When the owner comes back, unsent alerts and release messages are cancelled.

Only one process delivers at a time. The lock belongs to the operating system, so it disappears with a process that dies.

If delivery fails, messages stay `PENDING` and the status command says so. Nothing is marked as sent because we hoped it was.

## Check-in links

Opening a link does not count as an answer. Mail programs and chat apps open links by themselves to show previews, and one of those must not report a person as alive. Only pressing the button, which sends a POST, counts.

The owner, the contact and each family member have their own page with their own inbox, behind a link with a 256-bit random token. The link to the binder is a separate one. It exists only while the binder is open and shows up in the family member's inbox. Every form carries a fresh id, so sending it twice changes things once. These tokens belong to this app. They are not keys to any outside service. Token pages send no referrer, are not cached and ask not to be indexed, and the server's access log is off.

## Keys to outside services

There are none on the Sprite. Pinecone and OpenRouter are Fly.io connectors, used when the answers were measured: the code calls a gateway address, and the gateway adds the credential outside the Sprite. `gateway/client.py` refuses to send a request that carries a credential header. The web service itself is started without any connection.

## Questions to the binder

1. Search finds the passages closest to the question. Pinecone turns the text and the question into vectors, so nothing of that runs in the app.
2. A free model at OpenRouter reads them and returns whether they answer the question, one quote and a short answer. If it says they do not, the family reads "I could not find that in the binder."
3. Code looks for the quote in the passages. Only case, spacing and character encoding may differ. The answer is shown only together with that quote and a link to its document.

If the model fails or its quote is not there, a method without a model takes over: search over single lines, Pinecone's reranker, a score threshold, and up to three lines copied word for word. If the question asks for a price, a phone number or a length of time and no such line is there, it refuses.

PROTOCOL.md, M2, says how this was chosen from four methods. Only the fictional binder goes to the free model, because free endpoints may keep what they are sent. A real household would need another model connection.

The check proves that the quoted words are in the document. It does not prove that they answer the question. PROTOCOL.md, M2, measures how often they do.

On the try-it page there are six questions to press and no free text. Their answers are the recorded ones from the measurement, committed in `demo/answers.json` (`ops/prepare_answers.py`), and shown letter by letter, with the Markdown signs of the document. The quotes are looked up in the documents again when the app starts. Pressing a button calls no model and no search service. Asking the binder live is not part of the web service.

Where the documents come from can be swapped (`binder/sources.py`): a local folder, or a Box folder that the app only ever reads.

## The try-it page

`/demo` gives each visitor their own pretend household and their own clock. "Skip 3 weeks" moves that clock and stops at every moment the scheduled wake-up would have acted. The state machine, engine and outbox are the ones the real app uses. The page shows all three inboxes. Nothing is sent, and the page says so.

Visitors cannot type or upload anything. They can move the clock, check in as the owner, answer as the contact and press preset questions, some of which the binder cannot answer.

Demo data is in a separate database file. A session ends 30 minutes after it was last used and is deleted at the next visit or tick, and one visitor cannot reach another's.

## Known limits

- Someone who can write to the Sprite's disk can change the state. The ledger helps to notice it, not to prevent it.
- The contact can lie. The owner is alerted for at least three days first, and can close the binder at any time, but what the family has already read cannot be unread.
- The only inbox is inside the app. "Delivered" means that the message is on the owner's page, not that the owner has seen it. The contact is the safeguard.
- A checkpoint that someone makes by hand while the binder is open will open it again when it is restored. The app makes no checkpoints by itself. The operator makes one, right after a deployment.
- The operator restores a checkpoint only with the public address closed, checks that the binder is locked, and compares any answer the owner gave in between.
- A restore to a copy less than two hours old is not noticed, because no gap is visible. An answer given in between is lost.
