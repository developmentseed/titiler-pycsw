"""Load the sample collection and items into a pycsw STAC API.

Uses pycsw's STAC transactional endpoints, so `manager.transactions` must be on
and the caller's IP in `manager.allowed_ips` (both true for the compose stack).
Re-running is safe: records that already exist are replaced in place.

    python stack/seed.py                                  # http://localhost:8000/stac
    python stack/seed.py --url http://localhost:8300/stac
    python stack/seed.py --wait 60                        # wait for pycsw to come up

The sample records are copies of items in the `sentinel-2-iceland` collection
of EOEPCA's develop-v2 catalogue. That catalogue is a shared service: never
seed it. The script only writes to a loopback host unless `--allow-remote` is
given, for your own pycsw elsewhere.

Standard library only, so it runs without installing the project.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

STACK_DIR = Path(__file__).resolve().parent
COLLECTION_FILE = STACK_DIR / "sample_collection.json"
ITEMS_DIR = STACK_DIR / "items"

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def request(
    method: str, url: str, body: Optional[Dict[str, Any]] = None
) -> Tuple[int, str]:
    """Send one JSON request and return the status code and response text."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def wait_for(url: str, timeout: float) -> None:
    """Poll `url` until it answers, or give up after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            status, _ = request("GET", url)
            if status < 500:
                return
        except (urllib.error.URLError, OSError):
            pass

        if time.monotonic() > deadline:
            sys.exit(f"pycsw did not answer at {url} within {timeout:.0f}s")
        time.sleep(2)


def upsert(collection_url: str, record_url: str, record: Dict[str, Any]) -> str:
    """Create `record`, or replace it if `record_url` already exists."""
    exists, _ = request("GET", record_url)
    if exists == 200:
        status, text = request("PUT", record_url, record)
        action = "replaced"
    else:
        status, text = request("POST", collection_url, record)
        action = "created"

    if status >= 400:
        sys.exit(f"{action[:-1]} {record['id']} failed ({status}): {text[:500]}")

    return action


def main() -> None:
    """Seed the catalogue."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--url",
        default="http://localhost:8000/stac",
        help="pycsw STAC API root (default: %(default)s)",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=0,
        metavar="SECONDS",
        help="wait up to this long for pycsw to answer before seeding",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow seeding a catalogue that is not on localhost",
    )
    args = parser.parse_args()
    url = args.url.rstrip("/")

    host = urlsplit(url).hostname
    if host not in LOOPBACK_HOSTS and not args.allow_remote:
        sys.exit(
            f"refusing to write to {host}: pass --allow-remote if this is your own "
            "pycsw (never a shared catalogue such as EOEPCA's)"
        )

    if args.wait:
        wait_for(url, args.wait)

    collection = json.loads(COLLECTION_FILE.read_text())
    cid = collection["id"]
    action = upsert(f"{url}/collections", f"{url}/collections/{cid}", collection)
    print(f"collection {cid}: {action}")

    for path in sorted(ITEMS_DIR.glob("*.json")):
        item = json.loads(path.read_text())
        item["collection"] = cid
        action = upsert(
            f"{url}/collections/{cid}/items",
            f"{url}/collections/{cid}/items/{item['id']}",
            item,
        )
        print(f"item {item['id']}: {action}")


if __name__ == "__main__":
    main()
