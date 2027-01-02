# Learning guide

This guide connects the working code to *Fluent Python*, 2nd edition, and to the
DVA-C03 exam. Every example is real source with a test you can run.

**Start here:** [Submit a payload locally](#submit-a-payload-locally-v1-and-v2) |
[Reading order](#reading-order) | [Fluent Python map](#fluent-python-map) |
[DVA-C03 map](#dva-c03-map) | [Practice](#practice-when-you-are-ready)

## Submit a payload locally: V1 and V2

Send real JSON over HTTP to the real handler, on your own computer. There is no
AWS account, login or cost. Nothing in this project is deployed.

```
 curl.exe or Postman
        |  HTTP, 127.0.0.1:8080
 scripts/local_http.py      turns HTTP into an event, and the answer into HTTP
        |  lambda_handler(event, context)
 src/location_resolver.py   the same code Lambda would run
        |  boto3, 127.0.0.1:8000
 DynamoDB Local             table LaaSPractice, in memory
```

| File | What it is |
|---|---|
| [resolve-v1.json](../examples/payloads/resolve-v1.json) | A V1 request |
| [resolve-v2.json](../examples/payloads/resolve-v2.json) | The same address as a V2 request |
| [local_http.py](../scripts/local_http.py) | The adapter. Development only. |

### Start, in three terminals

These steps assume DynamoDB Local is already set up in
`C:\aws_tools`. In VS Code, **Terminal > New Terminal** opens each one.

**1. The database.** Skip this if it is already running.

```powershell
C:\aws_tools\dynamodb-local\start-local.ps1
```

**2. The adapter.** You do not need to set any variables or activate `.venv`.

```powershell
cd C:\aws_laas
.\.venv\Scripts\python scripts\local_http.py
```

Wait for the two `ready:` lines. The adapter creates the table if it is missing
and keeps its items if it is not.

**3. Your requests.** Type `curl.exe`, because in some PowerShell versions `curl`
is another command. The `@` means "send this file".

```powershell
cd C:\aws_laas
curl.exe -i -X POST http://127.0.0.1:8080/v1/locations/resolve -H "Content-Type: application/json" --data-binary "@examples/payloads/resolve-v1.json"
curl.exe -i -X POST http://127.0.0.1:8080/v2/locations/resolve -H "Content-Type: application/json" --data-binary "@examples/payloads/resolve-v2.json"
```

**To stop**, press **Ctrl+C** in the adapter's terminal, then in the database's.

**In the Postman desktop app:** choose `POST`, paste one of the two URLs, open
**Body > raw > JSON**, paste the contents of the matching file, and press
**Send**. Leave **Authorization** at "No Auth".

### What comes back

These are real answers from January 2, 2027, shortened. Your ID will differ.

V1, with an empty table:

```
HTTP/1.1 201 Created

{"status": "MINTED_NEW", "location_id": "cfe3095c-5ae9-4a81-8d19-9201f4e2d5ad", ...}
```

V2, sent next:

```
HTTP/1.1 200 OK

{"status": "EXISTING_EXACT", "location_id": "cfe3095c-5ae9-4a81-8d19-9201f4e2d5ad", ...,
 "submission": {"territory": "US-FL", "source_context": "partner-A", ...}, "submission_stored": false}
```

**The ID is the same** because both requests describe the same address. The table
still holds one lock and one location.

| Status | Meaning | Try it |
|---|---|---|
| 201 | New address, now stored | The first request, with an empty table |
| 200 | Already known, same ID | Send it again, or use the other version |
| 400 | The *shape* is wrong | Send `resolve-v1.json` to the V2 URL |
| 422 | The shape is fine, but this *address* cannot be resolved | Send V2 with `"country_code": "CA"` |
| 404 | No such route, so the handler never ran | Change `v2` to `v3` in the URL |

- **V1** accepts supported US addresses only.
- **V2** can *represent* an address in any country, but *resolves* only the US
  addresses V1 supports. Canada is a 422, not a 400.
- `location_qualifier`, `location_identifier` and `source_context` are another
  system's name for the place. They do not affect the ID and are not stored. V2
  only sends them back.

### If something goes wrong

| You see | Do this |
|---|---|
| `DynamoDB Local does not answer` | Start terminal 1, then the adapter again |
| `cannot listen on 127.0.0.1:8080` | The adapter is already running, or another program has the port |
| `... is set, but not to ...` | That terminal points somewhere else. Open a new one. |
| 503 from a request | The database stopped. Start it again. |
| 500 after restarting the database | The table is gone. Restart the adapter, which creates it. |
| 200 when you expected 201 | The address is already stored. Use another unit number. |

After a reboot or a power cut, do all three steps again. The table was in
memory, so it starts empty and the first answer is 201.

### Watch it run in the VS Code debugger

1. Press Ctrl+C in the adapter's terminal, so that port 8080 is free.
2. Run **Python: Select Interpreter** and choose the one in `.venv`.
3. In `src/location_resolver.py`, find `submitted = to_v1(submission)` in
   `handle`. Click left of its line number to set a breakpoint.
4. Open `scripts/local_http.py`, press **F5** and choose
   **Python Debugger**, then **Python File**.
5. Send the V2 request. curl waits while the program is paused.
6. Hover over `submission`. `territory` is `'US-FL'`, and `address_lines` is a
   tuple, although JSON sent a list. Press **F10** and look at `submitted.state`.
7. Press **F5** to continue, and curl prints the answer.

**Pylance and the running program check different things.** Pylance reads type
hints while you edit and never sees a request. Python ignores the hints when it
runs. Only the `isinstance` checks in `parse_request` and `parse_request_v2` stop
a wrong type: send `"city": 5` and the 400 comes from them. Pylance may also
underline the `location_resolver` import in `local_http.py`, because that file
adds `src` to the path only when it runs.

### On your own

Copy a payload, so that the original stays as it is:

```powershell
Copy-Item examples\payloads\resolve-v1.json $env:TEMP\my-v1.json
code $env:TEMP\my-v1.json
curl.exe -i -X POST http://127.0.0.1:8080/v1/locations/resolve -H "Content-Type: application/json" --data-binary "@$env:TEMP/my-v1.json"
```

Before each request, write down the status you expect and whether the ID will be
new. Then explain any surprise from the code.

1. Write the same address as `123 EXAMPLE ST.` and `apartment #4b`.
2. Change the unit to `Apt 4C`.
3. Remove `city`. Then put it back as `""`. Why are the two statuses different?
4. In a copy of the V2 payload, change only `source_context`.

### What this does not show

The adapter is not API Gateway and this is not Lambda. There is no IAM or SigV4
check, throttling, cold start, or real timeout: the remaining time always reads
10 seconds, so a breakpoint cannot use it up. Anyone on this computer can call
it, and it refuses connections from any other. `app.py` has no V2 route, so even
a deployed stack would offer only V1.

For the exam, this exercises the first domain, Development with AWS Services:
HTTP contracts, JSON into Python objects, and DynamoDB errors turned into status
codes.

## Reading order

Read each source file next to its tests. Later files use earlier ones.

1. **`src/location_model.py`**: start with `StandardizedAddress`. It is a value
   that checks itself. Try it in the REPL (see the README).
2. **`src/errors.py`**: the ways things go wrong. It is one page long.
3. **`src/address_v2.py`**: how a new request format reuses the old rules. You can
   leave it until the end.
4. **`src/normalization.py`**: read `standardize`, then `_verify_nothing_lost`.
5. **`src/matching.py`**: pure functions and a generator expression.
6. **`src/resolver.py`**: read `LocationResolver.resolve`. It is the whole
   application in one method.
7. **`src/repository.py`**: read `find_exact`, then `claim`. This is the hardest
   file. Keep the failure table in `design.md` open beside it.
8. **`src/location_resolver.py`**: `handle` turns HTTP into a call and back.
   [Send it a request](#submit-a-payload-locally-v1-and-v2) while you read.
9. **`scripts/build_lambda.py`**, then **`app.py`**: how it becomes a ZIP and a
   set of AWS resources. Compare `app.py` with the synthesized template.

Then run `python examples\trace_requests.py` and find the line of code behind
each line of output.

## Fluent Python map

### Chapter 1: The Python data model

- **Code:** `StandardizedAddress`. **Test:** `test_value_objects_compare_by_content_not_by_object`
- **Observed:** `clean == standardize(typed), clean is standardize(typed)` gives
  `(True, False)`.
- **Why:** `@dataclass` writes `__init__`, `__repr__`, `__eq__` and, because it
  is frozen, `__hash__`. That is why `==`, `print` and `set` work on addresses.
- **Simpler alternative:** a dict. It compares by content too, but it cannot be
  a set member and accepts any misspelled key.
- **Be able to explain:** which special method runs for `==`, and for `in` on a set.

### Chapter 2: Sequences

- **Code:** the `components` tuple in `CanonicalIdentity.of`; the unpacking
  `number, *rest = ...` in `house_number`. **Test:** `test_derived_properties`
- **Observed:** `"123 1/2 EXAMPLE ST"` has house number `"123 1/2"`.
- **Why:** a tuple says that order matters and that nothing will change it.
- **Be able to explain:** why the canonical fields are a tuple and
  `SUPPORTED_STATES` is a frozenset.

### Chapter 3: Dictionaries and sets

- **Code:** `parse_request` compares `address.keys()` with sets of allowed names.
  **Test:** `test_input_dictionary_order_does_not_change_identity`
- **Why:** `_REQUIRED_FIELDS - address.keys()` *is* the set of missing fields, so
  no loop is needed. Dicts remember insertion order, and an identity must not
  depend on it, so the order is written out by hand.
- **Trade-off:** `json.dumps(..., sort_keys=True)` would also fix the order, but
  renaming a field would then silently change every fingerprint.
- **Be able to explain:** why `_load_json` needs `object_pairs_hook`.

### Chapter 4: Unicode text versus bytes

- **Code:** `_to_ascii_upper`; `canonical.encode("utf-8")` in
  `CanonicalIdentity.of`. **Tests:**
  `test_lookalike_is_refused_and_its_plain_spelling_accepted`,
  `test_lookalike_never_reaches_the_plain_location`

**Worked example: how two apartments got one ID.** This bug was real. It was in
the first version of `normalization.py`.

1. *One character, two spellings.* `Ḃ` can be one code point, or a `B` followed
   by a combining dot. They look the same and are different strings:

   ```python
   >>> one, two = "4\u1e02", "4B\u0307"
   >>> one == two, len(one), len(two)
   (False, 2, 3)
   >>> one.encode("utf-8"), two.encode("utf-8")
   (b'4\xe1\xb8\x82', b'4B\xcc\x87')
   ```

2. *A normalization form picks one spelling.* NFC composes and NFD splits.
   Nothing is lost here, and you can convert back:

   ```python
   >>> from unicodedata import combining, normalize
   >>> normalize("NFC", two) == one, normalize("NFD", one) == two
   (True, True)
   ```

3. *Dropping the marks is different.* The old code did this next:

   ```python
   >>> "".join(c for c in normalize("NFD", one) if not combining(c))
   '4B'
   ```

   Apartment `4Ḃ` is now `4B`. No later code can undo that, because nothing in
   `'4B'` says a mark was ever there. `_verify_nothing_lost` ran after this step,
   so it compared `4B` with `4B` and approved.

4. *The fix is to look first.* `_to_ascii_upper` checks the original text and
   raises `InvalidAddressError`. Text that passes is ASCII, so it has only one
   Unicode spelling.

5. *Text becomes bytes at the very end.* SHA-256 works on bytes, so the canonical
   text is encoded as UTF-8 and then hashed. A hash faithfully fingerprints
   whatever it is given. Hashing damaged text gives a perfect fingerprint of the
   wrong address.

- **Normalizing is not verifying.** Normalization says that two strings spell the
  same characters. It cannot say that two spellings name the same street. Only
  an authority on addresses could, and this project does not consult one.
- **Why refuse?** A refused caller knows about it and can act. A wrong match
  returns 200 and someone else's location ID, and nobody notices.
- **Another trap:** NFKD rewrites `½` as `1⁄2`, turning house number 123½ into
  1231⁄2. `"ß".upper()` is `"SS"`, so the check comes before `upper()`.
- **`hash()` is not a fingerprint.** Two runs of Python gave
  `hash('32601')` as `7893177609135780446` and then `3214715960342828165`. The
  SHA-256 began `20d70708103e` both times.
- **Be able to explain:** why SHA-256 takes bytes and not text, and why using NFC
  alone would not decide whether `Peña` and `Pena` are the same street.

### Chapter 5: Data class builders

- **Code:** all of `location_model.py`; `examples/namedtuple_contrast.py`.
  **Tests:** `test_values_are_immutable_and_have_no_instance_dict`,
  `test_namedtuple_example_runs`
- **Observed:** `namedtuple == plain tuple: True`, and for the dataclass, `False`.
- **Why:** `frozen=True` prevents reassignment, `slots=True` prevents stray
  attributes, and `kw_only=True` prevents swapping two strings by position.
  `__post_init__` rejects invalid values.
- **Trade-off:** a namedtuple is lighter and good for simple rows. It is also a
  tuple, so it equals unrelated tuples and has a meaningless `[0]`.
- **Be able to explain:** why `Location` uses `compare=False` on every field
  except its ID.

### Chapter 6: Object references, mutability, and recycling

- **Code:** `Location` contains other frozen values. **Test:**
  `test_exact_hit_survives_a_new_client_and_service`
- **Why:** immutable objects can be shared without defensive copies. To "change"
  one, make a new one: `dataclasses.replace(clean, unit="APT 4C")`.
- **Watch out:** `frozen` is shallow. A frozen dataclass that held a list would
  still have a list anyone could change. Ours hold only immutable values.
- **Be able to explain:** the difference between an entity and a value object.

**Worked example: from a JSON list to a safe value.** Start Python in `src`, as
the README shows.

1. *JSON has lists and no tuples.*

   ```python
   >>> import json
   >>> from dataclasses import replace
   >>> from address_v2 import SubmittedAddressV2, to_v1
   >>> data = json.loads('{"address_lines": ["123 Example Street", "Apt 4B"], "city": "Example City", "territory": "US-FL", "postal_code": "32601", "country_code": "US"}')
   >>> type(data["address_lines"])
   <class 'list'>
   ```

2. *Python does not check type hints.* This is accepted, and the "frozen" object
   can then be changed through its list:

   ```python
   >>> unsafe = SubmittedAddressV2(**data)
   >>> unsafe.address_lines.append("Oops")
   >>> unsafe.address_lines
   ['123 Example Street', 'Apt 4B', 'Oops']
   ```

3. *So convert at the boundary*, as `parse_request_v2` does:

   ```python
   >>> data["address_lines"] = ("123 Example Street", "Apt 4B")
   >>> first = SubmittedAddressV2(**data, location_qualifier="DE", source_context="partner-A")
   >>> first.address_lines[1]
   'Apt 4B'
   ```

4. *Different submissions, same place.*

   ```python
   >>> second = replace(first, location_qualifier="WH", source_context="partner-B")
   >>> first == second, to_v1(first) == to_v1(second)
   (False, True)
   >>> to_v1(first).state
   'FL'
   ```

- **Tests:** `test_different_references_are_different_submissions`,
  `test_v2_submission_is_immutable_and_hashable`
- **Be able to explain:** why `hash(unsafe)` raises `TypeError`.

### Later chapters, where the code uses them

| Chapter | Code | Test | The idea |
|---|---|---|---|
| 7, 10: Functions as objects | `id_factory`, `clock`, `time_left` parameters | `test_id_collision_gets_a_new_id` | Passing a function replaces a class hierarchy or a patched global |
| 8, 15: Type hints | Every signature; `Callable[[], float]` | None: hints are not checked at run time | Hints document intent. No type checker was run on this project. |
| 9: Decorators and closures | `@cache` on `get_resolver`; `insert_only` in `_mint_request` | `test_lambda_handler_builds_one_resolver_from_the_environment` | The cache saves setup time. It must never decide identity. |
| 11: Pythonic objects | `CanonicalIdentity.of`; properties such as `zip5` | `test_derived_properties` | A classmethod as a named constructor |
| 13: Protocols | `LocationRepository` | `test_resolver.py`, using `InMemoryLocationRepository` | Two unrelated classes both fit, and neither inherits |
| 17: Generators | `iter_candidate_pages` | `test_a_page_is_queried_only_when_asked_for` | Creating a generator does no work; each `next` sends one Query |
| 18: `with`, `match`, `else` | `write_zip`, `_error_response`, `claim` | `test_zip_writer_is_deterministic` | `try/else` keeps the success path out of the `try` |
| 19, 20: Concurrency | `ThreadPoolExecutor`, in a test only | `test_concurrent_identical_requests_converge` | A thread lock protects one process. A conditional write protects them all. |

**Not used here:** custom sequences (12), operator overloading (16), asyncio
(21), dynamic attributes (22), descriptors (23) and metaclasses (24).
Inheritance (14) appears only as a small exception hierarchy. None of the rest
solves a problem this project has.

## DVA-C03 map

AWS lists these domains for the exam in use since December 1, 2026
([comparison page](https://docs.aws.amazon.com/aws-certification/latest/developer-associate-03/dva-03-comparison.html)).
"Seen" means observed on this computer. "Still to see" needs a deployment.

| Domain | Seen | Still to see |
|---|---|---|
| Development with AWS Services, 30% | Keys, `Query`, conditions, transactions, pagination, retries (`test_repository.py`); Lambda events (`test_handler.py`) | Real contention and throttling; cold and warm starts |
| Security, 26% | `AWS_IAM` route and least-privilege role in the template (`test_stack.py`); no addresses in logs (`test_handler.py`) | A signed call accepted and an unsigned one refused; the role working in practice |
| Testing and Deployment, 22% | Mocks and stubs, an ARM64 ZIP, CDK synthesis (`test_package.py`, `test_stack.py`) | Bootstrap, deploy, rollback |
| Troubleshooting and Optimization, 22% | Structured logs, error classes, operation counts | CloudWatch Logs Insights, metrics, memory tuning |

The accent correction (Chapter 4 above) touches several of these topics, all
seen locally only:

- **Validation:** bad input stops with a 422 before any DynamoDB call.
- **Idempotent resolution:** repeating a valid request returns the same ID. That
  is only safe if different addresses never share a key.
- **Conditional transactions:** they guarantee one location per key. They cannot
  tell that the key itself is wrong, so this bug passed through them.
- **Test coverage:** 213 tests passed with the bug present. None tried an accent
  in a unit.
- **Build verification:** the new source gave the ZIP a new hash. In the
  template, only the line that names the ZIP changed.

AI-assisted development is a new exam topic, and this project is an example. An
AI wrote the code, and tests, deliberate breakage and independent review check
it. The evidence matters more than the author.

Not covered: messaging and events, containers, Cognito, KMS keys, Secrets
Manager, S3, caching, and CI/CD pipelines. This project alone does not prepare
anyone for the exam.

## Practice, when you are ready

None of these is required, and all can be done outside the project.

1. **A namedtuple address.** Write one with three fields. Show that it equals a
   plain tuple. Then write a frozen dataclass that does not. Compare with
   `examples/namedtuple_contrast.py`.
2. **A stable fingerprint.** Write `fingerprint(city, zip5)` with `hashlib`. Test
   that `("AB", "C")` and `("A", "BC")` differ. Your first attempt may fail:
   work out why joining the strings is not enough.
3. **A paginated generator.** Given `fetch(start) -> (items, next_start)`, write
   a generator that yields items across pages. Count the calls to `fetch`, and
   show that `itertools.islice(items, 1)` makes only one.
