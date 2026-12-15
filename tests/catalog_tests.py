"""Tests for the scenario catalog, on small synthetic files (no real data or API key needed)."""
import json

import numpy as np
import pytest
import xarray as xr

from clio import data_processor
from clio.catalog import Catalog

BBOX = {"sw": [25.5, -81.0], "ne": [25.53, -80.96]}


def _write(path, name, layers=0, offset=0.0):
    x = 500000.0 + 500 * np.arange(10)
    y = 2824000.0 - 500 * np.arange(10)
    time = np.arange("2011-01-01", "2011-01-21", dtype="datetime64[D]").astype("datetime64[ns]")
    dims, shape = ["time", "y", "x"], [20, 10, 10]
    coords = {"time": time, "y": ("y", y, {"axis": "Y"}), "x": ("x", x, {"axis": "X"})}
    values = np.full(shape, offset, "f4")
    if layers:
        dims.insert(1, "layer")
        coords["layer"] = np.arange(1, layers + 1)
        values = np.stack([values + n for n in coords["layer"]], axis=1)
    ds = xr.Dataset({name: (dims, values, {"long_name": name, "units": "m", "grid_mapping": "crs"}),
                     "crs": ((), 0, {"epsg_code": "EPSG:26917"})}, coords)
    path.parent.mkdir(parents=True, exist_ok=True)
    ds.to_netcdf(path)


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(data_processor, "_reverse_geocode", lambda bbox: [])
    period = {"start": "2011-01-01", "end": "2011-01-20"}
    _write(tmp_path / "base" / "rain.nc", "rain", offset=2.0)
    _write(tmp_path / "base" / "head.nc", "head", layers=3)
    _write(tmp_path / "far" / "rain.nc", "rain", offset=-5.0)
    rain = {"long_name": "Rain", "units": "m", "time_range": period, "layers": []}
    head = {"long_name": "Head", "units": "m", "time_range": period, "layers": [1, 2, 3]}
    (tmp_path / "catalog.json").write_text(json.dumps({"scenarios": [
        {"id": "base", "label": "Baseline", "variables": {"rain": rain, "head": head}},
        {"id": "far", "label": "Far future", "variables": {"rain": {**rain, "comment": "Signed."}}},
    ]}))
    return Catalog(str(tmp_path))


def _mean(catalog, scenario, variable, layer=None):
    ds, labels = catalog.resolve(scenario, variable, layer)
    result = data_processor.process_region(ds, BBOX, ["2011-01-01", "2011-01-20"], variable)
    return result, labels


def test_scenario_and_layer_select_the_right_data(catalog):
    assert _mean(catalog, "base", "rain")[0]["stats"]["mean"] == 2.0
    assert _mean(catalog, None, "rain")[0]["stats"]["mean"] == 2.0
    result, labels = _mean(catalog, "base", "head", 3)
    assert result["stats"]["mean"] == 3.0
    assert labels["model_layer"].startswith("3 of 3")


def test_heatmap_scale_covers_negative_values(catalog):
    result, labels = _mean(catalog, "far", "rain")
    assert (result["heatmap"]["min_val"], result["heatmap"]["max_val"]) == (-5.0, 0.0)
    assert labels == {"scenario": "Far future", "note": "Signed."}


@pytest.mark.parametrize("args", [("nope", "rain"), ("far", "head"), ("base", "head", 9),
                                  ("base", "../far/rain")])
def test_requests_outside_the_catalog_are_refused(catalog, args):
    with pytest.raises(ValueError):
        catalog.resolve(*args)


def test_export_keeps_only_the_selected_layer(catalog, tmp_path):
    ds, _ = catalog.resolve("base", "head", 2)
    data, filename = data_processor.export_region_netcdf(
        ds, BBOX, ["2011-01-01", "2011-01-20"], "head", label="base")
    assert filename == "clio_base_layer2_head_2011-01-01_2011-01-20.nc"
    (tmp_path / "out.nc").write_bytes(data)
    with xr.open_dataset(tmp_path / "out.nc") as out:
        assert out["head"].dims == ("time", "y", "x")
        assert float(out["head"].mean()) == 2.0


def test_prompt_lists_every_scenario(catalog):
    text = catalog.prompt_block({"sw": [25, -81], "ne": [26, -80]})
    assert "Baseline" in text and "Far future" in text and "model layers 1-3" in text


def test_single_file_is_served_as_one_scenario(tmp_path):
    _write(tmp_path / "one.nc", "rain")
    single = Catalog(str(tmp_path / "one.nc"))
    assert list(single.scenarios[0]["variables"]) == ["rain"]
    assert single.resolve(None, "rain")[1] == {"scenario": "one.nc"}
