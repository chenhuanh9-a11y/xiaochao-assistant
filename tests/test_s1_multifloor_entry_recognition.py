"""Tests for S1 multi-floor (-1/-2/-3) common-coordinate fast retrieval and locking."""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import cv2
import numpy as np
import pytest

from s1_common_coordinate_filter import CommonCoordinateFilter
from s1_pose_prior import AcknowledgedPose, CoordinatePriorIndex
from s1_private_experiment import PrivateRoundPool


REAL_NIGHTMARE_PACK = Path(
    r"E:\codex\deliveries\星图-结构包更新-2.106.3194610\星图-磷光症-噩梦-结构包-2.106.3194610.xingtu-map"
)
REAL_DIFFICULT_PACK = Path(
    r"E:\codex\deliveries\星图-结构包更新-2.106.3194610\星图-磷光症-困难-结构包-2.106.3194610.xingtu-map"
)
REAL_RENDERED_ROOT = Path(
    r"E:\codex\deliveries\星图-S1地图资料-2.106.3194610\maps"
)


def _load_pack_filter_and_prior(pack_path: Path):
    zf = zipfile.ZipFile(pack_path)
    idx_bytes = zf.read("data/base/s1-private-assets/s1_entrance_coordinate_index.json")
    idx = json.loads(idx_bytes.decode("utf-8"))
    mode = next(iter(idx["maps"].keys()))
    refs = {}

    def provider(mid: str, floor: str):
        key = (str(mid), str(floor))
        if key not in refs:
            raw = zf.read(f"data/base/references/entries/{mid}-{floor}-shared.npz")
            with np.load(io.BytesIO(raw), allow_pickle=False) as z:
                mask = np.ascontiguousarray(z["shared_mask"])
                meta = json.loads(str(z["metadata"]))
            refs[key] = SimpleNamespace(clean_mask=mask, metadata=meta)
        return refs[key]

    flt = CommonCoordinateFilter(provider, idx, mode=mode, resource_key=f"test:{mode}")
    prior = CoordinatePriorIndex(
        Path("s1_entrance_coordinate_index.json"),
        expected_sha256=None,
        mode=mode,
        resource_key=f"test:{mode}",
        provider=provider,
        read_resource=lambda _p: idx_bytes,
    )
    return zf, flt, prior, mode, sorted(idx["maps"][mode].keys())


def _render_frame(rendered_png: Path, *, scale: float = 0.25, canvas_wh=(1920, 1080)):
    ren = cv2.imdecode(np.fromfile(str(rendered_png), np.uint8), cv2.IMREAD_COLOR)
    assert ren is not None
    h, w = ren.shape[:2]
    cw, ch = canvas_wh
    tx = cw / 2.0 - (w / 2.0) * scale
    ty = ch / 2.0 - (h / 2.0) * scale
    m = np.array([[scale, 0.0, tx], [0.0, scale, ty]], dtype=np.float64)
    frame = cv2.warpAffine(ren, m, (cw, ch), flags=cv2.INTER_LINEAR, borderValue=(15, 15, 15))
    return frame, m


def test_effective_image_to_entrance_xz_uses_floor_plane_offset():
    entry = {
        "imageToEntranceXZ": [[1, 0, -637], [0, -1, 1288], [0, 0, 1]],
        "entranceSourcePlaneXZ": [1177.33, 631.71],
    }
    ref_b2 = SimpleNamespace(
        metadata={
            "sourceGeometry": {
                "imageToMapPlaneXZ": [[1, 0, 120], [0, -1, 1920], [0, 0, 1]],
            }
        }
    )
    m = CommonCoordinateFilter._effective_image_to_entrance_xz(entry, ref_b2)
    assert np.array_equal(m, [[1.0, 0.0, -1057.0], [0.0, -1.0, 1288.0], [0.0, 0.0, 1.0]])

    # Fallback cleanly when ref has no imageToMapPlaneXZ
    m_fallback = CommonCoordinateFilter._effective_image_to_entrance_xz(entry, None)
    assert np.array_equal(m_fallback, [[1.0, 0.0, -637.0], [0.0, -1.0, 1288.0], [0.0, 0.0, 1.0]])


@pytest.mark.skipif(
    not (REAL_NIGHTMARE_PACK.is_file() and REAL_RENDERED_ROOT.is_dir()),
    reason="Real 2.106.3194610 S1 pack not present on this machine",
)
@pytest.mark.parametrize("floor,bdir", [("-2", "B2"), ("-3", "B3")])
def test_real_s1_nightmare_b2_b3_fast_retrieval_and_lock(floor, bdir):
    from nightmare_candidate import visible_map_components
    from single_map_structure import current_geometry, observed_corner_chains

    zf, flt, prior, mode, map_ids = _load_pack_filter_and_prior(REAL_NIGHTMARE_PACK)
    try:
        pool_data = flt._pool(tuple(map_ids), floor, lambda: False)
        assert pool_data is not None
        assert pool_data["commonTemplate"] is not None
        assert len(pool_data["commonTemplate"]["unionVertices"]) >= 50

        # Test representative sample including both original and new abyss maps
        sample_ids = [map_ids[0], map_ids[5], map_ids[15], map_ids[22], map_ids[-1]]
        for mid in sample_ids:
            ren_path = REAL_RENDERED_ROOT / "nightmare" / mid / bdir / "rendered.png"
            frame, true_local_to_client = _render_frame(ren_path, scale=0.25)
            bounds = (0, 0, frame.shape[1], frame.shape[0])
            contexts = []
            for vis in visible_map_components(frame, observation_bounds=bounds):
                ctx = current_geometry(frame, observation_bounds=bounds, visible_override=vis)
                if ctx is not None and len(observed_corner_chains(frame, ctx)) >= 6:
                    contexts.append(ctx)
            assert contexts, f"No valid observation context for {mid} {floor}"

            # Evaluate with scale_hint (matches production foreground->background flow)
            report = flt.evaluate(
                frame, contexts, map_ids, floor, anchor=None, scale_hint=0.25, cancelled=lambda: False
            )
            assert report["coordinateVerified"] is True, f"{mid} {floor} failed: {report.get('reason')}"
            assert mid not in report["contradictedMapIds"], f"True map {mid} wrongly eliminated on {floor}"
            assert report["unknownMapIds"] == [mid], (
                f"Expected unique lock on {mid} {floor}, got {report['unknownMapIds']}"
            )
            assert report["elapsedMs"] < 500.0, f"Too slow on {mid} {floor}: {report['elapsedMs']:.1f}ms"

            # Verify reference_to_client matches ground-truth local->client matrix within 4px
            mat = flt.reference_to_client(report, mid, floor)
            assert mat is not None
            pos_err = float(np.linalg.norm(mat[:2, 2] - true_local_to_client[:, 2]))
            assert pos_err <= 4.0, f"Pose error too large on {mid} {floor}: {pos_err:.2f}px"

            # Verify PrivateRoundPool accepts elimination and locks uniquely
            round_pool = PrivateRoundPool("scope", tuple(map_ids), retain_locked_identity=True)
            assert round_pool.observe(report) == "private-pool-updated"
            assert round_pool.remaining == (mid,)
            assert round_pool.accept_material(mid, coordinate_current=True) is True
            assert round_pool.locked_id == mid

            # Verify cross-floor pose prior from this floor to -1 is also exact
            ack = AcknowledgedPose(
                mode=mode,
                resource_key=f"test:{mode}",
                map_id=mid,
                floor=floor,
                owner_scope="scope",
                frame_id="f1",
                matrix=tuple(map(tuple, mat)),
                material_acknowledged=True,
                current_frame_geometry_verified=True,
            )
            hint = prior.make_hint(ack, target_floor="-1", current_owner_scope="scope")
            assert hint is not None
            hint_m = hint.matrix_for(
                mode=mode, resource_key=f"test:{mode}", map_id=mid, floor="-1", owner_scope="scope"
            )
            assert hint_m is not None
            assert abs(float(hint_m[0, 0]) - 0.25) < 0.01
    finally:
        zf.close()


@pytest.mark.skipif(
    not (REAL_NIGHTMARE_PACK.is_file() and REAL_RENDERED_ROOT.is_dir()),
    reason="Real 2.106.3194610 S1 pack not present on this machine",
)
def test_real_s1_nightmare_b2_negative_unrelated_shape_stays_unresolved():
    from single_map_structure import current_geometry

    zf, flt, _prior, _mode, map_ids = _load_pack_filter_and_prior(REAL_NIGHTMARE_PACK)
    try:
        # Draw a synthetic unrelated multi-room L-corridor (NOT the mine pit)
        frame = np.full((1080, 1920, 3), 15, dtype=np.uint8)
        cv2.rectangle(frame, (400, 300), (700, 420), (110, 120, 135), -1)
        cv2.rectangle(frame, (620, 420), (740, 720), (110, 120, 135), -1)
        cv2.rectangle(frame, (740, 560), (960, 660), (110, 120, 135), -1)
        ctx = current_geometry(frame, observation_bounds=(0, 0, 1920, 1080))
        contexts = [ctx] if ctx is not None else []
        report = flt.evaluate(
            frame, contexts, map_ids, "-2", anchor=None, scale_hint=0.35, cancelled=lambda: False
        )
        assert report["coordinateVerified"] is False
        assert report["contradictedMapIds"] == []
    finally:
        zf.close()
