# Design

In Case of Me sleeps on a Fly.io Sprite. Once a week it wakes up and asks its owner if they are still there. If the owner stops answering and a person the owner chose confirms it, the family gets access to the owner's binder and can ask it questions.

This page says how it works and why. The numbers we promise to measure are in [PROTOCOL.md](PROTOCOL.md). What we found out about the platform is in [platform-verification.md](platform-verification.md).

**Status, December 26, 2026:** the release logic, storage, delivery and the try-it page work locally. The connectors, real message delivery and the question page are not connected yet. Sections about them describe the plan.

## The rule that matters most

Opening the binder by mistake is worse than opening it late. So:

- **No model takes part in the decision.** A fixed state machine decides. A model is only used later, to find answers in documents.
- **Nothing opens on a timer.** Without a "yes" from the trusted contact, the binder stays closed forever.
- **The owner can always undo it.** One button press closes the binder from any state.

## The state machine

`core/machine.py` has one main function, `step(config, state, event, now)`. It returns the new state and a list of actions. It does no I/O and reads no clock, so the real app, the try-it page and the simulator all run the same code.

| State | What happens | What ends it |
| --- | --- | --- |
| `ACTIVE` | A check-in notice every 7 days. Answering sets the missed count to 0. | 3 missed cycles in a row → `ALERTING` |
| `ALERTING` | Alerts to the owner on every channel, every 12 hours. | Owner answers → `ACTIVE`. 72 hours without an answer → `AWAITING_CONFIRMATION` |
| `AWAITING_CONFIRMATION` | The contact is asked, and reminded every 48 hours. Alerts to the owner go on. | Contact says "cannot answer" → `RELEASED`. Contact says "is fine" → `PAUSED`. Owner answers → `ACTIVE` |
| `PAUSED` | Quiet for 7 days. | Then `ALERTING`, with a new 72 hours. Owner answers → `ACTIVE` |
| `RELEASED` | Each family member gets their own link. | Owner answers → links revoked, everyone told, `ACTIVE` |

A confirmation that arrives before the 72 hours are over is written to the ledger and changes nothing. It is not remembered for later.

### Details that are easy to get wrong

- 1시간 간격의 마지막 예약 실행에서 **2시간 초과** 공백이 있거나 마지막 사건보다 시간이 거꾸로 가면 지정인 확인 처리 전에 HOLD를 기록한다. ACTIVE, ALERTING, AWAITING_CONFIRMATION과 기존 PAUSED 보호 경로에서 무응답을 0으로 만들고 새 ACTIVE 주기를 시작한다. 이전 경보·확인·가족 링크와 대기 메시지는 무효다. 기존 지정인 주소는 폐기되므로 새 주소를 다시 전달해야 한다.
- 체크인 전달 기록이 없는 주기는 연속 무응답을 끊는다. 평상시 주간 기준을 유지하되 전달이 12시간 이상 늦으면 다음 주까지 연장한다. 72시간은 첫 경보가 전달됐다고 기록한 때부터 센다. 마지막 예약이 정상 범위라면 유예 종료 직후 다음 틱 전에도 현재 회차의 확인이 유효하다.
- 단일 HOLD 뒤부터 전달과 예약이 정상일 때 재확인 가능 시점은 최대 3주 + 72시간 뒤다. 공백 자체, 추가 장애, 전달 지연, 지정인이 답할 때까지의 시간은 별도다. 확인 없이는 계속 잠긴다.

### 운영자 복원 절차와 한계

1. 배포 직후 가입·주기 진행·공개 전 초기 상태에서만 운영자가 초기 체크포인트 하나를 직접 만든다. 이전 버전(367a710)의 DB에는 새로운 전달·시간·회차 필드가 없다. 기존 운영 DB 자동 변환은 지원하지 않으며, 구버전 사본을 새 버전에 바로 복원하지 않는다. 상태 전환, 예약 실행, 웹 요청에서 자동으로 만들지 않는다.
2. 복원 전 외부 접근을 막고 초기 사본인지 확인한다. 복원한 뒤 잠금과 현재 링크를 점검하고 누락된 본인 응답을 별도로 대조한다. 확인할 수 없으면 공개하지 않는다.
3. RELEASED는 시간 이상만으로 철회되지 않는다. 공개 중 수동 저장한 사본은 철회된 링크까지 되살릴 수 있어 복원 대상으로 쓰지 않는다. 마지막 틱에서 2시간 이내(정확히 2시간 포함)이고 시각 역전이 없으면 복원으로 사라진 응답을 로컬 기록만으로 알아낼 수 없다. 같은 디스크에 저장된 원장도 이 한계를 갖는다.

### How we test it

- Unit tests for each transition and each boundary, one second before and after.
- Hypothesis tests that try random orders and timings of events. They check that `RELEASED` is entered exactly when the three conditions in PROTOCOL.md hold, that only the owner leaves it, and that no idempotency key is ever used twice.
- A simulator (`eval/simulate.py`) that runs 1,000 random half-years through the real engine. Its judge does not read the engine's state. It works from what was sent and what people did, with its own copy of the thresholds. A test weakens the rules on purpose and checks that the judge notices.

## Memory: one event, one transaction

`core/engine.py` handles an event in a single SQLite transaction. The new state, the ledger row, token changes and the messages to send are saved together or not at all. A message is therefore never sent for a change that was not saved.

### Ledger

동작이 없는 정기 틱은 시각만 저장한다. 나머지 사건은 직전 행의 해시와 함께 기록한다. Editing, removing or reordering an old row breaks the chain, and `python -m app.manage status` says where.

A hash chain has limits. It cannot show that rows were cut off the end, and someone who can write to the file could recompute every hash. 같은 디스크 밖의 독립 기록 없이는 과거 시점으로 되돌아갔는지 보장할 수 없다.

### Outbox

Messages wait in a table and go from `PENDING` to `SENT`. A process can die after a message was delivered but before that was written down. On the next run the message is still `PENDING` and goes out again, with the same idempotency key. What the recipient sees depends on the receiving service:

| The service... | Result after a crash |
| --- | --- |
| accepts an idempotency key | **exactly once.** The service drops the repeat |
| does not | **at least once.** The message can arrive twice, but it is never lost |

We cannot turn the second case into the first from our side, so each sink in the code declares which kind it is. Tests kill the process before delivery, after delivery and after the record is written, for each waiting message in turn.

Two more rules keep old messages from confusing people. A newer message of the same kind replaces one that is still waiting. When the owner comes back, unsent alerts and release messages are cancelled.

Only one process delivers at a time. The lock belongs to the operating system, so it disappears with a process that dies.

If a channel is broken, messages stay `PENDING` and the status command says so. Nothing is marked as sent because we hoped it was.

## Check-in links

Opening a link does not count as an answer. Mail programs and chat apps open links by themselves to show previews, and one of those must not report a person as alive. Only pressing the button, which sends a POST, counts.

The owner, the contact and each family member have separate links with a 256-bit random token. A family link exists only while the binder is open. These tokens belong to this app. They are not keys to any outside service. Token pages send no referrer, are not cached and ask not to be indexed, and the server's access log is off.

## Keys to outside services

There are none on the Sprite. Box, Pinecone and Deepgram are Fly.io connectors: the app calls a gateway address, and the gateway adds the credential outside the Sprite. `gateway/client.py` refuses to send a request that carries a credential header. The gateway address is a setting until we have confirmed it on a real Sprite.

## Questions to the binder

1. Search finds the passages closest to the question.
2. A model reads them and returns JSON: an answer with quotes, or a refusal.
3. Code checks that every quote is really in the passage it names. Only case, spacing and character encoding may differ.
4. If a quote is missing or wrong, the answer is thrown away and the family reads "I could not find that in the binder."

The check proves that the quoted words are in the document. It does not prove that the answer follows from them, which is why the quote is always shown next to the answer. PROTOCOL.md, M2, measures how often answers are right.

Steps 2 to 4 are in `binder/answer.py`. Search and the model sit behind interfaces, and the tests use stand-ins.

## The try-it page

`/demo` gives each visitor their own pretend household and their own clock. "Skip 3 weeks" moves that clock and stops at every moment the scheduled wake-up would have acted. The state machine, engine and outbox are the ones the real app uses. Messages appear on the page as a phone and a mailbox. Nothing is sent, and the page says so.

Demo data is in a separate database file. Sessions are deleted after 48 hours without use.

## Known limits

- Someone who can write to the Sprite's disk can change the state. The ledger helps to notice it, not to prevent it.
- The contact can lie. The owner is alerted for at least three days first, and can close the binder at any time, but what the family has already read cannot be unread.
- If every channel to the owner is broken for more than three weeks, the owner looks silent. The contact is the safeguard.
- If the Sprite is down during the 72 hours, fewer alerts go out than planned, and the 72 hours still pass.
