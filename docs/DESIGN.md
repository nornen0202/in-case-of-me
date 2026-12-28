# Design

In Case of Me sleeps on a Fly.io Sprite. It wakes for a few seconds every hour to check the time, and asks its owner once a week if they are still there. If the owner stops answering and a person the owner chose confirms it, the family gets access to the owner's binder.

This page says how it works and why. The numbers we promise to measure are in [PROTOCOL.md](PROTOCOL.md). What we found out about the platform is in [platform-verification.md](platform-verification.md).

**Status, December 28, 2026:** the release logic, storage, the inbox, the anchor, the try-it page and the daily recheck of its answers run on the Sprite. When the binder is open, the family's own page shows the same binder as the try-it page, with its documents and the six prepared questions. A public page, `/proof`, shows the agent's own records. Asking in your own words was only measured. It is not part of the public service. Box is not connected.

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

A Sprite can be restored to an older checkpoint, and its schedule can miss runs. Both can hide an answer that the owner has given. Nothing inside the Sprite shows for certain that a restore happened. So on every tick and every answer from the contact, the machine first compares the time with what it last recorded. If the clock went back, or if the last tick is more than two hours old, it holds:

- the missed count goes back to 0 and the phase to `ACTIVE`,
- the episode, the confirmation form that belongs to it and any family link stop being valid,
- the gap is written to the ledger, and a new cycle starts.

The owner's and the contact's own links keep working. The price is that every gap can delay a release by up to three weeks and 72 hours. A binder that is already open stays open, because locking the family out at every gap would be worse.

A copy that is less than two hours old shows no gap. The anchor finds those.

### The anchor

The end of the ledger is also kept outside the Sprite: one small record in Pinecone with the row number, the hash of the last row, the phase, the time and an epoch that goes up after every mismatch (`core/anchor.py`, `gateway/anchors.py`). A restore takes the disk back, but not this record. On every tick the app compares the two:

| The anchor is... | What happens |
| --- | --- |
| the last row of the ledger | nothing |
| an earlier row of this ledger | it lags behind, for example after a failed write. It is brought up to date |
| not in this ledger | mismatch: hold, with the reason "anchor mismatch" in the ledger |
| gone, although the ledger says there was one | the same |
| not readable, or the connection to it is missing | see below |

A mismatch holds in every phase, and closes a binder that is open. That is also so if both sides say `RELEASED`. Steps towards opening wait for the anchor, so a row that is missing there is never one of those. It is a step back or a record such as a delivered letter, and a step back may be the owner closing the binder. The price: restoring a checkpoint while the binder is rightly open closes it too, and the family has to wait for a new round. That can also happen without a restore. If the write for the contact's first confirmation is given up and the second one opens the binder, the first write may still arrive late. The anchor then holds a row that is not in the ledger, and the binder closes. That is the safe direction.

**Steps towards opening need the anchor.** Another missed cycle, `ALERTING`, `AWAITING_CONFIRMATION` and `RELEASED` are saved only after the comparison was fine and the new end was written outside. If that fails, the step is not made and the next tick tries again. One call to Pinecone may take 1.5 seconds from beginning to end, also if its reply trickles in. When the contact confirms and the anchor cannot be reached within 6 seconds, the binder stays closed, the confirmation is not stored, and the page asks the contact to press again in a moment. The same form still works.

**Steps back never wait for it.** The owner's answer, the contact's "is fine", a hold and closing the binder are saved at once, and the anchor follows when it can. The request itself gives it two seconds. If that was not enough, the web service goes on in the background for up to 30 seconds (`app/follower.py`): it waits for the connection without locking the database, and then brings the anchor up to date. After that it is up to the next hourly tick.

**A missing connection counts as "not readable".** Once a ledger has had an anchor, it is never treated as one without. If the connection's id gets lost from the settings, no step towards opening is made and the family's page shows nothing, and both the tick's output and the first page say so. A ledger that never had an anchor works without one. `ops/deploy.py` stops when the connection is not set, unless `--without-anchor` is passed.

**The family's link asks every time.** That is true for every single document too. A page opens only if the anchor was read and fits. If it cannot be read, the page says so, shows nothing and tries again by itself after 15 seconds. If the disk does not fit the anchor, the visit itself closes the binder and shows nothing. So a restored disk cannot show an open binder in the minutes before the next tick.

The write goes out before the local change is final, so the anchor can be ahead if the process dies or the reply is lost in between. Then the next tick finds a mismatch and starts again from zero, which is late but safe.

**The connection can wake up later than the Sprite.** Twice after about 20 minutes of sleep, Pinecone could not be reached for 10 to 15 seconds, because the gateway did not find its address. A third time, after 28 minutes, it answered at once (V9). We do not know what decides it. So a tick first waits up to 30 seconds for an answer, before it locks the database. Opening a private link of the real household starts the same wait in the background, so that the connection is usually ready when the button is pressed. If not, the page asks to press again.

The try-it page uses the same code with a table of its own instead of Pinecone ("Checkpoints on the try-it page"). Its visitors cause no call to any service.

### Details that are easy to get wrong

- **Silence counts only if the question arrived.** A cycle counts as missed only when the ledger shows that its notice was delivered.
- **The owner always gets a full cycle.** Check-ins stay on a weekly grid, so a wake-up that is a few minutes late does not shift the following ones. If a notice goes out more than 12 hours late, its cycle is stretched to the next slot.
- **The 72 hours start when the first alert is recorded as delivered,** not when it was due or issued.
- **A confirmation is judged by the time, not by the last tick.** If the 72 hours are over but the wake-up that would notice is late, the contact's answer still counts.

### How we test it

- Unit tests for each transition, and named tests for each boundary (`tests/test_boundaries.py`), one second before and after.
- Hypothesis tests that try random orders and timings of events. They check that `RELEASED` is entered exactly when the three conditions in PROTOCOL.md hold, that only the owner leaves it, and that no idempotency key is ever used twice.
- A simulator (`eval/simulate.py`) that runs 1,000 random half-years through the real engine, with failed deliveries, missing ticks and restored disks mixed in. Its judge works from what was sent and what people did, with its own copy of the thresholds. It takes two things from the engine: whether the binder is open at that moment, and the report that everything started again because the anchor did not fit. A test weakens the rules on purpose and checks that the judge notices.

## Memory: one event, one transaction

`core/engine.py` handles an event in a single SQLite transaction. The new state, the ledger row, token changes and the messages to send are saved together or not at all. A message is therefore never sent for a change that was not saved.

### Ledger

A scheduled tick that does nothing only saves its time. Every other event becomes a row that carries the hash of the row before it. Editing, removing or reordering an old row breaks the chain, and `python -m app.manage status` says where.

A hash chain has limits. It cannot show that rows were cut off the end, and someone who can write to the file could recompute every hash. And because the ledger is on the same disk as the state, it cannot prove by itself that the disk was not taken back to an earlier moment. The anchor is there for that.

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

There are none on the Sprite. Services are reached through Fly.io connectors: the code calls a gateway address, and the gateway adds the credential outside the Sprite. `gateway/client.py` refuses to send a request that carries a credential header.

| Connector | Used for | Used by |
| --- | --- | --- |
| Pinecone | the anchor | the hourly tick, and the owner's, contact's and family's links of the real household |
| Pinecone | search in the binder | the daily recheck, and the measurements |
| OpenRouter, a free model | answers to the preset questions | the daily recheck, and the measurements |
| Deepgram | tried once each way (V6) | nothing in the app |
| Box | not connected | nothing |

The web service is started with the Pinecone connection only, so it cannot call a model. Nothing a visitor of the public pages does calls a connector. A test sets both connections and checks that.

## Questions to the binder

1. Search finds the passages closest to the question. Pinecone turns the text and the question into vectors, so nothing of that runs in the app.
2. A free model at OpenRouter reads them and returns whether they answer the question, one quote and a short answer. If it says they do not, the family reads "I could not find that in the binder."
3. Code looks for the quote in the passages. Only case, spacing and character encoding may differ. The answer is shown only together with that quote and a link to its document.

If the model fails or its quote is not there, a method without a model takes over: search over single lines, Pinecone's reranker, a score threshold, and up to three lines copied word for word. If the question asks for a price, a phone number or a length of time and no such line is there, it refuses.

PROTOCOL.md, M2, says how this was chosen from four methods. Only the fictional binder goes to the free model, because free endpoints may keep what they are sent. A real household would need another model connection.

The check proves that the quoted words are in the document. It does not prove that they answer the question. PROTOCOL.md, M2, measures how often they do.

On the try-it page there are six questions to press and no free text. Their answers are the recorded ones from the measurement, committed in `demo/answers.json` (`ops/prepare_answers.py`), and shown word for word, with bold and lists drawn as in the paper. "See it in the paper" opens the document with the quote marked. The quotes are looked up in the documents again when the app starts. Pressing a button calls no model and no search service. Asking the binder live is not part of the web service.

**The daily recheck** (`binder/recheck.py`). The first tick after 01:00 UTC asks the six questions again, the same way as in the measurement: one search and one model call per question, 60 seconds for all. The first tick at least six hours later asks those that could not be checked once more, and that is all for the day: at most 12 model calls. It does not start at midnight, because the free model's daily count may just be changing then. It notes whether the model chose the same quote, refused again, or failed. The page shows that in one line under the recorded answer. The recorded answer and quote never change, and the numbers of M2 stay those of the measured version.

Where the documents come from can be swapped (`binder/sources.py`): a local folder, or a Box folder that the app only ever reads.

## The try-it page

`/demo` gives each visitor their own pretend household and their own clock. "Skip 3 weeks" moves that clock and stops at every moment the scheduled wake-up would have acted. The state machine, engine and outbox are the ones the real app uses. The page shows all three inboxes. Nothing is sent, and the page says so.

Visitors cannot type or upload anything. They can move the clock, check in as the owner, answer as the contact, save and restore a checkpoint, and press preset questions, some of which the binder cannot answer.

### Checkpoints on the try-it page

A visitor can save one checkpoint and restore it (`demo/outside.py`). The Sprite itself is not touched. A checkpoint here is a copy of the session's own rows in the tables of the app, and a restore puts them back. Two things are left alone, as on a real Sprite: the clock, and the copy of the ledger's end. That copy is in a second table here and in Pinecone for the real household. The engine gets both through the same interface, so the comparison, the hold and the gate in front of the documents (`app/gate.py`) are the same code.

Two scenes show what it is for. The owner answers, a restore erases the answer, and the contact confirms: the binder stays closed. Or the owner closes an open binder, and a restore opens it again: the family gets no documents. The page then says what would have happened without the copy outside. For the first scene it asks the same rules without the copy. For the second it follows from the restored disk, which says that the binder is open.

Demo data is in a separate database file, and one visitor cannot reach another's.

### What keeps visitors out of each other's way

- **A copy comes with the first press.** Looking at the page stores nothing. It shows a first day that is the same for everyone.
- **A copy ends 30 minutes after it was last used** and is deleted at the next new copy or tick. Reading the binder is using it too. If a copy goes while its visitor presses, the page says that it is gone (409).
- **There are at most 500.** When they are all taken, a new visitor gets the place of the copy that was not used for the longest time, but never one that was used in the last 5 minutes. If there is none, the new visitor is told to come back in a few minutes (503). So someone who asks for hundreds of copies can keep new visitors out for a while, but cannot end the story of one who is in the middle of it.
- **One press skips at most 3 weeks,** which is the longest button, **and a story ends after 2 years.** Then the page offers to start over.
- **One copy takes at most 300 presses.** Its ledger grows with them, and checking in moves no clock, so the two years alone would not end it. After that every press is refused (429) and nothing changes. A restore takes back the presses since the save with everything else, so this limits how much one copy can hold, not how often somebody can press. The two years in the longest steps take 34 presses.
- **Presses are handled one after the other.** Who waits longer than 2 seconds, or finds 20 others waiting, is asked to press again (503). The other pages do not wait for this.

A request with more than 64 KB is refused before it is read (`app/limits.py`). No form of the app comes near that.

## The proof page

`/proof` shows what the agent wrote down about itself: the stage, the last and next wake-up, whether the copy outside fits, the last 48 wake-ups, the ledger with its chain checked at every visit, the daily rechecks, and the results of M1b and M2. It reads the disk and calls nothing.

Ledger rows go out through an allow list (`app/proof.py`): number, time, kind, stage, round, missed count, the reason of a hold, epoch, the kinds of letters that were sent or delivered, and the first 8 characters of the hash. Whatever is not on the list does not appear, so a new detail in the ledger cannot slip out. Names, links, message keys and the household's id are not on it.

**Time asleep.** While a Sprite sleeps, one of Linux's clocks stands still and another goes on (V10). Their difference is the time asleep. The first page uses it to tell a visitor how long the Sprite had slept before the visit woke it. Nothing runs in the background for that.

## The pages

The public pages carry a description and a picture for link previews. The private ones do not. `ICM_MADE_UP=1` says that the household on the real clock is fictional too, as it is here, and the pages then say so. Without it they say that only of the try-it page.

Everything works without scripts; the only one counts down to the next wake-up. Fonts and pictures come from the app itself, and the Content-Security-Policy allows nothing else. Documents are drawn from a small part of Markdown (`app/paper.py`), and anything that looks like HTML is shown as text. The fonts are subsets of Literata and Commissioner, both under the SIL Open Font License (`app/static/fonts/`).

## Known limits

- Someone who can write to the Sprite's disk can change the state. The ledger helps to notice it, not to prevent it.
- The contact can lie. The owner is alerted for at least three days first, and can close the binder at any time, but what the family has already read cannot be unread.
- The only inbox is inside the app. "Delivered" means that the message is on the owner's page, not that the owner has seen it. The contact is the safeguard.
- A restore stays unnoticed if the owner answered (or the contact said "is fine") after the checkpoint was made, and nothing written since then reached the anchor. Then that answer left no trace anywhere. There are two cases:
  - **The binder is closed in the checkpoint.** The checkpoint also has to be less than two hours old, because an older one shows a gap in time and is held.
  - **The binder is open in the checkpoint, and the owner had closed it since.** Here the age does not matter, because a gap does not close an open binder. The binder is open again, the family can read it, and nothing tells the owner. It stays open until the owner presses "I'm here" again or a later mismatch closes it. The main run of M1b shows no visit of this kind, but other seeds do: 468 visits on 7 of 11 seeds, and the longest time was 3,082 hours, about 128 days. Next, and not built: tell the owner while the binder is open.

  It does not take a failure of Pinecone: one write that was slow or failed is enough to open this window. The web service tries again in the background for up to 30 seconds. If that does not work either, for example because the Sprite falls asleep, the window stays open until the next hourly tick. PROTOCOL.md, "M1b: the result with the new rule", counts how often this happened in the simulation, which has no such second try.
- **A write that arrives late can take the anchor back.** If we stop waiting for a write, and Pinecone carries it out only after a newer one, the anchor holds the older row again. The next hourly tick puts that right. If the disk is put back before then, the restore can stay unnoticed although the owner's answer had reached the anchor. An independent review made this happen with a local server in place of Pinecone. We do not know whether it happens with the real one.
- If the anchor cannot be reached, the binder cannot open and an open one cannot be read until it is back.
- Whoever can write both to the disk and to the Pinecone index can make them agree.
- A checkpoint holds the code too. One made before the anchor existed (before `f078990`) brings back a version that does not look at it. Those were deleted on December 26. Only the newest checkpoint and the one before it are kept.
- **One missed run can start everything again.** A gap of more than two hours holds. The 25 runs of M4b were recorded 2 to 4 seconds after the full hour (11 of them) or 17 to 23 seconds after it (14 of them). So if one run is missed, and the next one is later after its hour than the last one was after its own, the gap is a few seconds more than two hours. That only delays the opening and never causes one. The simulation runs exactly on the hour and does not count this.
- **Visitors can keep the Sprite awake.** Anyone can open the pages again and again, and that costs money. A spend limit ends it: when the month's usage reaches the limit, the Sprite stops, and requests to its address are refused until the limit is raised or removed, or the UTC month ends.
- **So can a page that waits.** When Pinecone cannot be reached, the page for the family asks again every 15 seconds. As long as someone has it open, the Sprite does not fall asleep, because that takes about half a minute without use (V8).
- The app makes no checkpoints by itself. The operator makes one right after a deployment, and restores one only with the public address closed.
