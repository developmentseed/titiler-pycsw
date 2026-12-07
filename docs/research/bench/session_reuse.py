"""Cost of a fresh `StacApiIO` (requests.Session) per STAC search vs reusing one.

    python session_reuse.py https://earth-search.aws.element84.com/v1 [N]

What titiler-stacapi's `get_assets` did per uncached tile (fresh) versus the
patch in docs/research/patches/ (reused). Sequential, one item per search, so
the difference is connection setup (TCP + TLS) rather than payload.
Needs pystac-client only.
"""

import statistics
import sys
import time

from pystac_client import ItemSearch
from pystac_client.stac_api_io import StacApiIO

URL = sys.argv[1].rstrip("/")
N = int(sys.argv[2]) if len(sys.argv) > 2 else 15
METHOD = sys.argv[3] if len(sys.argv) > 3 else "POST"


def search(stac_io: StacApiIO, i: int) -> float:
    t0 = time.perf_counter()
    # vary the bbox so no intermediate cache answers twice
    bbox = [10 + i * 0.01, 45, 10.1 + i * 0.01, 45.1]
    list(
        ItemSearch(
            f"{URL}/search",
            method=METHOD,
            stac_io=stac_io,
            bbox=bbox,
            limit=1,
            max_items=1,
        ).items_as_dicts()
    )
    return 1000 * (time.perf_counter() - t0)


shared = StacApiIO()
search(shared, -1)  # open the connection once

# interleaved, so drift in the remote API's latency hits both alike
fresh, reused = [], []
for i in range(N):
    # alternate which goes first, so a server-side cache warmed by the first
    # request for a bbox does not favour one variant
    if i % 2:
        fresh.append(search(StacApiIO(), i))
        reused.append(search(shared, i))
    else:
        reused.append(search(shared, i))
        fresh.append(search(StacApiIO(), i))

print(
    f"fresh session  : median {statistics.median(fresh):.0f} ms "
    f"(min {min(fresh):.0f}, max {max(fresh):.0f})"
)
print(
    f"reused session : median {statistics.median(reused):.0f} ms "
    f"(min {min(reused):.0f}, max {max(reused):.0f})"
)
