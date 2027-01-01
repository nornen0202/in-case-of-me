# In Case of Me

A family binder that opens only when you can't. An agent sleeps on a Fly.io Sprite, asks you once a week if you are still here, and opens the binder to your family only after weeks of silence and the word of one person you trust. A restored checkpoint could erase your answer, so it checks its disk against a copy in Pinecone before it opens anything.

**[Open the live page](https://icm-main-camer.sprites.app)**, or see [the proof](https://icm-main-camer.sprites.app/proof) that it runs.

![The try-it page after three silent weeks and Ruth's confirmation: the last of four tabs, "Open to Daniel", is raised](docs/img/try-it.png)

Everyone in it is made up: Evelyn, who keeps the binder, her sister Ruth, her husband Daniel, and every paper. Nothing is sent to anyone.

## Try it in 60 seconds

Open [the try-it page](https://icm-main-camer.sprites.app/demo). You get your own copy of the family and your own clock. In a hurry? Steps 7 and 8 also work on their own.

1. Press **Skip 3 weeks**. Evelyn missed three check-ins, and the agent now writes to her every 12 hours.
2. Press **Skip 3 days**. The 72 hours are over, so Ruth is asked. Nothing opens without her.
3. In Ruth's card, press **Evelyn cannot answer**. The last tab comes up: the binder is open to Daniel.
4. In Daniel's card, press **Open the binder**. You see what he sees: the papers, and six questions.
5. Press **A pipe burst. How do I turn off the water to the whole house?** You get a short answer and the sentence it rests on.
6. Press **See it in the paper**. The document opens with that sentence marked.
7. Go back to **Try it** and press **Show me that moment**. Evelyn had answered, but the disk was put back to a copy from before, and her answer is gone. "They do not fit", says the page.
8. Press **Evelyn cannot answer** once more. On that disk it would have opened the binder. Instead there is a red row in the ledger, everything starts again, and the binder stays closed.

![Two boxes, the disk and the copy outside, end with different rows. Between them it says: They do not fit](docs/img/turn-back.png)

## Why it lives on a Sprite

**It sleeps almost all the time.** An agent that waits for years has nearly nothing to do. The [proof page](https://icm-main-camer.sprites.app/proof) says how much of its time the Sprite has been asleep, from two clocks inside it ([V10](docs/platform-verification.md#v10-reading-from-inside-how-long-the-sprite-has-slept)). A visit wakes it: 20 of 20 small requests to the sleeping Sprite were answered, 10 to `/healthz` and 10 presses of "Start over", in 2.0 seconds at the median and 2.4 at most, seen from our computer ([V3](docs/platform-verification.md#v3-service-public-address-and-wake-time-m3)). Whole pages were not timed.

**It wakes on a schedule.** Every hour an automation starts one short run, which looks at the time, does what is due and lets the Sprite sleep again ([V4](docs/platform-verification.md#v4-scheduled-run-on-a-sleeping-sprite)). The proof page lists the last wake-ups.

**Its disk can be turned back, and that is a danger here.** A restored checkpoint makes the agent forget an "I'm here". Nothing inside the Sprite says for certain that this happened ([V5](docs/platform-verification.md#v5-checkpoints-time-to-create-and-restore-and-creating-one-from-inside)). So the end of the ledger is also kept outside, in Pinecone, and compared at every wake-up, before the binder opens, and before the family sees a page. On December 26 we did it to the real Sprite. Row 4 on the proof page is what the agent wrote at its next check ([V9](docs/platform-verification.md#v9-the-end-of-the-ledger-kept-in-pinecone-times-and-what-a-tick-costs-with-it)). The checkpoints on the try-it page are a copy of your own session, not of the Sprite, but the rules that catch them are the same code.

**No keys are on it.** The code calls a gateway address, and Fly.io adds the credential outside the Sprite ([V6](docs/platform-verification.md#v6-connectors-box-pinecone-deepgram), [V7](docs/platform-verification.md#v7-model-connector)). [`gateway/client.py`](gateway/client.py) refuses to send a request that carries one.

## Connectors

| Connector | What for | When it is called | What goes out |
| --- | --- | --- | --- |
| Pinecone | The end of the ledger, kept outside | At every hourly run, and when the owner, contact or family of the household on the real clock use their private links | A made-up household's id, row number, hash, stage, time and a counter |
| Pinecone | Search in the binder | In the daily recheck | The six questions. The made-up papers are stored there too |
| OpenRouter, a free model | Asks the six questions again | Once a day, and once more for those that failed | The six questions and passages from the made-up papers |

A visitor's click on the public pages calls none of them. Tests press the buttons of [the try-it page](tests/test_app.py "test_pressing_the_buttons_calls_no_model_and_no_search") and open [the first page and the proof page](tests/test_proof.py "test_the_page_calls_no_connector") and check that no call goes out. The web service does not even get the model's connection ([test](tests/test_ops.py "test_only_the_tick_gets_the_model_connection")).

Deepgram was only tried, and Box is not connected.

## What we measured

The rules are in [PROTOCOL.md](docs/PROTOCOL.md), with every change and the reason for it. Most were committed before the run they are for. [Where git cannot show that](docs/PROTOCOL.md#2026-12-28-what-git-shows-about-the-order-of-rules-and-runs), it says so. Each result belongs to one version of the code: M1 and M1b to `1aa44a0`, M2 to `5dad51b`, M4b to `ad6e4c5`. The version that runs now is newer. [Repeated on newer code](docs/PROTOCOL.md#2026-12-29-m1-and-m1b-the-same-runs-on-newer-code-written-before-the-runs), M1 and M1b gave the same numbers. The modules that searched, asked the model and checked the quotes for M2 have not changed since then.

**In short.** In the main run with 2,741 restored disks, the binder opened once when it should not have, a known limit that is explained below, and no papers were shown that should have stayed closed. On other random seeds that limit also led to papers being shown. Without the copy outside, papers were shown on 1,758 visits. Of the 20 questions that the binder can answer, 16 were answered right and 1 wrong. All 6 that it cannot answer were refused.

**Does it open when it should not?** 1,000 simulated half-years each, with failed deliveries, missed wake-ups and restored disks.

| | Opened against the rules | Shown while it should be closed | Messages sent twice |
| --- | --- | --- | --- |
| M1: restores in 1% of the weeks | 0 | not counted | 0 |
| M1b: 2,741 restores, without the copy outside | 1 | 1,758 visits | 0 |
| M1b: the same restores, with it | **0** | **0** | **0** |

- In M1 the binder opened in 269 of the 1,000 half-years, and no valid confirmation was missed.
- With the copy there was 1 more opening, a known limit that is counted apart: the lost answer had never reached the copy, so nothing anywhere remembered it.
- That limit has a second half: papers shown after the owner had closed the binder. The main run has 0 such visits, but other random seeds do have them: 468 visits on 7 of 11 seeds, in 14 of 11,000 half-years. The longest time that a binder stayed open like this was 3,082 hours, about 128 days. We ran these seeds only after a review had pointed to them.
- These are simulations with made-up people. The numbers say something about the rules, not about real families.
- [Definition of M1b](docs/PROTOCOL.md#2026-12-27-m1b-restores-and-the-copy-of-the-ledgers-end-outside-the-sprite-written-before-the-run), [result, before and after the last change of the rules, and the other seeds](docs/PROTOCOL.md#2026-12-28-m1b-the-result-with-the-new-rule), [raw results](eval/results).

**Are the answers right?** M2: 26 questions that the method had not seen before, asked once.

| Questions | Right | Wrong | Refused |
| --- | --- | --- | --- |
| 20 with an answer in the binder | 16 | 1 | 3, wrongly |
| 6 without | | 0 | 6, rightly |

- "Right" is judged by the quotes: every quote is in the papers word for word, at least one comes from a paper that the answer key names, and the facts that the key asks for are in the quotes. The short answer above a quote is not scored.
- In 6 of the 17 answers the short answer does not have a fact in the words of the key (`answer_text_missing_fact: 6`). One of the 6 is the wrong answer. Another breaks off in the middle, "Daniel's policy is for $400,000, and the writer (", and still counts as right, because its quote is complete. The other four say the same thing in other words or with other capital letters.
- One fictional binder and 26 questions are a small test. [All of the mistakes](docs/PROTOCOL.md#2026-12-27-result-of-the-m2-test-set-and-what-follows-from-it) are listed.
- The six questions on the try-it page were picked afterwards. They are examples, not evidence.

**What does it cost to run?** Over one quiet day (M4b, 25.6 hours) the agent woke up 25 times, asked the model 6 questions and used 90 seconds of CPU time. In one minute of that day there was activity that was not a scheduled run, and we do not know whose it was. [If it was one of us, the day does not count under our own rule](docs/PROTOCOL.md#2026-12-28-m4b-whose-visit-it-was). Fly.io's own figure for the month went from 7 to 11 cents in that time, with a deployment and visits of our own before the start mixed in. Our calculation from the published prices came to less than half of Fly.io's figure, so we do not give a cost per month. [What was read, and how](docs/PROTOCOL.md#2026-12-28-m4b-the-end-and-the-result). For the event, Fly.io's own estimates, before credits, add up to 22 cents (M4a): 22 for December and 0 for January, each up to [the time of its estimate](docs/PROTOCOL.md#2027-01-01-m4a-the-whole-event). That includes development, tests, deployments, restores and visitors, so it is not the cost of running the agent.

## What the model does, and does not

- **It does not decide.** Fixed rules open and close the binder: three missed check-ins in a row, 72 hours of alerts, and Ruth's confirmation after that. Evelyn can close it again at any time with one press.
- **It only looks for answers.** It gets passages from the binder and returns a quote and a short answer, or says that the answer is not there.
- **Every answer stands on a quote.** Code looks for the quote in the paper. If it is not there, the model's answer is thrown away. That proves that the words are in the binder, not that they answer the question.
- **On the public page the answers are recorded ones.** Once a day the agent asks the model again, and the page says whether it still points to the same sentence. Asking in your own words was measured, but is not in the public service.

## Known limits

- The only inbox is inside the app. "Delivered" means that a message is on Evelyn's page, not that she saw it. Ruth is the safeguard, and Ruth could lie.
- If an "I'm here" never reached the copy outside, and the disk is then put back to a time before it, that answer is lost without a trace:
  - While the binder is closed, this takes a checkpoint less than two hours old. An older one shows as a gap in time, and everything starts again.
  - **If the "I'm here" had closed an open binder, there is no such two-hour limit.** The binder is open again, the family can read it, and nothing tells the owner. It stays open until the owner presses again or a later check finds that something does not fit.
  - Once an hourly check has brought the "I'm here" to the copy outside, before the disk is put back, neither happens, with one exception: an older write that arrives late can take the copy back until the next hourly check. We saw that only with a local server in place of Pinecone ([more](docs/DESIGN.md#known-limits)). Next, and not built yet: tell the owner while the binder is open.
- Without Pinecone the binder does not open, and an open one cannot be read until the connection is back.

The rest is in [DESIGN.md](docs/DESIGN.md#known-limits).

## Built during the event

All code here was written during Fly.io Hack-mas 2026, from December 26, 2026 to January 1, 2027. [BUILD_LOG.md](docs/BUILD_LOG.md) has the days, and the models that wrote the code. [DESIGN.md](docs/DESIGN.md) says how it works and why, and [platform-verification.md](docs/platform-verification.md) what we tried on Sprites and what came back.

## Run it locally

Needs Python 3.11 or later. No account and no key.

```sh
python -m venv .venv
.venv/bin/pip install -e '.[dev]'        # Windows: .venv\Scripts\pip
```

Prepare a new data folder with a made-up household, then start the web app. The folder has to be named `icm-data` and must not exist yet or be empty.

```sh
export ICM_DATA_DIR="$HOME/try-icm/icm-data"    # an absolute path, and not through a link
mkdir -p "$HOME/try-icm"
.venv/bin/python -m ops.prepare_synthetic
.venv/bin/uvicorn app.main:create_app --factory --port 8080 --no-access-log
```

Open http://127.0.0.1:8080/demo and press "Skip 3 weeks".

In a second terminal, with the same `ICM_DATA_DIR`:

```sh
.venv/bin/python -m app.manage tick      # what the hourly wake-up runs
.venv/bin/python -m app.manage status    # phase, waiting messages, ledger check
.venv/bin/python -m app.manage links     # the private links: treat the output like passwords
```

A database in another storage format is refused and left as it is.

## Tests

```sh
.venv/bin/python -m pytest -q
.venv/bin/python -m eval.simulate --schedules 1000 --seed 20261226
.venv/bin/python -m eval.simulate --schedules 1000 --seed 20261226 --restores with-anchor   # or without-anchor
```

## Deploy to a Sprite

```sh
export ICM_CONNECTION_PINECONE=... ICM_CONNECTION_OPENROUTER=...    # ids of the connections
export ICM_MADE_UP=1                                                 # only if the household is a fictional one
python -m ops.deploy --org ORG --base-url https://ADDRESS --fresh-synthetic    # once, for a new installation
python -m ops.deploy --org ORG --base-url https://ADDRESS                      # later versions; the data stays
```

`ADDRESS` is the Sprite's own address, as `fly sprites url` shows it. Without `--base-url`, link previews point to `127.0.0.1`, and the cookie of the try-it page is not marked `Secure`. The command also sets the hourly schedule. It stops if the Pinecone connection is not set, because without it there is no copy outside. `--without-anchor` goes on anyway. Without the OpenRouter connection there is no daily recheck. Only committed files that the service needs are copied. The Sprite must have a spend limit first. `--public` opens its address to everyone.

## License

The code, the documents and the made-up papers are under the [MIT License](LICENSE). The fonts Literata and Commissioner are under the SIL Open Font License, and its text is in [app/static/fonts](app/static/fonts).
