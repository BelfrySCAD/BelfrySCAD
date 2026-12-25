"""#1270: a measuring click inside a hole finds the hole's centre."""
import types

import numpy as np
import manifold3d as m
import pytest

from belfryscad.engine.mesh_features import MeshTopology, describe, measure
from belfryscad.engine.renderer import SceneRenderer, _project_to_screen

W, H = 800, 600


def _soup(man):
    mesh = man.to_mesh()
    v = np.asarray(mesh.vert_properties)[:, :3]
    t = np.asarray(mesh.tri_verts)
    return v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]


def _drill(x, y, r=3.0, n=32, z=-1.0):
    return m.Manifold.cylinder(20, r, r, n).translate([x, y, z])


def _plate(*cuts):
    out = m.Manifold.cube([60, 40, 5])
    for c in cuts:
        out = out - c
    return out


def _tops(man):
    return sorted((h for h in MeshTopology(*_soup(man)).holes() if h.normal[2] > 0.9),
                  key=lambda h: tuple(h.centre))


# -- finding them ---------------------------------------------------------

def test_a_drilled_plate_has_its_holes_on_both_sides_with_centres_and_diameters():
    man = _plate(_drill(10, 10), _drill(45, 25, r=5, n=48))
    assert len(MeshTopology(*_soup(man)).holes()) == 4
    a, b = _tops(man)
    assert np.allclose(a.centre, [10, 10, 5], atol=1e-5) and a.diameter == pytest.approx(6, abs=1e-4)
    assert np.allclose(b.centre, [45, 25, 5], atol=1e-5) and b.diameter == pytest.approx(10, abs=1e-4)


def test_solid_shapes_have_no_holes():
    for man in (m.Manifold.cube([10, 10, 10]), m.Manifold.sphere(10, 64), m.Manifold.cylinder(5, 3, 3, 40)):
        assert MeshTopology(*_soup(man)).holes() == []
    assert MeshTopology(*(np.zeros((0, 3)),) * 3).holes() == []


def test_a_square_hole_has_a_centre_but_no_diameter():
    h, = _tops(_plate(m.Manifold.cube([8, 8, 20]).translate([20, 10, -1])))
    assert np.allclose(h.centre, [24, 14, 5], atol=1e-5) and h.diameter is None


def test_a_vertex_part_way_along_a_side_moves_neither_centre_nor_diameter():
    # The seam between two halves can leave a vertex in the middle of a facet.
    from belfryscad.engine.mesh_features import _circle_diameter
    a = np.radians(np.arange(6) * 60)
    rim = np.stack([5 * np.cos(a), 5 * np.sin(a), 0 * a], axis=1)
    rim = np.insert(rim, 1, (rim[0] + rim[1]) / 2, axis=0)
    assert _circle_diameter(rim, np.zeros(3)) == pytest.approx(10)


def test_two_holes_touching_at_a_corner_are_two_holes():
    def diamond(x):
        return m.Manifold.cylinder(20, 4, 4, 4).translate([x, 20, -1])
    a, b = _tops(_plate(diamond(20), diamond(28)))
    assert np.allclose(a.centre, [20, 20, 5], atol=1e-4) and np.allclose(b.centre, [28, 20, 5], atol=1e-4)


def test_a_ray_enters_only_from_the_front_and_only_unfilled_holes():
    topo = MeshTopology(*_soup(_plate(_drill(10, 10))))
    down, up = np.array([0, 0, -1.0]), np.array([0, 0, 1.0])
    t, hole = topo.hole_through([11, 9, 50], down)
    assert t == pytest.approx(45) and hole.centre[2] == pytest.approx(5)
    assert topo.hole_through([11, 9, -50], up)[1].centre[2] == pytest.approx(0)
    assert topo.hole_through([30, 9, 50], down) is None                # beside it
    assert topo.hole_through([12.9, 12.9, 50], down) is None           # in its box, outside its rim
    assert topo.hole_through([11, 9, 50], down, t_max=45.0) is None    # flush with an inlay
    # A boss makes the same loop in the plate's top, but its own top comes first.
    boss = m.Manifold.cube([60, 40, 5]) + m.Manifold.cylinder(10, 3, 3, 32).translate([10, 10, 0])
    assert MeshTopology(*_soup(boss)).hole_through([11, 9, 50], down, t_max=40.0) is None


# -- clicking them --------------------------------------------------------

def _renderer(*mans, azimuth=270.0, elevation=89.0, distance=150.0, target=(30, 20, 5)):
    r = SceneRenderer()
    r._buffers = [types.SimpleNamespace(role="normal", cpu_v0=a, cpu_v1=b, cpu_v2=c)
                  for a, b, c in map(_soup, mans)]
    cam = r.camera
    cam.azimuth, cam.elevation, cam.distance = azimuth, elevation, distance
    cam.target = np.array(target, dtype=np.float32)
    return r


def _px(r, p):
    mvp = r.camera.projection_matrix(W / H) @ r.camera.view_matrix()
    return np.array(_project_to_screen(np.asarray(p, float), mvp, W, H))


def test_a_click_anywhere_in_a_through_hole_gives_its_centre_in_every_tool():
    r = _renderer(_plate(_drill(30, 20, r=8)))
    x, y = _px(r, [33.5, 20, 5])               # well off centre, nowhere near the rim
    point, kind = r.snap_at(x, y, W, H)
    assert kind == "hole center" and np.allclose(point, [30, 20, 5], atol=1e-4)
    f, rim = r.feature_at(x, y, W, H)
    assert f.tag == "hole cp" and np.allclose(f.point, [30, 20, 5], atol=1e-4) and len(rim) == 32
    assert describe(f, 1) == "selection 1 point [30, 20, 5] [hole cp] diameter 16"


def test_hole_to_hole_spacing_is_exact():
    r = _renderer(_plate(_drill(10, 10), _drill(50, 30)))
    a, b = (r.feature_at(*_px(r, p), W, H)[0] for p in ([10.4, 10.3, 5], [49.5, 30, 5]))
    assert measure(a, b)[0][0].startswith("distance: 44.7214  (dx 40, dy 20, dz 0)")


def test_the_rims_vertices_and_edges_can_still_be_picked():
    r = _renderer(_plate(_drill(30, 20, r=8, n=8)))
    point, kind = r.snap_at(*(_px(r, [38, 20, 5]) + [-1, 0]), W, H)
    assert kind == "vertex" and np.allclose(point, [38, 20, 5], atol=1e-4)
    a = np.radians(22.5)
    on_edge = np.array([30 + 7.391 * np.cos(a), 20 + 7.391 * np.sin(a), 5])
    assert r.snap_at(*(_px(r, on_edge) + [-3, 1]), W, H)[1] == "edge"


def test_a_hole_smaller_than_the_vertex_snap_is_still_pickable():
    r = _renderer(_plate(_drill(30, 20, r=0.8)))
    centre = _px(r, [30, 20, 5])
    assert np.linalg.norm(_px(r, [30.8, 20, 5]) - centre) < 10      # every vertex is in snapping range
    assert r.snap_at(*centre, W, H)[1] == "hole center"
    assert r.feature_at(*centre, W, H)[0].tag == "hole cp"


def test_at_a_slant_the_centre_is_picked_over_the_wall_and_the_wall_elsewhere():
    r = _renderer(_plate(_drill(30, 20, r=8)), elevation=25.0, distance=80.0)
    o, d = r.camera_ray(*_px(r, [30, 20, 5]), W, H)
    assert r.ray_cast_point(o, d) is not None                      # the wall is behind it
    assert r.snap_at(*_px(r, [30, 20, 5]), W, H)[1] == "hole center"
    assert r.snap_at(*_px(r, [33.5, 20, 5]), W, H)[1] != "hole center"


def test_a_part_seen_through_a_hole_does_not_hide_its_centre():
    r = _renderer(_plate(_drill(30, 20, r=8)), m.Manifold.cube([60, 40, 1]).translate([0, 0, -20]))
    assert r.snap_at(*_px(r, [30.2, 20, 5]), W, H)[1] == "hole center"
    assert r.snap_at(*_px(r, [34, 20, 5]), W, H)[1] == "face"      # the part behind


def test_a_blind_holes_floor_keeps_its_own_centre():
    r = _renderer(_plate(_drill(30, 20, r=8, z=2)))
    f, _ = r.feature_at(*_px(r, [30, 20, 2]), W, H)
    assert f.tag == "face cp" and np.allclose(f.point, [30, 20, 2], atol=1e-4)


def test_empty_space_outside_the_model_still_misses():
    r = _renderer(_plate(_drill(30, 20)))
    assert r.snap_at(5, 5, W, H) is None and r.feature_at(5, 5, W, H) is None
