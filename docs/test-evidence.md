# Test evidence

Recorded December 30, 2026 on Windows 11 (AMD64) with Python 3.12.10, pytest
9.2.0, moto 5.2.7, boto3/botocore 1.45.10, aws-cdk-lib 2.280.1 and Node 26.15.1.

## Result

`.\scripts\test.ps1`: **213 passed, 0 failed, 0 skipped.**

| File | Tests | What does the work |
|---|---|---|
| `test_model_normalization.py` | 88 | Real scourgify and usaddress |
| `test_matching.py` | 4 | Real RapidFuzz |
| `test_repository.py` | 40 | moto; botocore Stubber for one request-shape test |
| `test_resolver.py` | 19 | In-memory test double; moto where storage matters |
| `test_handler.py` | 46 | Real handler and normalizer, on moto |
| `test_stack.py` | 8 | Real CDK synthesis, with a placeholder ZIP |
| `test_package.py` | 8 | The real ZIP, inspected but not run |

## Other checks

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
