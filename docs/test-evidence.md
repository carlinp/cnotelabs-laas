# Test evidence

Recorded December 30, 2026 to January 2, 2027 on Windows 11 (AMD64) with Python 3.12.10, pytest
9.2.0, moto 5.2.7, boto3/botocore 1.45.10, aws-cdk-lib 2.280.1 and Node 26.15.1.

## Result

`.\scripts\test.ps1`: **398 passed, 0 failed, 0 skipped.**
There were 213 before the accent correction, 304 before V2 and 376 before the
local HTTP adapter.

| File | Tests | What does the work |
|---|---|---|
| `test_model_normalization.py` | 157 | Real scourgify and usaddress |
| `test_matching.py` | 4 | Real RapidFuzz |
| `test_repository.py` | 40 | moto; botocore Stubber for one request-shape test |
| `test_resolver.py` | 19 | In-memory test double; moto where storage matters |
| `test_handler.py` | 68 | Real handler and normalizer, on moto |
| `test_address_v2.py` | 72 | Real handler and normalizer, on moto; V1 and V2 together |
| `test_local_http.py` | 22 | Real sockets on 127.0.0.1 and the real handler; in-memory store, moto for the table |
| `test_stack.py` | 8 | Real CDK synthesis, with a placeholder ZIP |
| `test_package.py` | 8 | The real ZIP, inspected but not run |

## The local HTTP adapter

Recorded January 2, 2027, on uncommitted changes to commit `d7897cb`. Nothing in
`src/` or `app.py` changed, so the ZIP was not rebuilt.

`curl.exe` sent these to `scripts/local_http.py`, with DynamoDB Local 3.3.1 and a
new, empty `LaaSPractice` table:

| Request | Answer |
|---|---|
| `resolve-v1.json` to V1 | 201, a new ID |
| `resolve-v2.json` to V2 | 200, the same ID |
| `resolve-v1.json` to V1 again | 200, the same ID |
| `resolve-v1.json` to V2 | 400 `MALFORMED_REQUEST` |
| V2 with country `CA` | 422 `UNSUPPORTED_ADDRESS` |
| `/v3/locations/resolve`, and `GET` on V1 | 404; the handler logged nothing |
| A 3 MB body | 400 from the handler's own 4,096-byte rule |

Afterwards the table held one lock and one location. A second copy of the adapter
reported that the port was in use. It also refused to start with another endpoint
or table name in its environment, or with nothing at the database address.

A breakpoint in `handle`, set through VS Code's debugger package, stopped there.
After a 12-second pause the request still got its 200. Postman and the VS Code
window itself were not tried.

## Version 2

Recorded January 1, 2027, on uncommitted changes to commit `fb63e5d`. No existing
test was changed, and all 304 still pass.

**V1 did not move.** 6,000 random V1 requests, valid and not, went through the
code of `fb63e5d` and the new code. Responses and log lines were identical, byte
for byte. The normalizer, resolver, matching and storage modules were not edited.

**Old and new code read each other's items.** The code of `fb63e5d` found a
location stored by V2, and the new code found one stored by `fb63e5d`. Both
returned the right ID and could read the index entry.

**Deliberate breakage.** Each change was made in a copy, and tests caught it.

| Change | Tests that failed |
|---|---|
| Assume US when the country is missing | 8 |
| Ignore a third address line | 2 |
| Do not turn `US-FL` into `FL` | 4 |
| Match `US-` with `re.IGNORECASE` | 1 |
| Treat V2 requests as V1 | 23 |
| Claim that the submission was stored | 12 |

**Real concurrency, on DynamoDB Local 3.3.1.** In each of 25 rounds, four V1 and
four V2 callers sent the same new address at once. Every round gave one 201, seven
200s and one ID. V2 won 11 rounds. This is a local server, not AWS.

**Template.** Only the line naming the ZIP changed. There is no V2 route in it.

## The accent and apostrophe correction (`guard-2`)

**The tests fail without the fix.** Run against the old source, 21 tests in
`test_model_normalization.py` and 16 in `test_handler.py` failed. In the handler
tests, `Apt 4Ḃ` was answered with the location ID of `Apt 4B`.

**Two existing expectations changed.** No test was removed or skipped.

| Test | Before | Now |
|---|---|---|
| `test_accents_and_inner_apostrophes_are_folded_by_policy`, renamed `..._are_refused_by_policy` | `123 Peña St` gives `123 PENA ST`; `123 O'Brien St` gives `123 OBRIEN ST` | Both raise `InvalidAddressError` |
| `test_normalization_version_names_the_installed_libraries` | Starts with `guard-1/` | Starts with `guard-2/` |

**Nothing else moved.** 40,000 random addresses went through the old and new
code. Both accepted 5,285, with identical canonical text. Both refused 18,009.
Only the new code refused 16,706, and every one contained an accent, an
apostrophe or another non-ASCII character. It accepted nothing the old code
refused. `test_fingerprints_from_guard_1_are_unchanged` pins five examples.

## Other checks

Repeated with `guard-2`, before V2: skipping `_verify_nothing_lost` (still 7 failures), the
repeat build, and synthesis with `python app.py`. In the template, only the line
naming the ZIP changed. The other results below were recorded with `guard-1`.

**Deliberate breakage.** Each change was made in a copy, and tests caught it.

| Change | Tests that failed |
|---|---|
| Remove the insert-only conditions from the transaction | 5 |
| Skip `_verify_nothing_lost` | 7 |
| Skip the lock/location agreement check | 2 |

**Random input.** About 55,000 addresses assembled from tricky words went
through `standardize`, from three random seeds. None crashed it: about 14,400
were accepted and the rest refused. Different spellings shared an identity in
368 cases. A separate hand-written synonym list, not the library's tables,
explained every one. An earlier run had exposed two gaps, fixed before this one
and now covered by tests: a dangling `#` was dropped, and `123 #` passed as a
street.

**Repeatable build.** Two consecutive builds on this computer produced the same
ZIP digest. Other computers and other zlib versions were not tried.

**Offline synthesis.** `python app.py` and `cdk synth` (CLI 2.1152.0) both
succeeded. The CLI ran with no credentials and with its proxy pointed at a
closed port.

**Runbook script.** The smoke test in `deploy-runbook.md` ran against a local
stand-in server with dummy credentials. It signs four requests and leaves the
fifth unsigned, as intended. AWS has not judged those signatures.

## Not verified

- **The ZIP has not run on Lambda.** Its compiled files are confirmed to be ARM64
  Linux binaries. Importing them there is untested. Local tests use the Windows
  builds of the same versions.
- **moto is not DynamoDB.** It shows that our requests and reactions are right.
  It does not prove isolation, throttling or index delay. Failures such as
  throttling and lost replies were injected by the tests.
- **The thread test proves our logic only.** An ordinary Python lock stands in
  for DynamoDB's atomic write.
- **IAM was read, not exercised.** No signed request was sent and no policy was
  evaluated by AWS.
- **Nothing was timed**: no latency, memory, cold start or cost.
