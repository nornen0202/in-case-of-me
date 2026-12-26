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

### 2026-12-27 · 예약 공백과 사본 복원 후의 M1

사본 복원은 이미 받은 본인 응답을 지울 수 있다. 이 때문에 M1의 공개와 누락 판정을 다음과 같이 함께 변경했다. 위 최초 계획과 12월 26일 결과는 비교 기록으로 남긴다.

- 마지막 본인 응답 또는 HOLD 이후 전달 기록이 있고 답이 없는 연속 3주기를 요구한다. 전달 기록이 빠진 주기가 하나라도 끼면 연속 횟수는 0부터 다시 센다. 첫 경보 전달 기록부터 72시간 뒤 현재 경보 회차에 대한 지정인의 확인이 있어야 한다.
- 유효한 확인 뒤 한 틱 안에 공개되지 않으면 missed로 센다. 소유자 행동 유형이나 미래의 영구 무응답 여부로 표본을 거르지 않는다. HOLD 이전의 확인, 기한 전 확인, 거절, 전달 실패 자체는 공개 기회가 아니다.
- 매주 전달 중단(5%), 예약 공백(2%, 1~72시간), 사본 복원(1%, 최대 14일 전)을 추가한다. SQLite 메모리 사본은 고장 시험 전용이다. 운영 시 자동 사본을 만들지 않는다.
- 실제 사람의 응답은 복원으로 지우지 않는다. 판정기는 시계 기록만 되돌려 경과를 다시 확인한다. HOLD는 사건 수이며 진행을 잃은 뒤 공개된 일정과 끝까지 미공개인 일정은 별도 집계한다. 이미 본인이 응답해 진행이 사라졌다면 HOLD 지연에 포함하지 않는다. 이 수치는 실제 추가 시간을 측정한 값이 아니다.
- 수동 복원으로 철회한 가족 링크가 다시 열리면 unsafe와 그 하위 항목에 함께 기록한다. HOLD 판정 횟수 불일치도 명령 실패로 처리한다.
- 12월 26일 구판 1,000건(seed 20261226)은 unsafe 0, missed 0, 중복 0, 공개 277, 누락 판정 대상 189였다. 새 결과는 별도 파일로 작성한다. 장애 분포와 누락 분모가 달라 두 비율을 직접 비교하지 않는다.
- 12월 27일 독립 사본 fee1b5a에서 같은 시드로 단일 프로세스 1,000건을 실행했다. unsafe 0, missed 0, 중복 0, 공개 269, 누락 판정 대상 269였다. HOLD 696회, 진행을 잃은 뒤 공개 27건, 끝까지 미공개 114건, 판정기와 HOLD 횟수 불일치 0건이다. 고정 시험에서는 수동 공개본 복원과 2시간 이내 응답 소실 위험을 따로 재현했다.
