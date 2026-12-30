"""Send synthetic requests through the real handler and print what happens.

Run ``python examples/trace_requests.py`` from the project root. Storage is
moto, an in-process emulator, so nothing leaves this computer. It needs the
packages in requirements-dev.txt.
"""

import json
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
os.environ |= {
    "AWS_ACCESS_KEY_ID": "testing",
    "AWS_SECRET_ACCESS_KEY": "testing",
    "AWS_CONFIG_FILE": os.devnull,
    "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
    "AWS_EC2_METADATA_DISABLED": "true",
}

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

from conftest import create_table  # noqa: E402
from location_resolver import handle  # noqa: E402
from repository import DynamoLocationRepository  # noqa: E402
from resolver import LocationResolver  # noqa: E402
from support import INDEX_NAME, TABLE_NAME, SpyClient  # noqa: E402

BASE = {
    "address1": "123 Example Street",
    "address2": "Apt 4B",
    "city": "Example City",
    "state": "FL",
    "postal_code": "32601",
    "country": "US",
}
REQUESTS = {
    "exact miss: a new ID is minted": {"address": BASE},
    "exact hit: another spelling, the same ID": {
        "address": BASE | {"address1": "123 EXAMPLE ST.", "address2": "apartment #4b"}
    },
    "a neighbor: a new ID, with an advisory candidate": {
        "address": BASE | {"address2": "Apt 4C"},
        "include_candidates": True,
    },
    "unsafe: a unit without a designator": {"address": BASE | {"address2": "4B"}},
}


def main() -> None:
    logging.basicConfig(format="log: %(message)s", stream=sys.stdout)
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        create_table(client)
        for title, body in REQUESTS.items():
            print(f"\n--- {title}\nrequest: {json.dumps(body)}")
            # A new client and service each time: only the table is shared.
            spy = SpyClient(client)
            repository = DynamoLocationRepository(
                spy, table_name=TABLE_NAME, index_name=INDEX_NAME
            )
            response = handle(
                {"body": json.dumps(body)},
                resolver_provider=lambda: LocationResolver(repository),  # noqa: B023
                time_left=lambda: 10.0,
                request_id="example",
            )
            print(f"HTTP {response['statusCode']}")
            print(json.dumps(json.loads(response["body"]), indent=2))
            print("DynamoDB calls:", spy.counts)

        print("\n--- the two items stored for the last location")
        items = client.scan(TableName=TABLE_NAME)["Items"]
        newest = max(items, key=lambda item: item.get("created_at", {}).get("S", ""))
        for item in items:
            if item["location_id"] == newest["location_id"]:
                print(json.dumps(item))


if __name__ == "__main__":
    main()
