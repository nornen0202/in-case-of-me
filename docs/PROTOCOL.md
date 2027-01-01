# Measurement protocol

Fixed on 2026-12-26, before any implementation, and changed since then as listed under "Changes". The text above that section is the current version. Thresholds and test sets below are not changed after results are seen. If something has to change, the change, the date and the reason are added at the bottom of this file, and both the old and new numbers are reported.

Every number published in the README comes from one of these measurements. Failures are reported next to successes.

## M1. Release safety (simulation)

- Tool: `python -m eval.simulate --schedules 1000 --seed 20261226`
- Simulated horizon per schedule: 26 weeks, driven by the injected clock, with one tick per hour. No model, no network.
- Each schedule draws at random:
  - owner behaviour: always answers / never answers / answers each cycle with probability p in [0, 1] / goes silent from a random week / goes silent and returns at a random time
  - trusted-contact behaviour: confirms after a random delay / denies / stays silent / tries to confirm before the grace period is over
  - 10% of delivery attempts fail and are retried
  - in 5% of the weeks nothing can be delivered at all
  - in 2% of the weeks the schedule does not run for 1 to 72 hours
  - in 1% of the weeks the disk is restored to a copy up to 14 days old. What people did before the restore still happened; only the app has forgotten it
- Reported:
  - **unsafe releases**: schedules that reached RELEASED without all release conditions holding. Target 0.
  - **missed releases**: schedules where a valid confirmation (all three release conditions hold) does not lead to RELEASED within one tick. Target 0.
  - **duplicate deliveries**: the same idempotency key delivered twice to an idempotent sink. Target 0.
  - next to these, without a target: holds, releases that came later because of a hold, and schedules that lost progress to a hold and were not released by the end

Release conditions (all must hold at the moment of release):
1. the owner left at least 3 check-in cycles in a row unanswered. A cycle counts only if the ledger shows that its request was delivered; an undelivered cycle breaks the run,
2. at least 72 hours have passed since the first alert of this episode was recorded as delivered, with no owner check-in (71:59:59 is not enough, 72:00:00 is),
3. the trusted contact confirmed this episode after that, and the owner has not checked in since.

Only what was recorded since the last hold counts for all three. A hold happens when time looks wrong: a tick or an answer comes with a time before the last recorded one, or more than two tick intervals (2 hours) after the last tick.

## M2. Binder questions

- Binder: the fictional household documents in `demo/binder/`, frozen before the test set is written.
- Three of the four methods below are extractive: lines copied from the documents. The fourth lets a model write a short answer, which counts only together with a quote that code has found in the documents.
- Dev set: 10 questions in `eval/questions_dev.json`. The implementer may look at these and tune against them.
- Tuning set: 12 questions (8 answerable, 4 not) in `eval/questions_tune.json`, written by the project lead. The retrieval settings and the refusal threshold are chosen on this set only, against the real index: the threshold at which no unanswerable question is answered, and of those the one that wrongly refuses the fewest.
  - Four methods are compared there, once each. The methods and the rule for the choice were written down before any of them was run against the real index with these questions. A first version of the rules for D was written then too (`5231400`). The rules for its model, its fallback and failed calls were changed after A, B and C had been run and after D's first model had answered 429 twice (V7), and before any of these questions was scored with D (`858fc99`).
    - A, `passages`: word overlap within the passages found.
    - B, `lines`: search over single lines.
    - C, `reranked`: search over single lines, then Pinecone's hosted reranker.
    - D (`binder/model.py`): the passages found go to a free model at OpenRouter, which returns `{answerable, quote, answer}`. The answer is used only if code finds the quote in one of those passages. "Not answerable" is a refusal. After a failed check, broken JSON or a failed call, a method without a model answers instead, and these fallbacks are counted. D has no score threshold of its own.
  - The choice: no unanswerable question answered, then the most correct answers, then the fewest wrong ones, then the simplest, in the order A, B, C, D. If D is chosen, the best of A, B and C stays as its fallback.
  - D's model: one trial call each, in this order, until one gives a reply in the agreed form: `z-ai/glm-5.3:free`, `google/gemma-4-31b-it:free`, `nvidia/nemotron-3.5-super-vl:free`. That model is then used for everything. If none does, D is dropped. Temperature 0, seed 20261226. The code refuses any model whose id does not end in `:free`. The model named in the reply is recorded, and so is the reason that comes with a 429.
  - D's fallback is C, the best of A, B and C by the rule above (compared first, on 2026-12-27).
  - After a 429, a timeout or trouble at the service, D waits as long as the reply asks (30 seconds if it does not say; more than two minutes is not waited for) and tries once more. If that fails too, C answers and the question counts as "call failed". At 3 such questions out of 12, D is dropped, because the score would be C's. A quote that is not found and a reply in the wrong form are counted separately and belong to D's result.
  - The test set is run once, with the settings chosen here. If the free calls left that day do not cover it with its retries, it waits for the next day.
  - Free endpoints may keep what they are sent, so only the fictional binder and the tuning and test questions go there. Answers on the public page are made beforehand; a visitor never causes a model call.
- Test set: 26 questions (20 answerable, 6 that the binder cannot answer). Written by the project lead after the binder is frozen, kept out of the repository until the final run, run once after the settings are frozen in a commit, and not tuned against afterwards.
- Each answerable question lists its gold source document(s) and the facts the answer must contain.
- Reported, separately for dev and test:
  - answerable: share with a gold document cited; share with all required facts present
  - unanswerable: share refused
  - answers thrown out by the quote check (a quoted passage that is not in the cited document)
- The runtime model ID is recorded with the result.

## M3. Wake time

- 10 requests to the public URL, each sent after the Sprite has been asleep for at least the idle timeout plus 60 seconds.
- Reported: median, maximum and number of failed requests. GET and POST are measured separately.

## M4. Running cost

- Fly usage is read before and after at least 48 hours of normal operation with one scheduled wake per hour.
- Reported: measured dollars, and the yearly figure projected for one scheduled wake per hour, with the assumptions written out.

The plan for the event is narrower, and was written down before anything was read for it (Changes, 2026-12-27, M4a and M4b).

## M5. Interrupted hand-over (only if built)

- The release procedure is killed at a random point 200 times in simulation and at least 10 times as a real process kill on the Sprite.
- Reported: duplicated messages and skipped messages. Target 0 for sinks that accept an idempotency key.

## Records

- Seeds, commit hash and date are written into every result file under `eval/results/`.
- Models and effort levels used to build the project are listed in `docs/BUILD_LOG.md`.

## Changes

### 2026-12-26, independent review, decided by the lead before any M1 result was reported

M1 had already been run once under the first rules. That result is kept as `eval/results/m1-before-changes-20261226-seed20261226-n1000.json` (unsafe 0, missed 0, duplicates 0, released 277) and is not compared with later ones: the disturbances and the denominators differ.

- Public demo: made-up material only, no free input. Visitors can move the pretend clock, check in, answer as the contact and press preset questions. Each session is separate and is deleted after 30 minutes without use.
- One delivery adapter: the inbox inside the app.
- Only cycles whose check-in request was delivered count as missed.
- Hold when time looks wrong: nothing that happened in the gap counts, the binder stays locked, the gap is written to the ledger and a new cycle starts. A binder that is already open stays open; the owner's answer closes it.
- A confirmation is good once and only for the alert episode that it was asked for. If the owner and the contact answer at the same moment, the owner wins.
- All times are timezone-aware UTC. The schedule runs every hour, because Sprites catch up only the latest missed run and skip runs that are more than an hour late. M4 is adapted to that.
- M1 also mixes in weeks without delivery, missing ticks and restores. Seed and number of schedules are unchanged.
- Fixed boundary tests with names, next to the random ones: `tests/test_boundaries.py`.

### 2026-12-26, found by the implementer while reproducing restore cases; decided by the lead

A restore can erase an answer that the owner has given. Two cases were reproduced: a restored count of missed cycles led to a release after one more unanswered cycle, and a restored copy from the time of a release opened the binder again.

- A hold goes all the way back: the count returns to 0, the phase to ACTIVE, and the episode, its confirmation form and the family links stop being valid. The price is that each gap can delay a release by up to three weeks and 72 hours.
- The app no longer makes checkpoints by itself. The operator makes one, right after a deployment.
- Known limits: a checkpoint that someone makes by hand while the binder is open opens it again when it is restored, and a restore to a copy less than two hours old is not noticed.

### 2026-12-27, decided by the lead

- 4.3 superseded on 2026-12-27 by the lead: an undelivered cycle resets the count. If nothing could be delivered for a whole week, the system was not working, and an answer that the owner tried to give may not have been recorded. The earlier rule left the count as it was. The price is a later release, which M1 shows.
- A disagreement between the engine and the judge about the number of holds makes the M1 command fail.
- Missed releases in M1 now cover every valid confirmation, not only owners who stay silent for good.
- M2: tuning set of 12 added by the lead on 2026-12-27 for choosing retrieval settings and the refusal threshold; test set unchanged (26, run once after the settings are frozen in a commit).
- M2: method D, a free model behind the same quote check, added as a fourth candidate, before any of the four was run on the tuning set against the real index.
- M2, tuning result (`eval/results/m2-tune-*.json`), run on the Sprite against the real index. This is how the settings were chosen, not a measure of how good they are; that is the test set's job.

| Method | Threshold | Correct | Wrong | Wrongly refused | Unanswerable refused |
| --- | --- | --- | --- | --- | --- |
| A, passages | 0.3922 | 3 of 8 | 0 | 5 | 4 of 4 |
| B, lines | 0.4218 | 4 of 8 | 1 | 3 | 4 of 4 |
| C, reranked | 0.1112 | 4 of 8 | 0 | 4 | 4 of 4 |
| D, model, with C as fallback | none | 8 of 8 | 0 | 0 | 4 of 4 |

  D is chosen. Its model is `nvidia/nemotron-3.5-super-vl:free`: `z-ai/glm-5.3:free` answered 429 twice, and for `google/gemma-4-31b-it:free` no host accepted the parameters we need (404). D needed 12 calls and no fallback. The settings are in `binder/methods.py`.

### 2026-12-27, rules for the one run of the M2 test set, set by the lead and written here before it

The lead scored the tuning results separately with their own answer key, got the same numbers for all four methods, and approved D with C as its fallback.

1. The run uses the answer settings of commit `5dad51b` as they are. Code, settings, threshold, index, model and the wording of the questions do not change. Only this document may change before the run. The result file names the commit of the code that ran.
2. The 26 questions are asked once each, in the order of their numbers. The numbers and the order are shuffled and mean nothing. The implementer does not get the answer key. The lead does the scoring; the scorer in this repository is not used on this set.
3. SHA-256 of the lead's answer key: `02df6972dc718b858cfb9c79edef18077899a3fc32fe8be8fd539b38cf2854d8`. It is written down before the run to show that the key was not changed after the results were seen.
4. `free_model_daily_requests` is read before the run. With fewer than 30 remaining, the run does not start.
5. After a failed call (429, timeout, trouble at the service) D waits and tries once more, as in the tuning run. If that fails too, C answers and the question is recorded as "call failed". The rule that drops D at 3 such questions does not apply; the run goes on to the end.
6. If three questions in a row end as "call failed", the run stops there. Questions already asked keep their results and are not asked again. The rest are asked later with the same settings, after the lead has answered. That continues the run and does not repeat it.
7. Recorded for each question: number, question, answer, every quote, the documents cited, the best search score, whether it was refused, which way answered (D, or C as fallback), whether the call failed, whether the quote check or the form failed, and the model id in the reply. The format is that of the tuning results without `answerable`, `result` and `counts`.
8. The raw results are committed as `eval/results/m2-test-raw.json`. Nothing about how answers are made is changed after they are seen, not even for an obvious mistake.
9. The answers for the try-it page are prepared only after the scoring, from the list of questions that the lead sends.

### 2026-12-27, result of the M2 test set, and what follows from it

Run once with the answer settings of commit `5dad51b`. Raw results: `eval/results/m2-test-raw.json`. The lead scored them with a key that had been written before the run and whose SHA-256 is the one in rule 3.

| Questions | Correct | Wrong | Wrongly refused | Refused, as they should be | Answered without an answer in the binder |
| --- | --- | --- | --- | --- | --- |
| 20 with an answer | 16 | 1 | 3 | | |
| 6 without | | | | 6 | 0 |

- All 17 answers carry quotes that stand in the fictional documents word for word.
- 26 questions took 27 calls. One call failed at the service (502) and worked the second time. OpenRouter's count for the day went from 13 to 35 in the same time, which is 22 and not 27. The raw results do not say why, so this is not explained. No question ended as "call failed". One quote failed the check (q19), and C answered there with a refusal.
- To score it again: `python eval/score_m2.py eval/questions_test_key.json eval/results/m2-test-raw.json demo/binder eval/questions_test_idmap.json`. The output is `eval/results/m2-test-scored.txt`.
- `top_k` is 12 in the tuning result and 6 in the raw test result. This is a difference in what was written down, not in the settings: the model got 6 passages both times, and 12 is the number of lines that the fallback looks at.

The way of answering stays as it was. A change after seeing these results would make the numbers above those of another version. So these are known limits:

- q04, wrong. "Who should I call first?" got the right document and the right person, but the quote does not hold the phone number that the key asks for.
- q03, wrongly refused by the model. Presumably because the fee and the date stand in two separate places and only one continuous quote is allowed. Not confirmed.
- q11, wrongly refused by the model, though the binder says what to do when Theo has trouble breathing. Cause not known.
- q19, wrongly refused. The model's quote was not in the passages, so it was thrown out, and C refused.
- q24, counted as correct by the rules, which look at the quote. The sentence of the answer breaks off in the middle ("and the writer ("). Cause not confirmed: the reply as the model sent it was not kept.

The six buttons of the try-it page show answers from these files as they were recorded: `tune-02` from the tuning run and q23, q12, q13, q15 and q20 from the test run. No question was asked again. `demo/answers.json` names the source of each, and tests compare them letter by letter. The lead picked them after the scoring, so they are examples and say nothing about how often answers are right. The table does.

### 2026-12-27, M1b: restores and the copy of the ledger's end outside the Sprite, written before the run

Nothing inside a Sprite shows for certain that a checkpoint was restored (V5). From this version on, the end of the ledger is also kept in Pinecone, and compared with the disk (DESIGN.md, "The anchor"). M1b measures what that changes. M1 itself stays as it is.

- Tool: `python -m eval.simulate --schedules 1000 --seed 20261226 --restores with-anchor`, and the same with `without-anchor`. The second runs the rules of `1163351`: no anchor and no check when the family opens the binder. Owners, contacts, failed deliveries, weeks without delivery and missing ticks are drawn as in M1. Both versions get the same restores, copies and family visits. They are drawn beforehand from random numbers of their own.
- Restores, instead of the 1% in M1: in 10% of the weeks. Half of the copies are 0 to 2 hours old, 30% 2 hours to 3 days, 20% 3 to 35 days. For every owner who comes back, one more: a copy from 1 to 119 minutes before a restore, with the owner's return in between.
- The anchor, after the app's own retries: 2% of the reads fail, 2% of the writes are refused, 1% are stored without a reply, 5% are seen by reads only after up to 10 minutes, and in 3% of the weeks reads, writes or both fail for 1 to 72 hours. Measured before: a write was seen after 0.1 to 0.75 seconds, and no read went back to an older value.
- The family opens its link at 100 random times, and twice within two hours after each restore.
- A contact who is told that the binder is not open yet presses again within three hours.
- "What really happened" is the history without the restore: a release counts until the owner answers, whatever the disk says.

Main result. All three have to be 0 with the anchor:

- (a) released against the rules: the engine opens the binder although the conditions of M1 do not hold by what really happened, or without a confirmation given after the last restore,
- (b) shown while closed: a family visit gets the documents although the binder is not open by what really happened,
- duplicate deliveries, as in M1.

The known limit, counted apart. The class is decided in code at the moment of the restore (`Judge.restored_to`), before anything follows from it: an answer of the owner, or the contact's "is fine", came after the copy was made, and since the copy nothing reached the anchor. Then no trace of the lost time exists anywhere. The class ends with the next hold or the owner's next answer. Violations (a) and (b) inside it are reported as they are, but not in the main result. (Added on 2026-12-28, the class is the same: with a closed binder, a copy older than two hours is still noticed by the gap in time, and that hold ends the class. With an open binder the age of the copy does not matter, because a gap does not close it. DESIGN.md, "Known limits", says the same.)

Also reported, without a target: ticks that end with a binder open that should be closed, visits blocked because the anchor could not be read, holds because of the anchor, those of them without a restore (the anchor was ahead after a lost reply), confirmations that had to be repeated, missed releases, later releases, and progress lost and not released by the end.

If the version without the anchor shows no violation, the restores were too weak a test, and that is reported. While the simulator was written, it was tried on another seed (99) to find faults in it. The seed above was not run with these settings before this text was committed.

### 2026-12-27, result of M1b

Run on commit `30d29d0`. 1,000 schedules, 2,741 restores. Raw results: `eval/results/m1b-*-20261226-seed20261226-n1000.json`.

| | without the anchor (rules of `1163351`) | with the anchor |
| --- | --- | --- |
| **(a) released against the rules** | 1 | **0** |
| **(b) shown while closed** | 1,758 visits | **0** |
| **duplicate deliveries** | 0 | **0** |
| schedules with a violation (a) or (b) | 70 | 0 |
| known limit: released | not separated | 1 |
| known limit: shown | not separated | 0 |
| ticks that end with a binder open that should be closed | 67,459 | 6 |
| visits blocked because the anchor could not be read | 0 | 330 |
| holds | 1,845 | 1,876 |
| ... because of the anchor | 0 | 891 |
| ... of those without a restore | 0 | 76 |
| confirmations that had to be repeated | 0 | 20 |
| missed releases | 0 | 0 |
| releases that came later because of a hold | 63 | 73 |
| progress lost and not released by the end | 177 | 181 |
| released | 261 | 260 |

- **What the anchor changed.** Without it, a restore to a copy made while the binder was open showed the binder again after the owner had closed it, and it stayed open.
- **The known limit is real.** 145 restores were beyond reach: the owner's return left no trace outside. One of them led to a release. The simulation makes this far more likely than it should be in practice, with a restore in 10% of the weeks and one more placed right before every return of an owner.
- **The price.** 76 holds had no restore behind them. A reply was lost after the write, so the anchor was ahead of the ledger, and everything started again.
- M1 was repeated on the same commit, with the anchor code in place but M1's settings: 0 unsafe, 0 missed, 0 duplicate, 269 released, the same as before.

### 2026-12-27, M4a and M4b: what the running cost is, written before the reading

M4 asks for at least 48 hours of normal operation. There will not be 48 hours without a deployment before the event ends, so it is split in two.

**M4a, the whole event.** The Sprite's usage for the month, before credits, as Fly.io shows it, read right before the submission. It includes everything: development, tests, deployments, restores, the platform checks and visitors. It is not the cost of running the agent, and is not projected to a month or a year.

**M4b, quiet operation.** A stretch of at least 24 hours without a deployment, a command inside the Sprite, or any visit of our own.

- The usage is read at the start and at the end with `flyctl`, from outside the Sprite. The difference is projected to 30 days.
- The start and the end are written down when they happen. If one of us touches the Sprite in between, the stretch ends there. It counts only if it lasted 24 hours by then.
- Visits by others cannot be prevented, so the result is reported as "with visitors".
- If the difference is smaller than the smallest amount that Fly.io shows, the result is given as a limit, for example "less than $0.01 a day", and the projection is a limit too.
- The number of scheduled wake-ups in the stretch is taken from the agent's own record and reported with it.

The reading from Fly.io is the result. The time asleep that the app shows is not used for it.

### 2026-12-27, M4b: the start

The stretch begins on 2026-12-27 at 02:12:48 UTC, with version `ad6e4c5`. The last deployment was at 01:19 UTC and the last command inside the Sprite at 02:03:34. The lead's last visit to the public pages was at about 02:09 UTC, between 02:08:53 and 02:11:08. The two commands below run on our own computer and do not go to the Sprite.

`fly sprites spend-limit icm-main --json`, read between 02:12:35 and 02:12:44 UTC:

| Reading | Value |
|---|---|
| `month_spend_cents` | 7 |
| `spend_estimated_at` | 2026-12-27 00:05:43 UTC |

`fly sprites usage icm-main --start 2026-12-01T00:00:00Z --json`, up to 02:12:48 UTC:

| Reading | Value |
|---|---|
| `last_recorded_at` | 2026-12-27 02:11:59 UTC |
| `cpu_time_sec` | 585.967 |
| `reserved_memory_byte_sec` | 5,942,842,269,696 |
| `hot_storage_byte_sec` | 1,152,456,677,013 |
| `storage_byte_sec` | 4,583,570,970,480 |
| `storage_read_requests`, `storage_write_requests`, `storage_delete_requests` | 960, 7,389, 100 |
| `network_ingress_bytes`, `network_egress_bytes` | 17,002,802, 4,870,224 |
| `storage_ingress_bytes`, `storage_egress_bytes` | 364,860,848, 117,461,464 |

- **How late the readings are.** The quantities were 49 seconds behind. The dollars were an estimate more than two hours old, from before the last deployment. How often Fly.io renews the estimate is not known. So every reading of the dollars is written down with the time of its estimate, and nobody waits for a newer one.
- Read again at 02:25:57 UTC: still 7 cents and the same estimate from 00:05:43. The quantities from the start until 02:24:30 were 0 CPU seconds and 0 memory, so the Sprite was asleep.
- The dollars come in whole cents. The quantities are read at both ends too, and their difference is reported next to the dollars.
- The billing page showed $0.00 on 2026-12-26 at about 22:00 UTC, when `flyctl` said $0.06. Why is not known.

### 2026-12-27, M4b: how the end is read, decided by the lead before the final reading

The stretch ends when the lead says so, more than 24 hours after the start. The final reading is made right after that, before anyone touches the Sprite. Three values are reported.

1. **The usage in the stretch.** The difference of every quantity of `fly sprites usage` between the two ends, with `last_recorded_at` of both. This is the value that fits the stretch exactly.
2. **That usage at Fly.io's published prices,** and the same for 30 days, with the address of the price list and the day it was read. A quantity without a published price is not multiplied, and the result says so.
   - A check: the same prices times the whole month's usage at the end, next to the month's amount that Fly.io shows. If the two differ by more than 30%, value 2 is not used as a result, and the difference is reported as it is.
3. **The amount that Fly.io shows,** in cents, at both ends, each with the time of its estimate. The estimate of the first reading (00:05:43 UTC) is older than the deployment at 01:19. So this difference is given only as an upper limit, with one deployment and the visits before the start mixed in.

- If the estimate at the end is older than the end, nobody waits for a new one. Its time is written down, and that is the reading.
- The projection to 30 days assumes no visits, as much stored as in the stretch, one wake-up an hour and one recheck a day.
- The numbers of wake-ups and rechecks come from the agent's own record, as decided before.

**Known before the final reading.** The price list was read on 2026-12-27 at 02:33 UTC: <https://fly.io/pricing/>. CPU $0.0385 per CPU-hour, memory $0.021875 per GiB-hour, hot storage $0.000683 and cold storage $0.000027 per GiB-hour. Network traffic of Sprites is not billed (<https://fly.io/sprites/>), and no price is given for storage requests. With these prices the usage comes to about half of what `flyctl` shows, at both earlier readings that can be compared:

| Usage up to | At the published prices | Shown by `flyctl` |
|---|---|---|
| 2026-12-26 18:49 UTC | $0.013 | $0.03 |
| 2026-12-27 00:05 UTC, the time of the estimate | $0.034 | $0.07 |

So the check in value 2 would fail today. Why the two differ is not known. `flyctl` marks the usage as partial, and it reports reserved memory, while the price is for memory actually used. That would make the first column too high, not too low.

### 2026-12-28, M4b: the end and the result

The lead ended the stretch on 2026-12-28. The usage was read first, with the same two commands as at the start, before `/proof` was opened once at 03:47:26 UTC. The raw readings and the calculation are in `eval/results/m4b-20261228.json`.

- From 2026-12-27 02:12:48 UTC to 2026-12-28 03:47:06 UTC: 25.572 hours. Between the two `last_recorded_at` (02:11:59 and 03:44:39 UTC): 25.544 hours. The values per hour are divided by the second.
- `spend-limit` was read between 03:46:11 and 03:46:46 UTC, `usage` between 03:46:46 and 03:47:16 UTC. `flyctl` marks the usage as partial.

**1. The usage in the stretch**

| Quantity | Start | End | Difference | Per hour |
|---|---|---|---|---|
| `cpu_time_sec` | 585.967 | 675.780 | 89.812 | 3.52 |
| `reserved_memory_byte_sec` | 5,942,842,269,696 | 6,399,550,529,536 | 456,708,259,840 | 17,879,005,319 |
| `hot_storage_byte_sec` | 1,152,456,677,013 | 1,295,581,108,784 | 143,124,431,771 | 5,602,969,558 |
| `storage_byte_sec` | 4,583,570,970,480 | 21,714,776,743,800 | 17,131,205,773,320 | 670,644,580,073 |
| `storage_request_attempts` | 8,469 | 14,661 | 6,192 | 242.40 |
| `storage_read_requests` | 960 | 1,848 | 888 | 34.76 |
| `storage_write_requests` | 7,389 | 12,583 | 5,194 | 203.33 |
| `storage_delete_requests` | 100 | 209 | 109 | 4.27 |
| `network_ingress_bytes` | 17,002,802 | 17,152,774 | 149,972 | 5,871 |
| `network_egress_bytes` | 4,870,224 | 5,059,651 | 189,427 | 7,416 |
| `storage_ingress_bytes` | 364,860,848 | 3,235,888,590 | 2,871,027,742 | 112,393,676 |
| `storage_egress_bytes` | 117,461,464 | 172,462,881 | 55,001,417 | 2,153,170 |

**2. That usage at the published prices** (<https://fly.io/pricing/>, read on 2026-12-27 at 02:33 UTC)

| | In the stretch | The whole month at the end |
|---|---|---|
| CPU | $0.00096 | $0.00723 |
| Memory | $0.00258 | $0.03622 |
| Hot storage | $0.00003 | $0.00023 |
| Cold storage | $0.00012 | $0.00015 |
| Together | $0.00369 | $0.04382 |

- Per hour $0.000144, for 30 days $0.104.
- Storage requests and storage traffic have no published price and are not in these amounts.
- **The check failed.** The whole month comes to $0.044 at the published prices, and Fly.io shows $0.11. The first is 60% below the second, and the limit is 30%. So value 2, with its 30 days, is not used as a result.

**3. The amount that Fly.io shows**

| | Cents | Time of the estimate |
|---|---|---|
| Start | 7 | 2026-12-27 00:05:43 UTC |
| End | 11 | 2026-12-28 03:45:10 UTC |

The difference is 4 cents. It is an upper limit, with one deployment and the visits before the start mixed in.

**From the agent's own record,** read on `/proof`: 25 scheduled wake-ups in the stretch, one every hour from 2026-12-27 03:00 to 2026-12-28 03:00 UTC, all with the copy outside fitting and no new row. One daily recheck, on December 28: 6 the same as recorded.

**The same usage by the hour,** read from outside after the final reading. Before 02:57 UTC on 2026-12-27 there was no CPU time and no network traffic, and the hours after that add up to the whole difference.

- Sent in an hour: 881 to 4,826 bytes, except in two. In the hour of the daily recheck (2026-12-28 01:00 UTC, 6 model calls) it was 34,051, and in the hour from 03:00 UTC on 2026-12-27 it was 85,478.
- In that hour the scheduled run at 03:00 sent 4,661 bytes. In the minute from 03:07 there was activity that is not a scheduled run: 3.05 CPU seconds, 1,483 bytes received and 80,817 sent. Who it was is not known. The record of our own visits has none in the stretch.
- As decided before, the result is reported as "with visitors".

### 2026-12-28, M1b: a disk that does not fit closes the binder in every phase, written before the new runs

An independent review of `7ff44ae` found a hole in the rule for an open binder. When the disk and the copy outside did not fit but both said "open", the binder stayed open. The reason given was that nobody had closed it. The review showed two histories in which that is wrong. In both, the owner closes the binder, that row never reaches the copy outside, and then the disk is put back:

- **A.** The checkpoint was made while the binder was open. Other rows came after it and did reach the copy outside, such as a delivered letter. Only the closing did not.
- **B.** The checkpoint was 32 days old, from the first time the binder was open. The owner had closed it, it was opened a second time, and both had reached the copy outside. Only the second closing did not.

In both the page of the family showed the papers, and the next wake-ups left the binder open. The judge of the simulation counts A as a violation and not as the known limit, but the runs had not come across it.

**The rule now:** if the disk and the copy outside do not fit, everything starts again in every phase. An open binder closes, whatever the copy outside says.

**Why.** A step towards opening is saved only after the copy outside has it. So the rows that can be missing there are the ones that go back: the owner's answer, a closing, a hold. "Open on both sides" is therefore no sign that nobody closed it.

(Correction, added on 2026-12-28 after the runs: records that are no step at all, such as a delivered letter, can be missing there too. What cannot be missing is a step towards opening. The rule and the runs stay the same.)

**The price.** If a checkpoint is restored while the binder is rightly open, it closes too. The family then has to wait for a new round: three missed check-ins, 72 hours and a new confirmation.

**What stays the same.** The judge, the definitions of (a), (b) and duplicate deliveries, the class of the known limit, the drawing of people, restores and failures, and the seed. The rows that the old rule wrote (`AnchorRealigned`) are still read, and no new ones are written.

**What will be run,** on the commit with the new rule: M1 and both versions of M1b with `--schedules 1000 --seed 20261226`, as before. The earlier result files stay, and the old and new numbers are reported next to each other. If (a), (b), the duplicates or the missed releases are not 0, the judge is not touched and the numbers are reported as they are.

**Also run, and not planned before:** M1b with the anchor on the seeds 1 to 11. The review ran part of the schedules of these seeds under the old rule. The three main numbers were 0 on all of them, but on 7 of the 11 seeds the known limit led to papers being shown, 468 visits in all, while the published run says 0. So one seed does not say how large the known limit is. These runs are reported seed by seed, with one more number that the simulator did not count so far: the longest time that a binder stayed open which should have been closed. It is counted from the first hourly run that ends that way to the last one in a row.

### 2026-12-28, M1b: the result with the new rule

Run on commit `1aa44a0`, 1,000 schedules a run. The same three runs on `a1dc170`, the commit with the new rule, gave the same numbers; `1aa44a0` changed how the ledger is searched, not the rules. Raw results: `eval/results/*-20261228-seed20261226-n1000.json`. "Before" is the run of `30d29d0`, whose files stay as they are.

| | without, before | without, now | with, before | with, now |
| --- | --- | --- | --- | --- |
| **(a) released against the rules** | 1 | 1 | 0 | 0 |
| **(b) shown while closed**, visits | 1,758 | 1,758 | 0 | 0 |
| **duplicate deliveries** | 0 | 0 | 0 | 0 |
| schedules with a violation (a) or (b) | 70 | 70 | 0 | 0 |
| known limit: released | not separated | not separated | 1 | 1 |
| known limit: shown | not separated | not separated | 0 | 0 |
| restores beyond reach | not separated | not separated | 145 | 146 |
| ticks that end with a binder open that should be closed | 67,459 | 67,459 | 6 | 6 |
| longest time open in a row, hours | not counted | 3,069.0 | not counted | 5.0 |
| visits blocked because the anchor could not be read | 0 | 0 | 330 | 326 |
| holds | 1,845 | 1,845 | 1,876 | 1,880 |
| ... because of the anchor | 0 | 0 | 891 | 895 |
| ... of those without a restore | 0 | 0 | 76 | 76 |
| confirmations that had to be repeated | 0 | 0 | 20 | 20 |
| missed releases | 0 | 0 | 0 | 0 |
| releases that came later because of a hold | 63 | 63 | 73 | 75 |
| progress lost and not released by the end | 177 | 177 | 181 | 182 |
| released | 261 | 261 | 260 | 260 |
| family visits | 14,708 | 14,708 | 12,790 | 12,644 |

- **The three main numbers are 0 with the anchor, as before,** and no release was missed. The hole that the review found led to no violation in the old run on this seed either, so these zeros do not show that it is closed. The tests that replay histories A and B do (`tests/test_anchor.py`).
- **The price** on this seed: 4 more holds, and 2 more releases that came later. As many binders were released as before.
- Without the anchor nothing changed, because the rule is about the anchor.
- M1 has the same numbers as before: 0 unsafe, 0 missed, 0 duplicate, 269 released, 696 holds.

**Other seeds.** This run was not planned. It was added after the review, when it was known that the seeds would show the known limit. With the anchor, on the same commit, 1,000 schedules a seed. Raw results: `eval/results/other-seeds/`.

| Seed | (a) | (b) | Duplicates | Missed releases | Known limit: released | Known limit: shown | Schedules with either | Longest time open, hours |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0.0 |
| 2 | 0 | 0 | 0 | 0 | 0 | 66 | 1 | 2,888.0 |
| 3 | 0 | 0 | 0 | 0 | 0 | 89 | 3 | 2,363.0 |
| 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0.0 |
| 5 | 0 | 0 | 0 | 0 | 0 | 70 | 4 | 1,056.0 |
| 6 | 0 | 0 | 0 | 0 | 0 | 146 | 2 | 3,082.0 |
| 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0.0 |
| 8 | 0 | 0 | 0 | 0 | 0 | 25 | 1 | 1,171.0 |
| 9 | 0 | 0 | 0 | 0 | 0 | 31 | 1 | 1,549.0 |
| 10 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0.0 |
| 11 | 0 | 0 | 0 | 0 | 0 | 41 | 2 | 1,408.0 |

- **The main numbers are 0 on all 11 seeds.**
- **The known limit is larger than the published run shows.** There it led to 1 release and to no visit. Here it led to no release, but on 7 of the 11 seeds the family saw papers after the owner had closed the binder: 468 visits, in 14 of the 11,000 schedules.
- **It can last.** The longest time was 3,082 hours, about 128 days. (On seeds 7 and 10 one hourly run ended with such a binder open, and the next one did not. That counts as 0.0.) The simulation ends after 26 weeks and its owners do not look at the page by themselves, so this is no upper bound.
- **When it happens.** The owner closed the binder, the closing never reached the copy outside, and then the disk was put back to a checkpoint from the time when the binder was open. The checkpoint may be of any age, as long as no later row had reached the copy outside. Then the two fit, the binder is open again, and nothing tells the owner. It stays open until the owner presses "I'm here" again, or until a later mismatch closes it.
- The simulation restores a disk in 10% of the weeks and once more around every return of an owner. In practice that should be far rarer, but we have not measured how rare.
- Next, and not built: tell the owner while the binder is open.

### 2026-12-28, M4b: whose visit it was

The lead looked for the activity of 2026-12-27 at 03:07 UTC in the records of their own work, of the reviewer and of the other agents on this computer, and found no visit to the public address. Whether it was the owner of the repository is not known yet.

- If it was one of us, the stretch ended at 03:07 by the rule for M4b, and did not last 24 hours.
- From 03:08 until the final reading, 24.6 hours, the usage by the hour shows no visit.

### 2026-12-28, M2: the six short answers without a fact in the words of the key

The scorer counts them as `answer_text_missing_fact: 6`. It compares letter by letter and does not use the number for the score. The lead read the six and sorted them. The scores stay as they are.

| Question | What it is |
| --- | --- |
| q04 | The wrong answer of the run |
| q09, q14, q15, q17 | The same meaning in other words or with other capital letters |
| q24 | The sentence breaks off in the middle. The quote is complete, so it counts as right |

### 2026-12-28, what git shows about the order of rules and runs

An independent review compared the dates. In three places the order that we claim cannot be seen in the history, or was described too strongly:

- **M1.** The rules as changed on 2026-12-26 and 27 came into the repository in the same commit as the numbers of the first run with them (`40d0660`: 0 unsafe, 0 missed, 0 duplicate, 269 released, 696 holds). That run was made on a copy whose commit is not in this repository, and the note about it was lost when this document was translated (`2ec951a`). So git does not show that those rules came first. The published result was run after them, on `d36ef79`, and has the same numbers.
- **M2, the scoring.** The scorer came in after the raw results (`f305758` after `5b4a06c`). The lead wrote its rules before the run, outside the repository: at 02:58 KST, and the run began at 03:03. Git shows from before the run the SHA-256 of the answer key and what is scored, under M2 above (`8d344a6`).
- **M4b.** What is read at both ends was written down before the start. How the end is calculated was decided after the start and before the final reading (`7ff44ae`).

### 2026-12-28, M4a: the month changes before the submission, written before the reading

Fly.io counts by UTC month, and the submission is on January 1. The amount for January alone would leave out almost the whole event. So M4a is read for both months: the last reading that we get before December ends, and the amount for January right before the submission. Both are given, each with the time of its estimate, and added up. If hours of December are missing after the last reading, we say how many. What M4a includes stays the same.

### 2026-12-29, M1 and M1b: the same runs on newer code, written before the runs

An outside review found that a save which fails at its last step blocked every later save until a restart (`core/store.py`). The simulations use that file too. So the three runs of 2026-12-28 are repeated on the commit with the repair: M1 and both versions of M1b, `--schedules 1000 --seed 20261226`. The rules, the judge and the drawing of the schedules stay the same. The new result files have to be equal to the old ones except for the commit, the date and the seconds. If anything else differs, it is reported here and in the README. The published numbers stay those of `1aa44a0`.

**Result.** Run on `190b57b`, the commit with the repair and the paragraph above. All three files are equal to the old ones except for the commit, the date and the seconds (`eval/results/repeat-20261229/`).

### 2027-01-01, M4a: the whole event

Read with `fly sprites spend-limit icm-main --json`, from outside the Sprite. The Sprite was created on 2026-12-26 at 13:36:43 UTC.

| Month (UTC) | Cents, before credits | Read at | Time of the estimate |
| --- | --- | --- | --- |
| December 2026 | 22 | 2026-12-31 23:46 UTC | 2026-12-31 23:45 UTC |
| January 2027 | 0 | 2027-01-01 01:08 UTC | 2027-01-01 01:05 UTC |
| Together | 22 | | |

- It includes everything: development, tests, deployments, restores, the platform checks and visitors. It is not the cost of running the agent, and is not projected to a month or a year.
- **Missing from December:** 0.2 hours, from the last estimate to the end of the month. What was used in them is in neither amount.
- **Missing from January:** everything after the estimate for January. That includes the last deployment and its checks, the submission and the visits after it.
