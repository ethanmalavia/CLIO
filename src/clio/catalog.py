"""
Which datasets this CLIO process serves.

NETCDF_DATA_PATH is either
  - a directory written by deploy/prepare_data.py: several scenarios, one NetCDF
    file per scenario and variable, described by catalog.json; or
  - a single NetCDF file, served as the only scenario.
"""
import json
import threading
from pathlib import Path

import xarray as xr

from clio.cf_utils import dataset_prompt_block, format_units, get_cf_axes

_SKIP = {"crs", "spatial_ref", "grid_mapping"}


class Catalog:
    def __init__(self, path: str):
        self._root = Path(path)
        self._open = {}
        self._lock = threading.Lock()
        if self._root.is_dir():
            # Files are opened on first use: opening all of them over a Cloud
            # Storage mount would slow every cold start.
            text = (self._root / "catalog.json").read_text(encoding="utf-8")
            self.scenarios = json.loads(text)["scenarios"]
            self._single   = None
        else:
            self._single   = xr.open_dataset(path, chunks="auto")
            self.scenarios = [self._describe_single()]
        self._by_id = {s["id"]: s for s in self.scenarios}

    def _describe_single(self) -> dict:
        ds = self._single
        t  = ds[get_cf_axes(ds)["t_dim"]].values
        time_range = {"start": str(t[0])[:10], "end": str(t[-1])[:10]}
        return {
            "id":    "default",
            "label": str(ds.attrs.get("title", self._root.name)),
            "variables": {
                v: {"long_name":  str(ds[v].attrs.get("long_name", v)),
                    "units":      str(ds[v].attrs.get("units", "unknown")),
                    "time_range": time_range,
                    "layers":     []}
                for v in ds.data_vars
                if v not in _SKIP and ds[v].ndim > 0 and "grid_mapping_name" not in ds[v].attrs
            },
        }

    def any_dataset(self) -> xr.Dataset:
        """A dataset to read the grid from; all scenarios share one grid."""
        first = self.scenarios[0]
        return self._dataset(first["id"], next(iter(first["variables"])))

    def _dataset(self, scenario: str, variable: str) -> xr.Dataset:
        if self._single is not None:
            return self._single
        key = (scenario, variable)
        with self._lock:
            if key not in self._open:
                self._open[key] = xr.open_dataset(
                    self._root / scenario / f"{variable}.nc", chunks="auto")
            return self._open[key]

    def resolve(self, scenario: str | None, variable: str, layer=None) -> tuple[xr.Dataset, dict]:
        """
        Return (dataset, labels) for a request. The dataset has no layer
        dimension; labels say what was selected, for the stats block.
        Raises ValueError for anything not in the catalog.
        """
        if scenario is None:
            scenario = self.scenarios[0]["id"]
        entry = self._by_id.get(scenario)
        if entry is None:
            raise ValueError(f"Unknown scenario: {scenario}")
        info = entry["variables"].get(variable)
        if info is None:
            raise ValueError(f"{variable} is not available for {entry['label']}.")

        ds     = self._dataset(scenario, variable)
        labels = {"scenario": entry["label"]}
        layers = info["layers"]
        if layers:
            layer = layers[0] if layer is None else layer
            if layer not in layers:
                raise ValueError(f"Layer must be between {layers[0]} and {layers[-1]}.")
            ds = ds.sel(layer=layer)
            labels["model_layer"] = f"{layer} of {len(layers)} (1 is the top layer)"
        if info.get("comment"):
            labels["note"] = info["comment"]
        return ds, labels

    def prompt_block(self, lat_lon_bounds: dict) -> str:
        """Dataset description for the agent's system prompt."""
        if self._single is not None:
            return dataset_prompt_block(self._single, lat_lon_bounds=lat_lon_bounds)

        sw, ne = lat_lon_bounds["sw"], lat_lon_bounds["ne"]
        lines = [
            "DATASET INFORMATION:",
            "Daily BISECT model data for South Florida on a 500 m grid, in several scenarios. "
            "The user picks one scenario and one variable at a time (and one model layer, for "
            "variables that have layers) from dropdowns. The current selection covers only "
            "those: to compare scenarios, variables or layers, the user has to load each one.",
            f"Spatial extent: latitude {sw[0]} to {ne[0]}, longitude {sw[1]} to {ne[1]} "
            "(decimal degrees, full dataset domain)",
        ]
        for s in self.scenarios:
            lines.append(f"Scenario: {s['label']}")
            for name, v in s["variables"].items():
                layers = f", model layers {v['layers'][0]}-{v['layers'][-1]} (1 is the top)" if v["layers"] else ""
                note   = f". {v['comment']}" if v.get("comment") else ""
                lines.append(f"  - {name} ({v['long_name']}): units={format_units(v['units'])}, "
                             f"{v['time_range']['start']} to {v['time_range']['end']}{layers}{note}")
        return "\n".join(lines)
