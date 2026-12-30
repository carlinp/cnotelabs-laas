# Deployment runbook

> **Proposal only. No command on this page has been run.** Deployment has not
> been approved. (The Python in step 6 was tried only against a local stand-in
> server, with dummy credentials.) Steps marked **CHANGES AWS** each need Paul's explicit go-ahead.

Use an existing IAM Identity Center profile. Replace `<profile>` throughout.

## 1. Check the account (read-only)

```powershell
aws sso login --profile <profile>
aws sts get-caller-identity --profile <profile>
aws configure get region --profile <profile>
aws cloudformation describe-stacks --stack-name CDKToolkit --region us-east-1 --profile <profile>
```

Stop if the account is not the lab account. If the last command finds no stack,
CDK has not been set up there. Running `cdk bootstrap` **CHANGES AWS** and needs
its own approval.

## 2. Check the artifact

```powershell
git status --short          # expect nothing
git rev-parse HEAD          # expect the reviewed commit
.\scripts\build.ps1 -Synth
.\scripts\test.ps1
(Get-FileHash build\location_resolver.zip -Algorithm SHA256).Hash
```

The hash should match the reviewed one. If it differs, find out why first.

## 3. Check the cost

Look up current us-east-1 prices for DynamoDB on-demand requests, storage and
point-in-time recovery, and for Lambda, HTTP API and CloudWatch Logs. **The table
and its backups survive `cdk destroy` and keep costing money.** Consider a
budget alert.

## 4. Review, then deploy

```powershell
cdk diff --method template --profile <profile>
```

`--method template` keeps this read-only. By default, `cdk diff` may create a
temporary change set in the account.
Expect one table, one function, one role with its policy, one log group, and one
API with a single route.

**CHANGES AWS:**

```powershell
cdk deploy --profile <profile>
```

Save the outputs `ResolveUrl`, `ResolveInvokeArn`, `TableName` and
`FunctionName`.

## 5. Allow one caller

**CHANGES AWS.** Grant `execute-api:Invoke` on `ResolveInvokeArn` to one chosen
identity, using the policy in `design.md`. An administrator profile may already
have this permission.

## 6. Smoke test, synthetic data only

**CHANGES AWS**, because it stores items. Save this outside the repository as
`smoke.py`. It signs requests with the profile and never prints credentials.

```python
import json, sys, urllib.error, urllib.request
import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

profile, url = sys.argv[1:]
credentials = boto3.Session(profile_name=profile).get_credentials().get_frozen_credentials()
BASE = {"address1": "123 Example Street", "address2": "Apt 4B", "city": "Example City",
        "state": "FL", "postal_code": "32601", "country": "US"}

def send(body, sign=True):
    data = json.dumps(body).encode()
    request = AWSRequest("POST", url, data=data, headers={"content-type": "application/json"})
    if sign:
        SigV4Auth(credentials, "execute-api", "us-east-1").add_auth(request)
    call = urllib.request.Request(url, data, dict(request.headers), method="POST")
    try:
        with urllib.request.urlopen(call) as reply:
            return reply.status, reply.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()

print("unsigned, expect 403:", send({"address": BASE}, sign=False))
print("mint, expect 201:    ", send({"address": BASE}))
print("repeat, expect 200:  ", send({"address": BASE}))
print("invalid, expect 422: ", send({"address": BASE | {"state": "PR"}}))
print("neighbor, expect 201:", send({"address": BASE | {"address2": "Apt 4C"},
                                     "include_candidates": True}))
```

The mint and the repeat must return the same `location_id`.

## 7. Observe (read-only)

- **Logs:** one JSON line per request in the function's log group, none of them
  containing an address.
- **Table:** two items per minted address. Only `LOC#` items appear in `GSI1`.
- **Lambda report lines:** record the first real duration, memory and cold-start
  figures. Adjust the 256 MB and 10-second settings only from evidence.

## 8. Undo

**CHANGES AWS:**

```powershell
cdk destroy --profile <profile>
```

This removes the API, function, role and logs. **The table stays.** Deleting it
is permanent for every location ID, so it is a separate decision:

```powershell
aws dynamodb delete-table --table-name <TableName> --region us-east-1 --profile <profile>
```

To roll back code only, check out the previous reviewed commit, rebuild and
deploy. If `IDENTITY_VERSION` changed between the two commits, stop and think
first: the versions will give the same address different IDs.
