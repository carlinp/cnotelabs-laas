# Location as a Service (LaaS)

Send a US address, get back a stable location ID. Send the same address again,
even spelled a little differently, and you get the same ID.

This is a learning project: a small, complete Python and AWS application meant
to be read. It has been tested locally. **It has never been deployed.**

New here? Follow the reading order in [docs/learning-guide.md](docs/learning-guide.md).
Want to send it JSON? See [Submit a payload locally](#submit-a-payload-locally).

## Run it on Windows (PowerShell)

You need Python 3.12, plus Node.js for the CDK steps.

```powershell
cd C:\aws_laas
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-dev.txt -r requirements-cdk.txt

.\.venv\Scripts\python examples\trace_requests.py   # see it work
.\scripts\build.ps1 -Synth                          # build the ZIP, then the template
.\scripts\test.ps1                                  # run every test
```

Nothing here contacts AWS. Tests use dummy credentials and an in-process
DynamoDB emulator (moto), and they fail if anything opens a network connection.
Only `pip` and the build use the internet, to download packages from PyPI.

To run one test file, or tests matching a word:

```powershell
.\.venv\Scripts\python -m pytest tests\test_repository.py -v
.\.venv\Scripts\python -m pytest -k race -v
```

To inspect the AWS resources, open
`cdk.out\LaasLocationService.template.json` after a build with `-Synth`.

## Submit a payload locally

With DynamoDB Local running on `127.0.0.1:8000`, start the adapter:

```powershell
.\.venv\Scripts\python scripts\local_http.py
```

Then, in a second terminal, from the project root:

```powershell
curl.exe -i -X POST http://127.0.0.1:8080/v1/locations/resolve -H "Content-Type: application/json" --data-binary "@examples/payloads/resolve-v1.json"
curl.exe -i -X POST http://127.0.0.1:8080/v2/locations/resolve -H "Content-Type: application/json" --data-binary "@examples/payloads/resolve-v2.json"
```

The payloads are [resolve-v1.json](examples/payloads/resolve-v1.json) and
[resolve-v2.json](examples/payloads/resolve-v2.json). They describe the same
address, so both answers have the same location ID. The
[learning guide](docs/learning-guide.md#submit-a-payload-locally-v1-and-v2)
covers setup, Postman, the answers and debugging.

The adapter is for development only. It has no authentication, listens only on
this computer, and can use only the practice table on DynamoDB Local.

## What is in each file

| File | Job |
|---|---|
| `src/location_model.py` | The domain: addresses, identity, location. No AWS. |
| `src/address_v2.py` | The V2 submission, and its strict mapping to V1 |
| `src/normalization.py` | Turns a submitted address into a standard one, or refuses |
| `src/matching.py` | Scores similar addresses, for advice only |
| `src/resolver.py` | The steps: look up, optionally suggest, mint |
| `src/repository.py` | DynamoDB keys, items, transactions, retries |
| `src/location_resolver.py` | Lambda handler: HTTP and logging |
| `src/errors.py` | The exceptions the other modules raise |
| `app.py` | AWS resources, in CDK |
| `scripts/local_http.py` | Development only: HTTP requests to the handler |
| `scripts/` (the rest) | Build the ZIP, run the tests |
| `examples/payloads/` | A V1 and a V2 request, ready to send |
| `examples/` (the rest) | A request trace, and a namedtuple comparison |
| `tests/support.py` | Test doubles, the only in-memory store, and the local table schema |

`errors.py`, `matching.py` and `examples/` are additions to the suggested
layout. The first two keep unrelated reasons to change in separate files.

## The API

`POST /v1/locations/resolve`, signed with IAM credentials (SigV4).

```json
{
  "address": {
    "address1": "123 Example Street",
    "address2": "Apt 4C",
    "city": "Example City",
    "state": "FL",
    "postal_code": "32601",
    "country": "US"
  },
  "include_candidates": true
}
```

`address2` and `include_candidates` (default `false`) are optional. This is a
real response, from `examples/trace_requests.py`, when `Apt 4B` was already
stored:

```json
{
  "status": "MINTED_NEW",
  "location_id": "2a767c53-501b-4b6a-b49b-d80ae59e1508",
  "standardized_address": {
    "street": "123 EXAMPLE ST",
    "unit": "APT 4C",
    "city": "EXAMPLE CITY",
    "state": "FL",
    "postal_code": "32601",
    "country": "US"
  },
  "identity_version": "v1",
  "normalization_version": "guard-2/scourgify-0.7.1/usaddress-0.5.16",
  "candidate_discovery": {
    "status": "COMPLETE",
    "advisory": true,
    "candidates": [
      {
        "location_id": "181185d2-6937-4d6d-a94d-a963edbaa1f7",
        "standardized_address": {"street": "123 EXAMPLE ST", "unit": "APT 4B", "...": "..."},
        "similarity_score": 97.1,
        "differences": ["UNIT"]
      }
    ]
  }
}
```

The score is 97.1 and the answer is still a new ID. Apartments 4B and 4C look
alike and are different places. A score is never a probability of a match.

| Status | Meaning |
|---|---|
| 201 `MINTED_NEW` | New address, now stored |
| 200 `EXISTING_EXACT` | Already known, or another request stored it first |
| 400 `MALFORMED_REQUEST` | Bad JSON, or missing, unknown, repeated or wrongly typed fields |
| 422 `INVALID_ADDRESS` | Good JSON, but an unsupported or unclear address |
| 500 `INTEGRITY_FAILURE`, `INTERNAL_ERROR` | A fault on our side; retrying will not help |
| 503 `TEMPORARILY_UNAVAILABLE` | DynamoDB is busy or unreachable; try again |

A 400 is about the *shape* of the request and a 422 about the *meaning* of the
address. Neither one reads or writes the table.

`candidate_discovery.status` says how far to trust the list:

| Value | Meaning |
|---|---|
| `COMPLETE` | Every index page was read |
| `TRUNCATED` | The ZIP code has more locations than we read (100) |
| `PARTIAL` | A later page failed; earlier results are shown |
| `UNAVAILABLE` | Nothing could be read. This does **not** mean "no matches". |
| `SKIPPED_EXACT_MATCH` | An exact match was found, so none were needed |

Limits: 4,096 bytes per body; 100 characters for `address1`, 60 for `address2`
and 50 for `city`. Only the 50 states and DC are supported.

Addresses containing accents or apostrophes, such as `Peña` or `O'Brien`, get a
422. Those are real names. This version refuses them because it cannot tell
whether the plain spelling is the same place. See [docs/design.md](docs/design.md).

### Version 2 (local only)

`POST /v2/locations/resolve` can *represent* an address in any country. It can
*resolve* only the US addresses that V1 supports. The handler accepts it, but
`app.py` does not define the route yet, so a deployed stack would not offer it.

```json
{
  "address": {
    "address_lines": ["123 Example Street", "Apt 4B"],
    "city": "Example City",
    "territory": "US-FL",
    "postal_code": "32601",
    "country_code": "US",
    "location_qualifier": "DE",
    "location_identifier": "0042",
    "source_context": "partner-A"
  }
}
```

Every field may be `null` or left out of the request. What cannot be resolved
gets a 422:

| Code | Meaning |
|---|---|
| `INSUFFICIENT_ADDRESS` | A needed part is missing. A country is never assumed. |
| `UNSUPPORTED_ADDRESS` | Another country, or more than two lines that are not blank |
| `INVALID_ADDRESS` | The V1 rules refused it |

- `territory` may be `FL` or `US-FL`.
- The same address gets the same location ID from V1 and V2.
- The last three fields are another system's name for the place. They never
  affect the ID, and you cannot look up a location by them.
- **V2-only data is not stored.** Once the request has been read, every response
  returns it as `submission`, with `"submission_stored": false`. Keep it
  yourself if you need it.

## What is stored

Two items per location, always written together:

| Item | PK | SK | Purpose |
|---|---|---|---|
| Lock | `LOC_HASH#v1#91f146bf...` | `UNIQUE` | Makes the address unique |
| Location | `LOC#2a767c53-...` | `METADATA` | Holds the address and its origin |

Only the location item has `GSI1PK` (`ZIP#32601`) and `GSI1SK`
(`LOC#2a767c53-...`), so only locations appear in the index `GSI1`.

DynamoDB calls per request, as measured by `test_operation_counts`:

| Case | GetItem | Query | TransactWriteItems |
|---|---|---|---|
| Exact hit | 2 | 0 | 0 |
| Miss | 1 | 0 | 1 |
| Miss with candidates (one page) | 1 | 1 | 1 |

These are counts, not latency or cost.

## Try it in the REPL

```powershell
cd C:\aws_laas\src
..\.venv\Scripts\python
```

```python
>>> from location_model import *
>>> from normalization import standardize
>>> typed = SubmittedAddress(address1='123 Example Street', address2='Apt 4B', city='Example City', state='FL', postal_code='32601', country='US')
>>> clean = standardize(typed)
>>> clean
StandardizedAddress(street='123 EXAMPLE ST', unit='APT 4B', city='EXAMPLE CITY', state='FL', postal_code='32601', country='US')
>>> clean == standardize(typed), clean is standardize(typed)
(True, False)
>>> CanonicalIdentity.of(clean).canonical
'["v1","US","FL","32601","EXAMPLE CITY","123 EXAMPLE ST","APT 4B"]'
```

## Dependencies

`src/requirements.txt` pins every runtime package, and the tests run those same
versions. `src/wheels-linux-arm64.sha256` lists the exact Linux files the build
accepts. After changing a pin, run
`python scripts\build_lambda.py --update-hashes` and review the difference.

The ZIP includes boto3 and botocore, although Lambda provides a copy. AWS
recommends bundling them, and it means the tested SDK is the one that runs. The
cost is size: about 22 MB zipped, most of it botocore.

A new version of `usaddress` or `usaddress-scourgify` can change how addresses
are standardized, and so which ones count as the same. Treat it as a change of
identity version, not a routine upgrade.

## More

- [docs/design.md](docs/design.md): decisions, failure modes and limits
- [docs/learning-guide.md](docs/learning-guide.md): Fluent Python and DVA-C03 map
- [docs/test-evidence.md](docs/test-evidence.md): what was and was not verified
- [docs/deploy-runbook.md](docs/deploy-runbook.md): a future deployment, not yet approved
