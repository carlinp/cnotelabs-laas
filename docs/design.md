# Design

## The problem

The same address arrives spelled many ways, often at the same moment, on
different Lambda instances. All of those requests must get one ID. Two addresses
that merely look alike must never share one.

```
 caller --SigV4--> HTTP API --> location_resolver   parse, translate errors
                   (AWS_IAM)          |
                                  resolver          decide the steps
                                   /      \
                       normalization      repository --> DynamoDB table
                       location_model                    + sparse index GSI1
                       matching (advice only)
```

`resolver` does not import `repository`. It names the methods it needs in the
`LocationRepository` Protocol, and the handler supplies an object that has them.

## One request, step by step

1. The handler checks the JSON's shape and builds a `SubmittedAddress`.
2. `standardize` returns a `StandardizedAddress` or raises. Nothing has touched
   the table yet.
3. `CanonicalIdentity.of` produces the canonical text and its SHA-256.
4. The repository reads the lock with a strongly consistent read. If the lock
   exists, it reads the location too and checks that both agree. **Done: 200.**
5. If asked, it looks for similar addresses in the same ZIP code. The result
   cannot change step 6.
6. It writes the lock and the location in one transaction. **Done: 201**, or 200
   if another request got there first.

## Identity: exact, and only exact

The canonical text is a JSON array in a fixed order:

```
["v1","US","FL","32601","EXAMPLE CITY","123 EXAMPLE ST","APT 4B"]
```

JSON escapes its own delimiters, so text cannot slide from one field into the
next. A missing unit is an empty string in its usual place.

The SHA-256 of this text is the lock's key. We also store the text and compare
it on every read. That catches damaged records, and it means a hash collision
would produce an error instead of someone else's location.

The version is in both the text and the key. New rules mean a new version. If
"v1" changed quietly, known addresses would start getting second IDs.
`test_canonical_text_and_fingerprint_are_pinned` guards against that.

## Normalization: use the library, check its work

`usaddress-scourgify` parses addresses with a statistical model. We probed
version 0.7.1 before relying on it. It preserves ranges such as `12-34`,
fractions, units and directions. It also does things an identity cannot accept:

| Input | Library output | Problem |
|---|---|---|
| `4B` as address2 | `UNIT 4B` | Invents a designator |
| `(rear)` | `UNIT REAR` | Invents a unit |
| `123 5 Ave` | `123 5TH AVE` | Rewrites the name |
| `N` as address2 | a street direction | Moves text between fields |

So the library never has the last word. We clean the input into tokens first,
and afterwards `_verify_nothing_lost` requires the same tokens, in the same
order, each unchanged or replaced by its published abbreviation. Anything else
is a 422.

Rules worth knowing:

- **Case, spacing, final periods and separating commas** do not matter.
- **Abbreviations** follow the library's tables: `Street`/`ST`, `Suite`/`STE`,
  `North`/`N`.
- **Accents and apostrophes** are refused in every field, including units
  written inside `address1`. See below.
- **Initials** lose their periods in streets and cities: `N.E.`/`NE`. In units
  they are refused, because `A.B.` may not be `AB`.
- **ZIP+4** is part of the identity. `32601` and `32601-1234` are different.
- **Hyphens, slashes and decimals** are kept: `12-34` is not `1234`.

### Why accents and apostrophes are refused

The first version (`guard-1`) removed accents before splitting the text into
tokens. `APT 4Ḃ` became `APT 4B` *before* `_verify_nothing_lost` saw it, so the
check compared the damaged text with itself and passed. Two different units got
one ID. Accents and apostrophes in street and city names were also removed, on
purpose, but nothing we have shows that `Peña` and `Pena` are the same street.

Now `_to_ascii_upper` looks at the original characters and refuses anything that
is not ASCII, except spacing such as a no-break space. No token may contain an
apostrophe. We do not offer the plain spelling as a match, because that would
be the same guess.

This is a limit of the lab, not a claim about real names.

**Why the identity version is still v1.** This change only refuses more input.
Every address that is still accepted has the same canonical text and the same
fingerprint. Nothing was ever deployed, so no stored location used the old rule.
`NORMALIZATION_VERSION`, saved with each location, went from `guard-1` to
`guard-2`. Once real data exists, a change like this needs a new identity version
and a migration plan.

When unsure, v1 keeps addresses apart or rejects them. Two IDs for one place can
be reconciled later. One ID for two places has already mixed up their data.

## Version 2: represent more, resolve the same

V2 accepts ordered address lines, optional parts, any country code and an outside
system's reference to the place. `address_v2.to_v1` turns that into a V1
`SubmittedAddress` or refuses. Everything after that is V1 code, unchanged.

Three versions are separate things:

| Version | Now | Changes when |
|---|---|---|
| API | `/v1` and `/v2` | The request or response changes |
| Stored shape | One shape, no version number | An item's attributes change |
| Identity | `v1` | The meaning of "same address" changes |

V2 changed only the first.

**The mapping loses nothing or refuses.** Two lines become `address1` and
`address2`. Blank lines are skipped. A third line is refused, not joined or cut.
`US-FL` becomes `FL`. Names such as `Florida` are refused.

**External references stay out of identity.** In X12, a qualifier such as `DE`
or `WH` says what kind of location it is, and its meaning depends on the partner
and the version. An identifier means nothing without its source. We treat all
three fields as the source's claim: no lookup, no uniqueness, no mapping.

**V2-only data is returned, not stored.** If V2 creates a location,
`first_submission` holds the derived V1 form, so `US-FL` is stored as `FL`. The
item does not say which version created it.

If that data must be stored later, it needs a new *top-level* attribute. The
reader ignores those. An extra key inside `first_submission` would reach
`SubmittedAddress(**...)` and make older code report the item as malformed. Even
then it would describe only the request that created the location, and would not
be a history of references.

**Nothing can erase data by rewriting an item**, because nothing rewrites items.
Both writes are insert-only. An update path would change that.

**Routing.** The handler uses V2 only for `POST /v2/locations/resolve`, and
treats everything else as V1. Older code answers a V2 body with 400 and writes
nothing. A weighted Lambda alias cannot choose by request format, so V2 traffic
must not be enabled until every live version understands it. Adding the route
to `app.py` is a later decision.

## DynamoDB

**Why two items?** DynamoDB enforces uniqueness only on primary keys, and a
location needs two unique things: its address and its ID. Each gets a key.

**Why a transaction?** Two separate writes could fail halfway and leave a lock
that points to nothing. Each `Put` has the condition `attribute_not_exists(PK)`,
so neither can overwrite anything.

**Why two reads on a hit?** Copying the address into the lock would save a read
and create a second version of the truth. We chose the extra read.

**Why a sparse index?** An item appears in an index only if it has the index's
keys. Locks have none, so the index holds only locations. It carries only the ID
and the standardized address, not what the caller originally typed.

### When the write fails

A canceled transaction does not prove that we lost a race, so the repository
reads the lock again before deciding:

| After the failure | Result |
|---|---|
| A complete, matching location exists | Return it (200). If the ID is ours, our write had succeeded and only the reply was lost (201). |
| Only the ID was taken | Generate another ID, up to 3 times |
| Conflict, throttling or timeout | Retry with backoff: 3 attempts in all, and none with under 3 seconds left. Then 503. |
| Any other cancellation | 500, no retry |
| Rejected outright, e.g. access denied | 500, no retry and no re-read |

Python locks, globals and caches cannot do this job. Each Lambda instance has
its own memory, and only the table is shared. Two *different* canonical
addresses have different locks and never block each other, even when they
describe the same building.

## Candidates

An index read is eventually consistent, so a location stored a moment ago may be
missing. We read at most 4 pages of 25 and report `TRUNCATED` if there was more.
Records with another house number or state are dropped. The rest need a score of
at least 75, and the best 5 are returned with their structural differences.

A crowded ZIP code will often be truncated. Adding the house number to the
index sort key would fix that. It was left out to keep the index simple.

If discovery fails, the response says so and minting continues. If minting
fails, the request fails, whatever discovery found.

## AWS resources

**ZIP, not a container.** Every compiled dependency publishes a Linux ARM64
wheel, so there is nothing to compile. The build checks the architecture of each
compiled file.

**Two separate permissions.** The *caller* needs `execute-api:Invoke` on the
route. The *function's role* needs `GetItem` and `PutItem` on the table, `Query`
on the index, and access to its own log group. Neither implies the other, and
the stack grants nothing to callers.
[AWS documents](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis-iam.html)
that a `Put` inside a transaction is authorized as `dynamodb:PutItem`.

A caller's policy would look like this. The `ResolveInvokeArn` output supplies
the resource:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": "execute-api:Invoke",
    "Resource": "arn:aws:execute-api:us-east-1:<account>:<api-id>/$default/POST/v1/locations/resolve"
  }]
}
```

**The table outlives the stack.** Callers may have saved our IDs, so
`cdk destroy` keeps the table. It then goes on costing money until someone
deletes it by hand.

**Cost drivers**, none measured: table storage, point-in-time recovery (billed
by table size), and request units. A transactional write uses twice the units of
a plain one, and a canceled transaction is still charged. The route is throttled
to 5 requests per second, with bursts of 10. Logs expire after 14 days.

**Logs** hold request IDs, outcomes, error types and counts. They never hold
addresses, request bodies, exception messages or tracebacks.

## Decisions made without asking

| Decision | Reason |
|---|---|
| Reject unknown and repeated JSON fields | A typo such as `adress2` should not vanish silently |
| Require `-` in ZIP+4 | `326011234` could be a typo |
| Keep `#4B`, `APT 4B` and `UNIT 4B` distinct | Merging them assumes facts about the building |
| Return 503 for transient faults, 500 otherwise | Tells callers whether a retry can help |
| Bundle the AWS SDK | AWS recommends it, and tests match production |
| Synthesize with `python app.py` | The CDK CLI looks for AWS credentials |
| Own log group and role | The default managed policy covers all log groups |
| Throttle the route | Limits the cost of a runaway client |

## Known limits

- **An ID is not proof of a place.** Nothing checks that an address exists or
  receives mail. No USPS or Census lookup is made.
- **One place can have several IDs**, for example with and without ZIP+4, or as
  `Saint` and `St`. There is no merge process.
- **Some real addresses are rejected**: PO boxes, rural routes, intersections,
  units without a designator (`Rear`), numbered streets without a suffix
  (`5 Ave`), city names containing digits, and any name with an accent or an
  apostrophe.
- **Callers may work around a refusal** by typing `Pena` for `Peña`. The service
  then stores what they typed and cannot know that anything was changed.
- **V2 is not global resolution.** Other countries, US territories and company or
  attention lines can be sent but not resolved.
- **City, state and ZIP are not cross-checked.**
- **The parser is statistical.** A checked result can still be labeled oddly:
  `123 South West Example St` becomes `123 S WEST EXAMPLE ST`. No text is lost,
  but it will not match `123 SW Example St`.
- **scourgify can be reconfigured** by `ADDRESS_CONFIG*` environment variables
  or by an `address_constants.yaml` in the working directory. We set neither,
  and a test checks that the ZIP has no such file.
- **There is no live evidence.** Latency, memory use, cold starts, IAM behavior
  and real DynamoDB contention are all unmeasured.

## Deferred

International addresses, postal verification, geocoding, reconciling duplicates,
and choosing a provider. USPS and Census services are possible later options;
no account, contract or subscription was opened.

## Sources

Behavior was checked against the installed packages' source and these pages:
[Lambda Python packaging](https://docs.aws.amazon.com/lambda/latest/dg/python-package.html),
[transactions](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis.html),
[transaction permissions](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis-iam.html),
[query pagination](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Query.Pagination.html),
[HTTP API IAM access](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-access-control-iam.html),
[DVA-C03 comparison](https://docs.aws.amazon.com/aws-certification/latest/developer-associate-03/dva-03-comparison.html).

The other references in the dispatch, including the USPS price list, the Census
page and the *Fluent Python* repository, were not opened.
