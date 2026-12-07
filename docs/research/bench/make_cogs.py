"""Write the synthetic COGs the async-io micro-benchmark serves.

    uv run python docs/research/bench/make_cogs.py OUT_DIR

Two layouts over the same WebMercator z=10 tile (TILE below):

- `big.tif`: one 4096x4096 COG covering the tile ("few big items").
- `grid_{row}_{col}.tif`: a 4x4 grid of 512x512 COGs, each covering 1/16 of the
  tile ("many small items"): every one of them is needed to fill a tile.

Each file is a 3-band uint8 COG, 256px blocks, deflate, with overviews.
"""

import json
import sys
from pathlib import Path

import morecantile
import numpy
import rasterio
from rasterio.transform import from_bounds

TILE = morecantile.Tile(x=540, y=367, z=10)
GRID = 4


def write_cog(path: Path, bounds, size: int, seed: int) -> None:
    rng = numpy.random.default_rng(seed)
    data = rng.integers(1, 255, size=(3, size, size), dtype="uint8")
    profile = {
        "driver": "COG",
        "width": size,
        "height": size,
        "count": 3,
        "dtype": "uint8",
        "crs": "EPSG:3857",
        "transform": from_bounds(*bounds, size, size),
        "blocksize": 256,
        "compress": "DEFLATE",
        "overview_resampling": "nearest",
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(data)


def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    tms = morecantile.tms.get("WebMercatorQuad")
    xmin, ymin, xmax, ymax = tms.xy_bounds(TILE)

    items = {"few": [], "many": []}

    write_cog(out / "big.tif", (xmin, ymin, xmax, ymax), 4096, 0)
    items["few"].append({"name": "big.tif", "bounds_3857": [xmin, ymin, xmax, ymax]})

    dx, dy = (xmax - xmin) / GRID, (ymax - ymin) / GRID
    for row in range(GRID):
        for col in range(GRID):
            b = (
                xmin + col * dx,
                ymax - (row + 1) * dy,
                xmin + (col + 1) * dx,
                ymax - row * dy,
            )
            name = f"grid_{row}_{col}.tif"
            write_cog(out / name, b, 512, row * GRID + col + 1)
            items["many"].append({"name": name, "bounds_3857": list(b)})

    (out / "layout.json").write_text(
        json.dumps({"tile": [TILE.x, TILE.y, TILE.z], **items}, indent=1)
    )
    print(f"wrote {1 + GRID * GRID} COGs to {out}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
