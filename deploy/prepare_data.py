"""
Turn the raw BISECT scenario files into the layout CLIO serves:

    OUT/catalog.json               scenarios, variables, units, dates, layers
    OUT/<scenario>/<variable>.nc   one variable per file

    python deploy/prepare_data.py data/data/netcdf/clioNewData data/prepared

Grid, dates and values are unchanged, except that cells holding no data are
marked as such instead of 0 (see VARIABLES: zero_is_nodata, mask_to_aquifer).
Files are re-chunked so that a region's full time series, for one model layer,
can be read without decompressing the whole file.

Finished files are skipped, so it can be re-run after adding or replacing a
source file (delete the matching output to redo it). Unreadable source files,
such as interrupted downloads, are reported and left out of the catalog.
"""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import netCDF4
import numpy as np

SCENARIOS = {
    "baseline":      "Baseline (2011-2019)",
    "nearfuture245": "Near future, SSP2-4.5 (2051-2059)",
    "nearfuture585": "Near future, SSP5-8.5 (2051-2059)",
    "farfuture245":  "Far future, SSP2-4.5 (2091-2099)",
    "farfuture585":  "Far future, SSP5-8.5 (2091-2099)",
}

# id -> source file suffix, source variable name, display name, and fixes.
VARIABLES = {
    "salinity": dict(
        suffix="_surface_salinity_daily.nc", source="salinity",
        long_name="Surface water salinity",
        # 0 marks cells without surface water; the earlier *_surface.nc files
        # hold NaN in exactly these cells. Left as 0 they would dilute every mean.
        zero_is_nodata=True),
    "temperature": dict(
        suffix="_surface_temperature_daily.nc", source="temperature",
        long_name="Surface water temperature"),
    "rainfall": dict(
        suffix="_Rainfall_daily.nc", source="rainfall", long_name="Rainfall"),
    "gw_recharge": dict(
        suffix="_GW_recharge_daily.nc", source="gw_recharge",
        long_name="Groundwater recharge", mask_to_aquifer=True),
    "gw_etg": dict(
        suffix="_GW_ETg_daily.nc", source="gw_etg",
        long_name="Groundwater evapotranspiration", mask_to_aquifer=True,
        comment="Negative values are water leaving the aquifer: the more negative, "
                "the stronger the evapotranspiration."),
    "head": dict(
        suffix="_GW_table.nc", source="head", long_name="Groundwater hydraulic head"),
    "gw_salinity": dict(
        suffix="_GW_salinity.nc", source="salinity", long_name="Groundwater salinity"),
}

EPSG       = "EPSG:26917"
FILL       = -9999.0
TIME_CHUNK = 366
Y_CHUNK, X_CHUNK = 31, 37


def find_sources(raw_dir: Path) -> dict:
    """{(scenario, variable): path}, matched on file name regardless of case or folder."""
    files = {p.name.lower(): p for p in raw_dir.rglob("*.nc")}
    return {(s, v): files.get((s + spec["suffix"]).lower())
            for s in SCENARIOS for v, spec in VARIABLES.items()}


def aquifer_mask(head_path: Path) -> np.ndarray:
    """Cells where the top model layer has a head at any time (active groundwater cells)."""
    with netCDF4.Dataset(head_path) as ds:
        head = ds["head"]
        active = np.zeros(head.shape[2:], bool)
        for t in range(0, head.shape[0], TIME_CHUNK):
            active |= ~np.ma.getmaskarray(head[t:t + TIME_CHUNK, 0]).all(axis=0)
    return active


def convert(src_path: Path, out_path: Path, var_id: str, scenario: str, active) -> None:
    spec = VARIABLES[var_id]
    tmp  = out_path.with_suffix(".partial")
    with netCDF4.Dataset(src_path) as src, netCDF4.Dataset(tmp, "w") as out:
        src.set_auto_maskandscale(False)
        da      = src[spec["source"]]
        layered = "layer" in da.dimensions
        assert da.dimensions == (("time", "layer", "y", "x") if layered else ("time", "y", "x"))

        out.setncatts({k: src.getncattr(k) for k in src.ncattrs()})
        out.Conventions = "CF-1.8"
        out.scenario    = SCENARIOS[scenario]
        for dim in da.dimensions:
            out.createDimension(dim, src.dimensions[dim].size)
            coord = src[dim]
            new = out.createVariable(dim, coord.dtype, (dim,))
            new.setncatts({k: coord.getncattr(k) for k in coord.ncattrs() if k != "_FillValue"})
            new[:] = coord[:]
        for dim in ("x", "y"):
            out[dim].axis          = dim.upper()
            out[dim].standard_name = f"projection_{dim}_coordinate"
        out["time"].axis          = "T"
        out["time"].standard_name = "time"
        crs = out.createVariable("crs", "i4")
        crs.setncatts({k: src["crs"].getncattr(k) for k in src["crs"].ncattrs()})
        crs.epsg_code = EPSG

        fill   = da.getncattr("_FillValue") if "_FillValue" in da.ncattrs() else FILL
        chunks = (min(TIME_CHUNK, da.shape[0]), *((1,) if layered else ()), Y_CHUNK, X_CHUNK)
        new = out.createVariable(var_id, da.dtype, da.dimensions, fill_value=fill, zlib=True,
                                 complevel=4, shuffle=True, chunksizes=chunks)
        new.set_auto_maskandscale(False)  # copy stored values as they are, packed or not
        new.setncatts({k: da.getncattr(k) for k in da.ncattrs() if k != "_FillValue"})
        if new.long_name != spec["long_name"]:
            new.source_long_name = new.long_name
        new.long_name    = spec["long_name"]
        new.grid_mapping = "crs"
        if "comment" in spec:
            new.comment = spec["comment"]

        changes = ["re-chunked"]
        if spec.get("zero_is_nodata"):
            changes.append("cells equal to 0 marked as no data")
        if spec.get("mask_to_aquifer"):
            changes.append("cells outside the active top groundwater layer marked as no data")
        for t in range(0, da.shape[0], TIME_CHUNK):
            block = da[t:t + TIME_CHUNK]
            if spec.get("zero_is_nodata"):
                block[block == 0] = fill
            if spec.get("mask_to_aquifer"):
                outside = block[:, ~active]
                if np.any((outside != 0) & (outside != fill)):
                    raise ValueError(f"{src_path.name}: nonzero values outside the aquifer mask")
                block[:, ~active] = fill
            new[t:t + TIME_CHUNK] = block

        note = (f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}: deploy/prepare_data.py from "
                f"{src_path.name}: {', '.join(changes)}")
        out.history = f"{note}\n{src.history}" if "history" in src.ncattrs() else note
    check(src_path, tmp, var_id, active)
    os.replace(tmp, out_path)


def check(src_path: Path, out_path: Path, var_id: str, active) -> None:
    """Compare decoded values with the source on days spread over the whole period."""
    spec = VARIABLES[var_id]
    with netCDF4.Dataset(src_path) as src, netCDF4.Dataset(out_path) as out:
        a, b = src[spec["source"]], out[var_id]
        if a.shape != b.shape or np.any(src["time"][:] != out["time"][:]):
            raise ValueError(f"{out_path}: dimensions differ from {src_path.name}")
        for t in np.linspace(0, a.shape[0] - 1, 12).astype(int):
            want, got = np.ma.filled(a[t].astype("f8"), np.nan), np.ma.filled(b[t].astype("f8"), np.nan)
            if spec.get("zero_is_nodata"):
                want[want == 0] = np.nan
            if spec.get("mask_to_aquifer"):
                want[~active] = np.nan
            if not np.array_equal(want, got, equal_nan=True):
                raise ValueError(f"{out_path}: values differ from {src_path.name} on day {t}")


def describe(path: Path, var_id: str) -> dict:
    with netCDF4.Dataset(path) as ds:
        da, t = ds[var_id], ds["time"]
        days  = netCDF4.num2date(t[[0, -1]], t.units, getattr(t, "calendar", "standard"))
        info  = {
            "long_name":  da.long_name,
            "units":      da.units,
            "time_range": {"start": days[0].strftime("%Y-%m-%d"), "end": days[1].strftime("%Y-%m-%d")},
            "layers":     [int(n) for n in ds["layer"][:]] if "layer" in da.dimensions else [],
        }
        if "comment" in VARIABLES[var_id]:
            info["comment"] = VARIABLES[var_id]["comment"]
        return info


def main(raw_dir: str, out_dir: str) -> None:
    out     = Path(out_dir)
    sources = find_sources(Path(raw_dir))
    catalog, problems, grid = [], [], None

    for scenario, label in SCENARIOS.items():
        variables, active = {}, None
        for var_id, spec in VARIABLES.items():
            src, dest = sources[scenario, var_id], out / scenario / f"{var_id}.nc"
            if not dest.exists():
                if src is None:
                    problems.append(f"{scenario}/{var_id}: no source file")
                    continue
                try:
                    with netCDF4.Dataset(src) as ds:
                        xy = (ds["x"][:].data.tobytes(), ds["y"][:].data.tobytes())
                except OSError as e:
                    problems.append(f"{scenario}/{var_id}: cannot read {src.name} ({e.strerror or e}); "
                                    "incomplete download?")
                    continue
                grid = grid or xy
                if xy != grid:
                    raise ValueError(f"{src.name} is on a different grid")
                if spec.get("mask_to_aquifer") and active is None:
                    active = aquifer_mask(sources[scenario, "head"])
                print(f"{scenario}/{var_id} <- {src.name}", flush=True)
                dest.parent.mkdir(parents=True, exist_ok=True)
                convert(src, dest, var_id, scenario, active)
            variables[var_id] = describe(dest, var_id)
        if variables:
            catalog.append({"id": scenario, "label": label, "variables": variables})

    out.mkdir(parents=True, exist_ok=True)
    (out / "catalog.json").write_text(json.dumps({"scenarios": catalog}, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out / 'catalog.json'}")
    for p in problems:
        print(f"MISSING  {p}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(*sys.argv[1:])
