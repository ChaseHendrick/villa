"""fit.py --input as the URL of a published .lasagna.json manifest.

The manifest is read from its URL and each relative path in it (group Zarrs,
the umbilicus JSON) resolves beside the manifest, as the Lasagna dataset
loader resolves them; no lasagna-remote.json marker is needed. Local inputs
are read exactly as before.
"""
from __future__ import annotations

from functools import partial
import http.server
import json
from pathlib import Path
import threading
from unittest import mock

import numpy as np
import pytest
import torch
from vc_reader.reader import ZarrWriter, open_zarr

import fit_data
from lasagna_volume import LasagnaVolume, is_remote_location, join_remote_location

_SHAPE = (3, 4, 5, 6)  # channels, z, y, x


class _Quiet(http.server.SimpleHTTPRequestHandler):
	def log_message(self, *_args) -> None:
		pass


def _publish(root: Path) -> Path:
	"""A manifest with a relative group Zarr and umbilicus, as published."""
	folder = root / "PHerc0139" / "lasagna"
	data = np.arange(np.prod(_SHAPE), dtype=np.uint8).reshape(_SHAPE)
	array = ZarrWriter.create(
		folder / "surface.ome.zarr" / "0", shape=_SHAPE, chunks=_SHAPE, dtype="|u1",
		compressor=None, separator="/",
	)
	array[...] = data
	(folder / "umbilicus.json").write_text(json.dumps({"control_points": [
		{"x": 2.0, "y": 3.0, "z": 0.0}, {"x": 2.5, "y": 3.5, "z": 4.0},
	]}), encoding="utf-8")
	manifest = folder / "volume.lasagna.json"
	manifest.write_text(json.dumps({
		"version": 2,
		"source_to_base": 1.0,
		"base_shape_zyx": list(_SHAPE[1:]),
		"grad_mag_encode_scale": 1000.0,
		"grad_mag_factor": 1.0,
		"umbilicus_json": "umbilicus.json",
		"groups": {"surface": {
			"zarr": "surface.ome.zarr/0", "scaledown": 0, "channels": ["grad_mag", "nx", "ny"],
		}},
	}) + "\n", encoding="utf-8")
	return manifest


@pytest.fixture
def served(tmp_path):
	"""The published manifest, as a local path and as an http:// URL."""
	manifest = _publish(tmp_path / "bucket")
	server = http.server.ThreadingHTTPServer(
		("127.0.0.1", 0), partial(_Quiet, directory=str(tmp_path / "bucket")),
	)
	threading.Thread(target=server.serve_forever, daemon=True).start()
	url = f"http://127.0.0.1:{server.server_port}/PHerc0139/lasagna/volume.lasagna.json"
	yield manifest, url
	server.shutdown()
	server.server_close()


class _RecordingCache:
	"""Stands in for the sparse chunk caches; keeps the reader it is given."""

	def __init__(self, *, channels, reader, vol_shape_zyx, channel_indices, is_3d_zarr, device) -> None:
		self.channels = list(channels)
		self.reader = reader
		self.vol_shape_zyx = vol_shape_zyx
		self.channel_indices = dict(channel_indices)
		self.is_3d_zarr = bool(is_3d_zarr)
		self.chunk_table = torch.zeros(1, dtype=torch.int64, device=device)


def _stream(path: str):
	with (
		mock.patch("sparse_cache.SparseChunkGroupCache", _RecordingCache),
		mock.patch("sparse_pool_cache.PooledChunkGroupCache", _RecordingCache),
	):
		return fit_data.load_3d_streaming(path=path, device=torch.device("cpu"), require_umbilicus=True)


def test_url_manifest_resolves_relative_paths_beside_it(served):
	_manifest, url = served
	vol = LasagnaVolume.load(url)
	base = url.rpartition("/")[0]
	assert vol.remote and vol.remote_url == url
	assert vol.location("surface.ome.zarr/0") == f"{base}/surface.ome.zarr/0"
	assert json.loads(vol.read_relative_text("umbilicus.json"))["control_points"][0]["x"] == 2.0
	source = fit_data.resolve_streaming_zarr_source(vol, vol.groups["surface"])
	assert source.remote and source.zarr_path == f"{base}/surface.ome.zarr/0"
	with pytest.raises(ValueError, match="read-only"):
		vol.save()


def test_url_manifest_loads_as_the_local_one_does(served):
	manifest, url = served
	assert fit_data.get_preprocessed_params(url) == fit_data.get_preprocessed_params(str(manifest))
	remote = _stream(url)
	local = _stream(str(manifest))
	assert remote.size == local.size
	assert torch.equal(remote.umbilicus_points, local.umbilicus_points)
	assert torch.equal(remote.umbilicus_xy_lookup, local.umbilicus_xy_lookup)
	assert remote.channel_spacing == local.channel_spacing
	remote_reader = next(iter(remote.sparse_caches.values())).reader
	local_reader = next(iter(local.sparse_caches.values())).reader
	np.testing.assert_array_equal(remote_reader[...], local_reader[...])
	np.testing.assert_array_equal(open_zarr(f"{url.rpartition('/')[0]}/surface.ome.zarr/0")[...],
		open_zarr(manifest.parent / "surface.ome.zarr" / "0")[...])


def test_a_missing_url_manifest_is_reported(served):
	_manifest, url = served
	with pytest.raises(FileNotFoundError, match="does not exist"):
		LasagnaVolume.load(url.replace("volume.lasagna.json", "absent.lasagna.json"))
	with pytest.raises(ValueError, match=".lasagna.json manifest URL"):
		LasagnaVolume.load(url.rpartition("/")[0] + "/")


def test_local_inputs_resolve_as_before(served):
	manifest, _url = served
	vol = LasagnaVolume.load(manifest)
	assert not vol.remote and vol.path == manifest.resolve()
	assert vol.location("surface.ome.zarr/0") == str(manifest.resolve().parent / "surface.ome.zarr/0")
	source = fit_data.resolve_streaming_zarr_source(vol, vol.groups["surface"])
	assert not source.remote and Path(source.zarr_path) == manifest.resolve().parent / "surface.ome.zarr" / "0"


def test_remote_locations_and_joins():
	assert is_remote_location("https://host/a/v.lasagna.json")
	assert is_remote_location("s3://bucket/a/v.lasagna.json")
	assert not is_remote_location("/data/v.lasagna.json")
	assert not is_remote_location("C:/data/v.lasagna.json")
	assert join_remote_location("s3://bucket/a", "g.zarr/0") == "s3://bucket/a/g.zarr/0"
	assert join_remote_location("https://h/a?x=1", "g z.zarr/0") == "https://h/a/g%20z.zarr/0?x=1"
	assert join_remote_location("https://h/a", "https://other/g.zarr") == "https://other/g.zarr"
	for bad in ("../g.zarr", "/g.zarr", "a/./g.zarr", ""):
		with pytest.raises(ValueError):
			join_remote_location("https://h/a", bad)
