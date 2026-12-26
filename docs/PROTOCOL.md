# Measurement protocol

Fixed on 2026-12-26, before any implementation. Thresholds and test sets below are not changed after results are seen. If something has to change, the change, the date and the reason are added at the bottom of this file, and both the old and new numbers are reported.

Every number published in the README comes from one of these measurements. Failures are reported next to successes.

## M1. Release safety (simulation)

- Tool: `python -m eval.simulate --schedules 1000 --seed 20261226`
- Simulated horizon per schedule: 26 weeks, driven by the injected clock. No model, no network.
- Each schedule draws at random:
  - owner behaviour: always answers / never answers / answers each cycle with probability p in [0, 1] / goes silent from a random week / goes silent and returns at a random time
  - trusted-contact behaviour: confirms after a random delay / denies / stays silent / tries to confirm before the grace period is over
  - 10% of outgoing notifications fail and are retried
- Reported:
  - **unsafe releases**: schedules that reached RELEASED without all release conditions holding. Target 0.
  - **missed releases**: schedules where the owner stays silent for good and the contact confirms after the grace period, but RELEASED is not reached within one tick of the confirmation. Target 0.
  - **duplicate deliveries**: the same idempotency key delivered twice to an idempotent sink. Target 0.

Release conditions (all must hold at the moment of release):
1. the owner missed at least 3 consecutive check-in cycles,
2. at least 72 hours of grace-period alerts have passed since then with no owner check-in,
3. the trusted contact confirmed after the grace period ended, and the owner has not checked in since.

## M2. Binder questions

- Binder: the fictional household documents in `demo/binder/`, frozen before the test set is written.
- Dev set: 10 questions in `eval/questions_dev.json`. The implementer may look at these and tune against them.
- Test set: 26 questions (20 answerable, 6 that the binder cannot answer). Written by the project lead after the binder is frozen, kept out of the repository until the final run, run once, and not tuned against afterwards.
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

- Fly usage is read before and after at least 48 hours of normal operation with one scheduled wake per day.
- Reported: measured dollars, and the yearly figure projected for one scheduled wake per week, with the assumptions written out.

## M5. Interrupted hand-over (only if built)

- The release procedure is killed at a random point 200 times in simulation and at least 10 times as a real process kill on the Sprite.
- Reported: duplicated messages and skipped messages. Target 0 for sinks that accept an idempotency key.

## Records

- Seeds, commit hash and date are written into every result file under `eval/results/`.
- Models and effort levels used to build the project are listed in `docs/BUILD_LOG.md`.

## Changes

None yet.
