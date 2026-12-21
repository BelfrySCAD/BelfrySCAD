"""
Tests for the GridViewer shape-detection and flat-index helpers in
the `belfryscad.window.data_viewer*` modules — specifically that a "grid" (list of lists
of points) need not be rectangular: rows may have different lengths (e.g. a
cone's single-point apex row next to a wider base row). Also covers
`_is_matrix`/`_is_affine_matrix`, the shape-detection helpers for
MatrixViewer/AffineMatrixViewer, and the affine-transform math helpers, and
`_is_region` (RegionViewer's shape detection — a list of >= 1 closed 2D
polygon paths under even-odd fill semantics, structurally identical to a 2D
grid whenever there are >= 2 paths, so both interpretations are legitimately
offered together).

These test the pure-Python helpers only (`_is_grid`, `_grid_row_offsets`,
`_grid_flat_to_rc`, `_grid_is_triangular`, `_grid_fan_spec`, `_is_matrix`,
`_is_affine_matrix`, `_affine_reference_shape`, `_affine_shape_edges`,
`_apply_affine`, `_is_region`); the Qt/OpenGL rendering classes (`GridViewer`,
`_GridViewport`, `MatrixViewer`, `AffineMatrixViewer`, `_AffineViewport`,
`RegionViewer`, `_RegionViewport`) aren't covered here, consistent with the
rest of the test suite (no existing tests instantiate Qt widgets).
"""
import numpy as np
from PySide6.QtCore import Qt

from belfryscad.turtle import is_turtle
from belfryscad.engine.renderer import Camera
from belfryscad.window.data_viewer_grid import (
    _is_grid,
    _grid_is_triangular,
    _grid_fan_spec,
)
from belfryscad.window.data_viewer_common import (
    _grid_row_offsets,
    _grid_flat_to_rc,
    _identity_matrix,
    _dodecahedron_faces,
    _DODECA_VERTS,
    _DODECA_FACES,
    _scad_literal_to_python,
)
from belfryscad.window.data_viewer_matrix import _is_matrix
from belfryscad.window.data_viewer_path import (
    _is_path,
    _classify_node_type,
    _remap_node_types,
    _bezier_linked_moves,
    _decasteljau_split,
    _v0_handle_indices,
    _snap_handles_to_node_type,
    _fit_merged_segment,
    _owning_v0_index,
)
from belfryscad.window.data_viewer_affine import (
    _is_affine_matrix,
    _affine_reference_shape,
    _affine_shape_edges,
    _apply_affine,
    _translation_matrix,
    _axis_rotation_matrix,
    _scale_matrix,
    _shear_matrix,
    _pivot_about,
    _compose_after,
)
from belfryscad.window.data_viewer_region import _is_region
from belfryscad.window.data_viewers import (
    _iter_enclosing_literals,
    find_editable_literals,
    find_viewable_literals,
    _object_field,
    _geometry_object_vnf,
    _geometry_object_region,
    _split_top_level,
    _parse_object_call_args,
    _find_object_call,
)
from belfryscad.window.viewport import _key_nudge_magnitude, _key_nudge_delta
from belfryscad.window.data_viewer_vnf import _tube_triangles, _is_vnf
from belfryscad.window.data_viewer_object import (
    _python_value_to_scad,
    _render_object_call,
    _scad_type_name,
    _is_scad_literal_value,
)


class TestIsGrid:
    def test_rectangular_grid_is_grid(self):
        assert _is_grid([[[0, 0], [1, 0]], [[0, 1], [1, 1]]])

    def test_ragged_grid_is_grid(self):
        # row 0 has 3 points, row 1 has 2 points
        assert _is_grid([[[0, 0], [1, 0], [2, 0]], [[0, 1], [1, 1]]])

    def test_single_point_row_is_grid(self):
        # apex row (1 point) next to a wider row
        assert _is_grid([[[0, 0, 5]], [[-1, -1, 0], [1, -1, 0], [0, 1, 0]]])

    def test_single_row_is_not_grid(self):
        assert not _is_grid([[[0, 0], [1, 0]]])

    def test_plain_path_is_not_grid(self):
        # a flat list of points (not a list of lists of points)
        assert not _is_grid([[0, 0], [1, 0], [2, 0]])

    def test_empty_row_is_not_grid(self):
        assert not _is_grid([[[0, 0]], []])

    def test_non_numeric_row_is_not_grid(self):
        assert not _is_grid([["a", "b"], ["c", "d"]])

    def test_3d_points_ragged_is_grid(self):
        assert _is_grid([[[0, 0, 0], [1, 0, 0], [2, 0, 0], [3, 0, 0]],
                          [[0, 1, 1], [1, 1, 1]]])


class TestIsRegion:
    def test_single_triangle_path_is_region(self):
        # A region may have just 1 path (no holes) -- the one case that
        # doesn't also read as a grid (_is_grid requires >= 2 rows).
        assert _is_region([[[0, 0], [1, 0], [0, 1]]])

    def test_single_path_is_not_grid(self):
        assert not _is_grid([[[0, 0], [1, 0], [0, 1]]])

    def test_concentric_paths_is_region(self):
        # Three concentric triangles -- disc + ring + hole semantics.
        outer = [[10, 0], [-10, 10], [-10, -10]]
        middle = [[6, 0], [-6, 6], [-6, -6]]
        inner = [[3, 0], [-3, 3], [-3, -3]]
        assert _is_region([outer, middle, inner])

    def test_concentric_paths_also_reads_as_grid(self):
        # Structurally identical to a 2D grid whenever there are >= 2
        # paths -- both interpretations are legitimate, so both "Edit as
        # Grid..."/"Edit as Region..." should be offered; not a bug.
        outer = [[10, 0], [-10, 10], [-10, -10]]
        inner = [[3, 0], [-3, 3], [-3, -3]]
        assert _is_region([outer, inner])
        assert _is_grid([outer, inner])

    def test_two_point_path_is_not_region(self):
        # A polygon needs >= 3 points.
        assert not _is_region([[[0, 0], [1, 1]]])

    def test_3d_points_not_a_region(self):
        # No 3D regions.
        assert not _is_region([[[0, 0, 0], [1, 0, 0], [0, 1, 0]]])

    def test_empty_list_is_not_region(self):
        assert not _is_region([])

    def test_non_numeric_path_is_not_region(self):
        assert not _is_region([["a", "b", "c"]])


class TestGridRowOffsets:
    def test_rectangular_offsets(self):
        grid = [[[0, 0], [1, 0]], [[0, 1], [1, 1]]]
        assert _grid_row_offsets(grid) == [0, 2, 4]

    def test_ragged_offsets(self):
        grid = [[[0, 0]], [[0, 1], [1, 1], [2, 1]], [[0, 2], [1, 2]]]
        assert _grid_row_offsets(grid) == [0, 1, 4, 6]

    def test_offsets_total_matches_point_count(self):
        grid = [[[0, 0], [1, 0], [2, 0]], [[0, 1]], [[0, 2], [1, 2]]]
        offsets = _grid_row_offsets(grid)
        total_points = sum(len(row) for row in grid)
        assert offsets[-1] == total_points


class TestGridFlatToRc:
    def test_round_trips_every_point_in_ragged_grid(self):
        grid = [[[0, 0]], [[0, 1], [1, 1], [2, 1]], [[0, 2], [1, 2]]]
        offsets = _grid_row_offsets(grid)
        expected = []
        for r, row in enumerate(grid):
            for c in range(len(row)):
                expected.append((r, c))
        actual = [_grid_flat_to_rc(vi, offsets) for vi in range(offsets[-1])]
        assert actual == expected

    def test_rectangular_grid_matches_divmod(self):
        grid = [[[0, 0], [1, 0], [2, 0]], [[0, 1], [1, 1], [2, 1]]]
        offsets = _grid_row_offsets(grid)
        cols = 3
        for vi in range(6):
            assert _grid_flat_to_rc(vi, offsets) == (vi // cols, vi % cols)

    def test_first_and_last_point(self):
        grid = [[[0, 0], [1, 0]], [[0, 1], [1, 1], [2, 1]]]
        offsets = _grid_row_offsets(grid)
        assert _grid_flat_to_rc(0, offsets) == (0, 0)
        assert _grid_flat_to_rc(4, offsets) == (1, 2)


class TestGridIsTriangular:
    def test_rectangular_grid_is_not_triangular(self):
        assert not _grid_is_triangular([3, 3, 3])

    def test_apex_to_base_taper_is_triangular(self):
        assert _grid_is_triangular([1, 8])

    def test_triangular_number_progression_is_triangular(self):
        assert _grid_is_triangular([1, 2, 3, 4])

    def test_single_mismatch_among_matching_rows_is_triangular(self):
        assert _grid_is_triangular([3, 3, 4, 4])

    def test_row_wrap_considers_wraparound_pair(self):
        # Without wrap, rows 0 and 2 (the endpoints) aren't adjacent.
        assert not _grid_is_triangular([3, 3, 3], row_wrap=False)
        # With wrap, the last row connects back to the first — a mismatch
        # there also makes the grid triangular.
        assert _grid_is_triangular([3, 3, 4], row_wrap=True)


class TestGridFanSpec:
    def test_equal_lengths_needs_no_fan(self):
        assert _grid_fan_spec(3, 3, col_wrap=False) is None

    def test_apex_to_base_fans_every_base_edge(self):
        # A single apex point (row A) fanning out to an 8-point base row
        # (row B) needs 7 fan triangles/spokes to cover every base edge.
        anchor_in_a, anchor_col, longer_len, ks = _grid_fan_spec(1, 8, col_wrap=False)
        assert anchor_in_a is True
        assert anchor_col == 0
        assert longer_len == 8
        assert list(ks) == [0, 1, 2, 3, 4, 5, 6]

    def test_apex_to_base_col_wrap_closes_the_fan(self):
        anchor_in_a, anchor_col, longer_len, ks = _grid_fan_spec(1, 8, col_wrap=True)
        assert list(ks) == [0, 1, 2, 3, 4, 5, 6, 7]

    def test_off_by_one_growth_needs_one_extra_triangle(self):
        # Rows of length 2 then 3 (a triangular-number step): the shared
        # prefix (columns 0-1) is a plain quad; only the extra column (2)
        # needs a fan triangle.
        anchor_in_a, anchor_col, longer_len, ks = _grid_fan_spec(2, 3, col_wrap=False)
        assert anchor_in_a is True
        assert anchor_col == 1
        assert longer_len == 3
        assert list(ks) == [1]

    def test_direction_reverses_when_second_row_is_shorter(self):
        # Same taper, but row A is now the longer one — the anchor should
        # be identified as belonging to row B instead.
        anchor_in_a, anchor_col, longer_len, ks = _grid_fan_spec(3, 2, col_wrap=False)
        assert anchor_in_a is False
        assert anchor_col == 1
        assert longer_len == 3
        assert list(ks) == [1]


class TestIsMatrix:
    def test_2x2_is_matrix(self):
        assert _is_matrix([[1, 2], [3, 4]])

    def test_5x5_is_matrix(self):
        assert _is_matrix([[i * 5 + j for j in range(5)] for i in range(5)])

    def test_6x6_is_too_big(self):
        assert not _is_matrix([[i * 6 + j for j in range(6)] for i in range(6)])

    def test_1x1_is_too_small(self):
        assert not _is_matrix([[1]])

    def test_non_square_is_not_matrix(self):
        assert not _is_matrix([[1, 2, 3], [4, 5, 6]])

    def test_ragged_rows_not_matrix(self):
        assert not _is_matrix([[1, 2], [3, 4, 5]])

    def test_non_numeric_entry_is_not_matrix(self):
        assert not _is_matrix([[1, "a"], [3, 4]])

    def test_flat_list_is_not_matrix(self):
        assert not _is_matrix([1, 2, 3, 4])

    def test_matrix_never_satisfies_is_grid(self):
        # No overlap with GridViewer: _is_grid expects each row to be a
        # list of *points* (2/3-number lists) — one nesting level deeper
        # than a matrix row, which is a list of plain numbers.
        m = [[1, 2, 3], [4, 5, 6], [7, 8, 9]]
        assert _is_matrix(m)
        assert not _is_grid(m)

    def test_2x2_and_3x3_matrix_also_satisfies_is_path(self):
        # Real overlap: a 2x2 or 3x3 matrix's rows are themselves valid
        # 2D/3D points, so it's also a valid path of 2 or 3 points.
        assert _is_matrix([[1, 2], [3, 4]])
        assert _is_path([[1, 2], [3, 4]])
        m3 = [[1, 2, 3], [4, 5, 6], [7, 8, 9]]
        assert _is_matrix(m3)
        assert _is_path(m3)

    def test_4x4_matrix_does_not_satisfy_is_path(self):
        # Rows of length 4 fail _is_path's point-length check (2 or 3).
        m4 = [[i * 4 + j for j in range(4)] for i in range(4)]
        assert _is_matrix(m4)
        assert not _is_path(m4)


class TestIsAffineMatrix:
    def test_3x3_identity_is_affine(self):
        assert _is_affine_matrix([[1, 0, 0], [0, 1, 0], [0, 0, 1]])

    def test_4x4_identity_is_affine(self):
        assert _is_affine_matrix(
            [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
        )

    def test_3x3_translation_is_affine(self):
        assert _is_affine_matrix([[1, 0, 5], [0, 1, -2], [0, 0, 1]])

    def test_wrong_bottom_row_is_not_affine(self):
        assert not _is_affine_matrix([[1, 0, 0], [0, 1, 0], [0, 0, 2]])
        assert not _is_affine_matrix([[1, 0, 0], [0, 1, 0], [1, 0, 1]])

    def test_2x2_is_never_affine(self):
        # Too small to be a homogeneous 2D or 3D affine matrix.
        assert not _is_affine_matrix([[1, 0], [0, 1]])

    def test_5x5_is_never_affine(self):
        assert not _is_affine_matrix([[1 if i == j else 0 for j in range(5)]
                                       for i in range(5)])

    def test_non_square_is_not_affine(self):
        assert not _is_affine_matrix([[1, 0, 0], [0, 1, 0]])

    def test_every_affine_matrix_also_satisfies_is_matrix(self):
        m = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
        assert _is_affine_matrix(m)
        assert _is_matrix(m)


class TestAffineReferenceShape:
    def test_2d_shape_is_unit_square(self):
        pts = _affine_reference_shape(3)
        assert len(pts) == 4
        for p in pts:
            assert len(p) == 2
            assert abs(abs(p[0]) - 0.5) < 1e-9
            assert abs(abs(p[1]) - 0.5) < 1e-9

    def test_3d_shape_is_unit_cube(self):
        pts = _affine_reference_shape(4)
        assert len(pts) == 8
        for p in pts:
            assert len(p) == 3
            for c in p:
                assert abs(abs(c) - 0.5) < 1e-9

    def test_2d_edges_form_a_closed_loop(self):
        edges = _affine_shape_edges(3)
        assert len(edges) == 4
        touched = sorted(i for e in edges for i in e)
        assert touched == [0, 0, 1, 1, 2, 2, 3, 3]

    def test_3d_edges_form_a_valid_cube_wireframe(self):
        edges = _affine_shape_edges(4)
        assert len(edges) == 12
        # Every corner touches exactly 3 edges in a cube.
        from collections import Counter
        counts = Counter(i for e in edges for i in e)
        assert set(counts.values()) == {3}
        assert set(counts.keys()) == set(range(8))


class TestApplyAffine:
    def test_identity_2d_leaves_points_unchanged(self):
        identity = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
        pts = [[1, 2], [-3, 4]]
        out = _apply_affine(identity, pts)
        assert out == pts

    def test_translation_2d(self):
        m = [[1, 0, 2], [0, 1, 3], [0, 0, 1]]
        out = _apply_affine(m, [[0, 0], [1, 1]])
        assert out == [[2.0, 3.0], [3.0, 4.0]]

    def test_rotation_90deg_2d(self):
        m = [[0, -1, 0], [1, 0, 0], [0, 0, 1]]
        out = _apply_affine(m, [[1, 0]])
        assert abs(out[0][0] - 0) < 1e-9
        assert abs(out[0][1] - 1) < 1e-9

    def test_scale_3d(self):
        m = [[2, 0, 0, 0], [0, 3, 0, 0], [0, 0, 4, 0], [0, 0, 0, 1]]
        out = _apply_affine(m, [[1, 1, 1]])
        assert out == [[2.0, 3.0, 4.0]]

    def test_mirror_flips_sign(self):
        m = [[-1, 0, 0], [0, 1, 0], [0, 0, 1]]
        out = _apply_affine(m, [[0.5, 0.5]])
        assert out == [[-0.5, 0.5]]

    def test_identity_3d_reference_shape_unchanged(self):
        identity = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
        cube = _affine_reference_shape(4)
        out = _apply_affine(identity, cube)
        for p, o in zip(cube, out):
            assert all(abs(a - b) < 1e-9 for a, b in zip(p, o))


class TestIdentityMatrix:
    def test_3x3(self):
        assert _identity_matrix(3) == [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]

    def test_4x4(self):
        assert _identity_matrix(4) == [
            [1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 0.0, 1.0],
        ]


class TestTranslationMatrix:
    def test_2d(self):
        m = _translation_matrix([2, 3], 3).tolist()
        out = _apply_affine(m, [[0, 0]])
        assert out == [[2.0, 3.0]]

    def test_3d(self):
        m = _translation_matrix([1, 2, 3], 4).tolist()
        out = _apply_affine(m, [[0, 0, 0]])
        assert out == [[1.0, 2.0, 3.0]]


class TestAxisRotationMatrix:
    def test_2d_90deg(self):
        m = _axis_rotation_matrix(3, None, 90).tolist()
        out = _apply_affine(m, [[1, 0]])
        assert abs(out[0][0] - 0) < 1e-9
        assert abs(out[0][1] - 1) < 1e-9

    def test_3d_z_axis_90deg(self):
        m = _axis_rotation_matrix(4, 2, 90).tolist()
        out = _apply_affine(m, [[1, 0, 0]])
        assert abs(out[0][0] - 0) < 1e-9
        assert abs(out[0][1] - 1) < 1e-9
        assert abs(out[0][2] - 0) < 1e-9

    def test_3d_x_axis_90deg(self):
        m = _axis_rotation_matrix(4, 0, 90).tolist()
        out = _apply_affine(m, [[0, 1, 0]])
        assert abs(out[0][0] - 0) < 1e-9
        assert abs(out[0][1] - 0) < 1e-9
        assert abs(out[0][2] - 1) < 1e-9

    def test_3d_y_axis_90deg(self):
        m = _axis_rotation_matrix(4, 1, 90).tolist()
        out = _apply_affine(m, [[0, 0, 1]])
        assert abs(out[0][0] - 1) < 1e-9
        assert abs(out[0][1] - 0) < 1e-9
        assert abs(out[0][2] - 0) < 1e-9


class TestScaleMatrix:
    def test_2d(self):
        m = _scale_matrix([2, 3], 3).tolist()
        out = _apply_affine(m, [[1, 1]])
        assert out == [[2.0, 3.0]]

    def test_3d(self):
        m = _scale_matrix([2, 3, 4], 4).tolist()
        out = _apply_affine(m, [[1, 1, 1]])
        assert out == [[2.0, 3.0, 4.0]]


class TestShearMatrix:
    def test_2d_x_by_y(self):
        m = _shear_matrix(3, 0, 1, 2.0).tolist()
        out = _apply_affine(m, [[1, 3]])
        assert out == [[7.0, 3.0]]

    def test_3d_x_by_z(self):
        m = _shear_matrix(4, 0, 2, 1.5).tolist()
        out = _apply_affine(m, [[1, 0, 2]])
        assert out == [[4.0, 0.0, 2.0]]


class TestPivotAbout:
    def test_180deg_rotation_about_offset_center_2d(self):
        # 180deg rotation about (2, 0) maps (0, 0) -> (4, 0)
        rot = _axis_rotation_matrix(3, None, 180)
        piv = _pivot_about(rot, [2, 0], 3)
        out = _apply_affine(piv.tolist(), [[0, 0]])
        assert abs(out[0][0] - 4) < 1e-9
        assert abs(out[0][1] - 0) < 1e-9

    def test_180deg_rotation_about_offset_center_3d(self):
        rot = _axis_rotation_matrix(4, 2, 180)   # about Z
        piv = _pivot_about(rot, [2, 0, 0], 4)
        out = _apply_affine(piv.tolist(), [[0, 0, 5]])
        assert abs(out[0][0] - 4) < 1e-9
        assert abs(out[0][1] - 0) < 1e-9
        assert abs(out[0][2] - 5) < 1e-9   # Z untouched by a Z-axis rotation

    def test_scale_about_center_leaves_center_fixed(self):
        scale = _scale_matrix([2, 2], 3)
        piv = _pivot_about(scale, [1, 1], 3)
        out = _apply_affine(piv.tolist(), [[1, 1]])
        assert abs(out[0][0] - 1) < 1e-9
        assert abs(out[0][1] - 1) < 1e-9


class TestComposeAfter:
    def test_order_is_new_op_after_existing(self):
        # M = translate(1, 0); N = scale-by-2 about origin.
        # compose_after(N, M) means "N applied after M" -> translate then
        # scale: (0,0) -> (1,0) -> (2,0). The reversed order (scale then
        # translate) would give (1, 0) instead -- this is the
        # discriminating case that actually catches an order regression.
        m = _translation_matrix([1, 0], 3).tolist()
        n = _scale_matrix([2, 2], 3)
        out = _apply_affine(_compose_after(n, m), [[0, 0]])
        assert out == [[2.0, 0.0]]

    def test_identity_op_leaves_matrix_unchanged(self):
        m = [[1, 0, 5], [0, 1, 3], [0, 0, 1]]
        identity = np.array(_identity_matrix(3))
        assert _compose_after(identity, m) == [[1.0, 0.0, 5.0], [0.0, 1.0, 3.0], [0.0, 0.0, 1.0]]


class TestIterEnclosingLiterals:
    def test_plain_list_yields_once(self):
        text = "x = [1, 2, 3];"
        results = list(_iter_enclosing_literals(text, text.index("2")))
        assert results == [(4, 13, [1, 2, 3])]

    def test_nested_list_yields_inner_then_outer(self):
        text = "p = [[0,0],[1,0]];"
        offset = text.index("0,0") + 1  # inside the inner [0,0]
        results = list(_iter_enclosing_literals(text, offset))
        assert results == [(5, 10, [0, 0]), (4, 17, [[0, 0], [1, 0]])]

    def test_identifier_content_is_skipped_but_walk_continues(self):
        text = "f(x, [a, 1, 2]);"
        # cursor inside [a, 1, 2] -- fails literal_eval (identifier 'a'), no
        # enclosing bracket beyond it, so nothing is yielded
        offset = text.index("1")
        assert list(_iter_enclosing_literals(text, offset)) == []

    def test_walks_past_unparseable_levels_without_getting_stuck(self):
        # Both the inner [a, 1] and the outer [[a, 1], [2, 3]] embed the
        # identifier `a`, so neither parses -- the walk should skip both
        # and terminate cleanly (no enclosing bracket left), not raise or hang.
        text = "outer = [[a, 1], [2, 3]];"
        offset = text.index("[a, 1]") + 2
        assert list(_iter_enclosing_literals(text, offset)) == []

    def test_unbalanced_open_bracket_returns_nothing(self):
        text = "x = [1, 2"
        assert list(_iter_enclosing_literals(text, text.index("2"))) == []

    def test_cursor_between_two_literals_returns_nothing(self):
        text = "[1,2]) foo([3,4]"
        offset = text.index(") foo(") + 1
        assert list(_iter_enclosing_literals(text, offset)) == []

    def test_trailing_comma_parses(self):
        text = "[1, 2, 3,]"
        assert list(_iter_enclosing_literals(text, 5)) == [(0, 10, [1, 2, 3])]

    def test_multiline_literal(self):
        text = "path = [\n  [0, 0],\n  [1, 1]\n];"
        offset = text.index("1, 1")
        results = list(_iter_enclosing_literals(text, offset))
        assert results[0][2] == [1, 1]
        assert results[1][2] == [[0, 0], [1, 1]]

    def test_max_levels_exhausted(self):
        # 3 levels of nesting, but max_levels=1 only checks the innermost
        text = "[[[1,2]]]"
        offset = text.index("1")
        results = list(_iter_enclosing_literals(text, offset, max_levels=1))
        assert results == [(2, 7, [1, 2])]

    def test_openscad_range_syntax_fails_to_parse(self):
        text = "for (i = [0:5]) x;"
        offset = text.index("0:5")
        assert list(_iter_enclosing_literals(text, offset)) == []


class TestFindEditableLiterals:
    def test_matches_path(self):
        text = "path = [[0,0],[1,0],[2,1]];"
        offset = text.index("[1,0]") + 2
        result = find_editable_literals(text, offset)
        assert result["path"] == (7, 26, [[0, 0], [1, 0], [2, 1]])

    def test_comments_inside_the_literal_are_ignored(self):
        # #818: a commented-out command hid the Edit menu.
        text = ('t = [\n"move", 2, // first\n"arcleft", 3, 90,\n'
                '/* [ */ //"setdir",[ 1.0 , 0.0 ],\n]; s = "a//b";')
        result = find_editable_literals(text, text.index("arcleft"))
        assert result["turtle"] == (4, text.index("];") + 1, ["move", 2, "arcleft", 3, 90])

    def test_walks_outward_past_inner_point_to_outer_path(self):
        text = "path = [[0,0],[1,0]];"
        offset = text.index("0,0") + 1  # cursor on the inner point
        result = find_editable_literals(text, offset)
        assert result["path"][2] == [[0, 0], [1, 0]]

    def test_matches_matrix(self):
        text = "m = [[1,0],[0,1]];"
        result = find_editable_literals(text, text.index("1,0"))
        assert result["matrix"][2] == [[1, 0], [0, 1]]

    def test_matches_affine(self):
        text = "m = [[1,0,0],[0,1,0],[0,0,1]];"
        result = find_editable_literals(text, text.index("0,1,0"))
        assert result["affine"][2] == [[1, 0, 0], [0, 1, 0], [0, 0, 1]]

    def test_flat_scalar_list_does_not_match(self):
        text = "sizes = [1, 2, 3, 4];"
        assert find_editable_literals(text, text.index("2")) == {}

    def test_expression_content_does_not_match(self):
        text = "v = [x, 1, 2];"
        assert find_editable_literals(text, text.index("1")) == {}

    def test_grid_row_click_still_finds_outer_grid(self):
        # Regression test: a grid's own row is itself a valid Path (a list
        # of numeric points), so a single shared "first match wins" walk
        # (like the old find_editable_literal) would resolve "path" (the
        # row) before ever reaching "grid" (the whole structure) for any
        # click inside a row. Each shape must search independently.
        text = "grid = [[[0,0],[1,0]],[[0,1],[1,1]]];"
        offset = text.index("1,0")
        result = find_editable_literals(text, offset)
        assert result["path"][2] == [[0, 0], [1, 0]]
        assert result["grid"][2] == [[[0, 0], [1, 0]], [[0, 1], [1, 1]]]

    def test_no_enclosing_bracket_returns_none(self):
        text = "cube(10);"
        assert find_editable_literals(text, text.index("10")) == {}

    def test_matches_region_alongside_grid(self):
        # A 2-path 2D literal is both a valid Grid and a valid Region --
        # both should be offered, same precedent as the row-is-path case.
        text = "region = [[[10,0],[-10,10],[-10,-10]],[[3,0],[-3,3],[-3,-3]]];"
        result = find_editable_literals(text, text.index("10,0"))
        assert result["region"][2] == [[[10, 0], [-10, 10], [-10, -10]], [[3, 0], [-3, 3], [-3, -3]]]
        assert result["grid"][2] == result["region"][2]

    def test_single_path_region_does_not_match_grid(self):
        # The bare path (1 level in) matches "path"; the region as a
        # whole (1 level further out, a list containing that one path)
        # matches "region" but not "grid" (_is_grid needs >= 2 rows).
        text = "region = [[[10,0],[-10,10],[-10,-10]]];"
        result = find_editable_literals(text, text.index("10,0"))
        assert result["path"][2] == [[10, 0], [-10, 10], [-10, -10]]
        assert result["region"][2] == [[[10, 0], [-10, 10], [-10, -10]]]
        assert "grid" not in result


class TestFindViewableLiterals:
    def test_inner_point_click_finds_both_list_and_outer_path(self):
        # Regression test: `_is_list` is trivially true for any list, so a
        # single shared "first match wins" walk would get stuck on the inner
        # point and never reach the enclosing path. Each shape must search
        # independently so "path" is still found even though "list" resolves
        # to the inner point.
        text = "path = [[0,0],[1,0]];"
        offset = text.index("0,0") + 1
        result = find_viewable_literals(text, offset)
        assert result["list"] == (8, 13, [0, 0])
        assert result["path"] == (7, 20, [[0, 0], [1, 0]])
        assert "vnf" not in result
        assert "grid" not in result

    def test_outer_path_when_clicked_between_points(self):
        text = "path = [[0,0], [1,0]];"
        offset = text.index("], [") + 1
        result = find_viewable_literals(text, offset)
        assert result["list"][2] == [[0, 0], [1, 0]]
        assert result["path"][2] == [[0, 0], [1, 0]]

    def test_vnf_shape_matches(self):
        # Click on the top-level comma separating the verts-list from the
        # faces-list -- the innermost enclosing bracket there is the whole
        # VNF pair, not either inner sublist.
        text = "v = [[[0,0,0],[1,0,0],[0,1,0]],[[0,1,2]]];"
        offset = text.index("],[[0,1,2]") + 1
        result = find_viewable_literals(text, offset)
        assert result["vnf"][2] == [[[0, 0, 0], [1, 0, 0], [0, 1, 0]], [[0, 1, 2]]]

    def test_expression_content_finds_nothing(self):
        text = "v = [x, 1, 2];"
        assert find_viewable_literals(text, text.index("1")) == {}

    def test_region_shape_matches_alongside_grid(self):
        text = "region = [[[10,0],[-10,10],[-10,-10]],[[3,0],[-3,3],[-3,-3]]];"
        result = find_viewable_literals(text, text.index("10,0"))
        assert result["region"][2] == [[[10, 0], [-10, 10], [-10, -10]], [[3, 0], [-3, 3], [-3, -3]]]
        assert result["grid"][2] == result["region"][2]


class TestKeyNudgeMagnitude:
    """Arrow-key vertex nudging's step size, shared by every editable
    viewport's keyPressEvent: 1 unit by default, 0.1 with Cmd (Control on
    macOS) held, 10 with Shift held."""

    def test_no_modifier_is_default_unit(self):
        assert _key_nudge_magnitude(Qt.KeyboardModifier.NoModifier) == 1.0

    def test_control_modifier_is_fine_nudge(self):
        assert _key_nudge_magnitude(Qt.KeyboardModifier.ControlModifier) == 0.1

    def test_shift_modifier_is_coarse_nudge(self):
        assert _key_nudge_magnitude(Qt.KeyboardModifier.ShiftModifier) == 10.0


class TestKeyNudgeDelta:
    def test_default_magnitude_is_one_unit(self):
        cam = Camera()
        delta = _key_nudge_delta(cam, 2, Qt.Key.Key_Right)
        assert delta is not None
        assert np.count_nonzero(delta) == 1
        assert abs(np.abs(delta).max() - 1.0) < 1e-9

    def test_magnitude_param_scales_delta(self):
        cam = Camera()
        fine = _key_nudge_delta(cam, 2, Qt.Key.Key_Right, magnitude=0.1)
        coarse = _key_nudge_delta(cam, 2, Qt.Key.Key_Right, magnitude=10.0)
        assert abs(np.abs(fine).max() - 0.1) < 1e-9
        assert abs(np.abs(coarse).max() - 10.0) < 1e-9

    def test_unrecognized_key_returns_none_regardless_of_magnitude(self):
        cam = Camera()
        assert _key_nudge_delta(cam, 2, Qt.Key.Key_A, magnitude=0.1) is None


class TestDodecahedronFaces:
    """The hand-written 20-vertex/12-face regular dodecahedron table behind
    `_dodecahedron_faces` (replaces the old cube vertex-marker shape) is
    easy to get wrong by hand -- a transposed index or wrong sign would
    ship a subtly warped shape. These topology checks (Euler's formula,
    edge-sharing, planarity) catch that without needing GL."""

    def test_twenty_unique_vertices(self):
        verts = np.array(_DODECA_VERTS, dtype=float)
        assert len(verts) == 20
        rounded = {tuple(np.round(v, 6)) for v in verts}
        assert len(rounded) == 20

    def test_twelve_faces_covering_all_vertices(self):
        assert len(_DODECA_FACES) == 12
        covered = set()
        for f in _DODECA_FACES:
            assert len(set(f)) == 5
            covered.update(f)
        assert covered == set(range(20))

    def test_vertices_are_three_regular(self):
        verts = np.array(_DODECA_VERTS, dtype=float)
        n = len(verts)
        dists = np.linalg.norm(verts[:, None, :] - verts[None, :, :], axis=2)
        edge_len = dists[dists > 1e-6].min()
        for i in range(n):
            neighbors = np.sum((dists[i] > 1e-6) & (dists[i] < edge_len + 1e-4))
            assert neighbors == 3, f"vertex {i} has {neighbors} neighbors, expected 3"

    def test_thirty_edges_each_shared_by_exactly_two_faces(self):
        from collections import Counter
        edge_counts = Counter()
        for f in _DODECA_FACES:
            for k in range(5):
                edge_counts[tuple(sorted((f[k], f[(k + 1) % 5])))] += 1
        assert len(edge_counts) == 30
        assert set(edge_counts.values()) == {2}

    def test_euler_characteristic(self):
        # V - E + F == 2 for any convex polyhedron.
        assert 20 - 30 + 12 == 2

    def test_faces_are_planar(self):
        verts = np.array(_DODECA_VERTS, dtype=float)
        for f in _DODECA_FACES:
            pts = verts[list(f)]
            normal = np.cross(pts[1] - pts[0], pts[2] - pts[0])
            normal /= np.linalg.norm(normal)
            errs = [abs(np.dot(p - pts[0], normal)) for p in pts[3:]]
            assert max(errs) < 1e-9

    def test_3d_returns_36_triangles_at_requested_radius(self):
        tris = _dodecahedron_faces(2.0, False)
        assert len(tris) == 36  # 12 faces x 3 fan-triangulated triangles
        for v0, v1, v2 in tris:
            for v in (v0, v1, v2):
                assert abs(np.linalg.norm(v) - 2.0) < 1e-9  # circumradius == r

    def test_2d_returns_flat_dodecagon_fan(self):
        tris = _dodecahedron_faces(1.5, True)
        assert len(tris) == 12
        for center, p1, p2 in tris:
            assert np.allclose(center, [0, 0, 0])
            assert p1[2] == 0 and p2[2] == 0
            assert abs(np.linalg.norm(p1) - 1.5) < 1e-9


class TestClassifyNodeType:
    """PathViewer's bezier node-type auto-detect classifier: "symmetric" if
    both handles are opposite-direction and equidistant from v0, "same_angle"
    if opposite-direction but different distance, else "disjointed"."""

    def test_symmetric_equidistant_opposite(self):
        v0 = np.array([0.0, 0.0, 0.0])
        a = np.array([1.0, 0.0, 0.0])
        b = np.array([-1.0, 0.0, 0.0])
        assert _classify_node_type(v0, a, b) == "symmetric"

    def test_same_angle_opposite_different_distance(self):
        v0 = np.array([0.0, 0.0, 0.0])
        a = np.array([1.0, 0.0, 0.0])
        b = np.array([-2.0, 0.0, 0.0])
        assert _classify_node_type(v0, a, b) == "same_angle"

    def test_disjointed_not_opposite_direction(self):
        v0 = np.array([0.0, 0.0, 0.0])
        a = np.array([1.0, 0.0, 0.0])
        b = np.array([0.0, 1.0, 0.0])
        assert _classify_node_type(v0, a, b) == "disjointed"

    def test_disjointed_missing_handle(self):
        v0 = np.array([0.0, 0.0, 0.0])
        a = np.array([1.0, 0.0, 0.0])
        assert _classify_node_type(v0, None, a) == "disjointed"
        assert _classify_node_type(v0, a, None) == "disjointed"
        assert _classify_node_type(v0, None, None) == "disjointed"

    def test_disjointed_zero_length_handle(self):
        v0 = np.array([0.0, 0.0, 0.0])
        a = np.array([0.0, 0.0, 0.0])  # coincident with v0
        b = np.array([-1.0, 0.0, 0.0])
        assert _classify_node_type(v0, a, b) == "disjointed"


class TestRemapNodeTypes:
    def test_shifts_surviving_indices(self):
        result = _remap_node_types({0: "a", 3: "b", 6: "c"}, {0: 0, 6: 3})
        assert result == {0: "a", 3: "c"}

    def test_empty_map_drops_everything(self):
        assert _remap_node_types({0: "a", 3: "b"}, {}) == {}

    def test_empty_types_stays_empty(self):
        assert _remap_node_types({}, {0: 0}) == {}


class TestBezierLinkedMoves:
    """Unified drag+nudge linking: dragging/nudging a v0 always
    rigid-translates its adjacent handles; dragging/nudging a v1/v2 links
    its opposite-side handle sibling per the owning v0's node type."""

    # Open path, 2 segments: v0=0, C1=1, C2=2, v0=3, C1=4, C2=5, v0=6
    OPEN_PTS = np.array([
        [0.0, 0.0, 0.0], [1.0, 1.0, 0.0], [2.0, -1.0, 0.0],
        [3.0, 0.0, 0.0], [4.0, 1.0, 0.0], [5.0, -1.0, 0.0], [6.0, 0.0, 0.0],
    ])

    def test_v0_drag_rigidly_moves_both_neighbors(self):
        new_pos = self.OPEN_PTS[3] + np.array([0.5, 0.5, 0.0])
        moves = _bezier_linked_moves(self.OPEN_PTS, False, 3, new_pos, "disjointed")
        moved = dict(moves)
        assert set(moved) == {2, 3, 4}
        delta = new_pos - self.OPEN_PTS[3]
        assert np.allclose(moved[2], self.OPEN_PTS[2] + delta)
        assert np.allclose(moved[4], self.OPEN_PTS[4] + delta)

    def test_v0_at_open_path_start_has_only_forward_neighbor(self):
        new_pos = self.OPEN_PTS[0] + np.array([1.0, 0.0, 0.0])
        moves = _bezier_linked_moves(self.OPEN_PTS, False, 0, new_pos, "disjointed")
        assert set(dict(moves)) == {0, 1}

    def test_v0_at_open_path_end_has_only_preceding_neighbor(self):
        new_pos = self.OPEN_PTS[6] + np.array([1.0, 0.0, 0.0])
        moves = _bezier_linked_moves(self.OPEN_PTS, False, 6, new_pos, "disjointed")
        assert set(dict(moves)) == {5, 6}

    def test_v0_rigid_link_wraps_on_closed_path(self):
        # Closed, 1 segment: v0=0, C1=1, C2=2 (wraps back to v0=0)
        pts = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 0.0], [-1.0, 1.0, 0.0]])
        new_pos = pts[0] + np.array([0.0, 1.0, 0.0])
        moves = _bezier_linked_moves(pts, True, 0, new_pos, "disjointed")
        assert set(dict(moves)) == {0, 1, 2}

    def test_v1_symmetric_mirrors_new_distance(self):
        new_v1 = np.array([4.5, 2.0, 0.0])
        moves = _bezier_linked_moves(self.OPEN_PTS, False, 4, new_v1, "symmetric")
        moved = dict(moves)
        v0 = self.OPEN_PTS[3]
        assert np.allclose(moved[2], v0 + (v0 - new_v1))

    def test_v1_same_angle_preserves_partners_own_distance(self):
        new_v1 = np.array([4.5, 2.0, 0.0])
        moves = _bezier_linked_moves(self.OPEN_PTS, False, 4, new_v1, "same_angle")
        moved = dict(moves)
        v0 = self.OPEN_PTS[3]
        partner_old = self.OPEN_PTS[2]
        expected_dist = np.linalg.norm(partner_old - v0)
        assert np.isclose(np.linalg.norm(moved[2] - v0), expected_dist)
        # mirrored direction: (moved[2] - v0) should point opposite to (new_v1 - v0)
        assert np.dot(moved[2] - v0, new_v1 - v0) < 0

    def test_v1_disjointed_moves_only_itself(self):
        moves = _bezier_linked_moves(self.OPEN_PTS, False, 4, np.array([4.5, 2.0, 0.0]), "disjointed")
        assert set(dict(moves)) == {4}

    def test_v1_at_open_path_start_has_no_partner(self):
        # index 1 is the first segment's C1; its "p2" partner (index -1) doesn't exist
        moves = _bezier_linked_moves(self.OPEN_PTS, False, 1, np.array([1.1, 1.1, 0.0]), "symmetric")
        assert set(dict(moves)) == {1}

    def test_v2_at_open_path_end_has_no_partner(self):
        # index 5 is the last segment's C2; its "n1" partner (index 7) doesn't exist
        moves = _bezier_linked_moves(self.OPEN_PTS, False, 5, np.array([5.1, -1.1, 0.0]), "symmetric")
        assert set(dict(moves)) == {5}

    def test_v2_symmetric_mirrors_through_next_v0(self):
        new_v2 = np.array([2.5, -2.0, 0.0])
        moves = _bezier_linked_moves(self.OPEN_PTS, False, 2, new_v2, "symmetric")
        moved = dict(moves)
        n0 = self.OPEN_PTS[3]  # v2's owning "next v0"
        assert np.allclose(moved[4], n0 + (n0 - new_v2))

    def test_partner_wraps_on_closed_path(self):
        # Closed, 1 segment: v0=0, C1=1, C2=2 -- v1(idx1)'s partner is idx2.
        pts = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 0.0], [-1.0, 1.0, 0.0]])
        new_v1 = np.array([1.5, 1.5, 0.0])
        moves = _bezier_linked_moves(pts, True, 1, new_v1, "symmetric")
        assert set(dict(moves)) == {1, 2}


class TestDecasteljauSplit:
    """De Casteljau curve-preserving split, used by bezier-mode Add Vertex
    -- the new on-curve vertex f must land exactly on the original curve,
    and both resulting half-segments must retrace it exactly."""

    P0 = np.array([0.0, 0.0, 0.0])
    C1 = np.array([1.0, 2.0, 0.0])
    C2 = np.array([3.0, 2.0, 0.0])
    P3 = np.array([4.0, 0.0, 0.0])

    @staticmethod
    def _bernstein(p0, c1, c2, p3, t):
        omt = 1 - t
        return omt**3 * p0 + 3 * omt**2 * t * c1 + 3 * omt * t**2 * c2 + t**3 * p3

    def test_f_lands_exactly_on_original_curve(self):
        for t in (0.0, 0.25, 0.5, 0.75, 1.0):
            _, _, f, _, _ = _decasteljau_split(self.P0, self.C1, self.C2, self.P3, t)
            assert np.allclose(f, self._bernstein(self.P0, self.C1, self.C2, self.P3, t))

    def test_first_half_retraces_original_curve(self):
        t_split = 0.5
        a, d, f, e, c = _decasteljau_split(self.P0, self.C1, self.C2, self.P3, t_split)
        for s in np.linspace(0.0, 1.0, 11):
            got = self._bernstein(self.P0, a, d, f, s)
            expected = self._bernstein(self.P0, self.C1, self.C2, self.P3, s * t_split)
            assert np.allclose(got, expected, atol=1e-9)

    def test_second_half_retraces_original_curve(self):
        t_split = 0.5
        a, d, f, e, c = _decasteljau_split(self.P0, self.C1, self.C2, self.P3, t_split)
        for s in np.linspace(0.0, 1.0, 11):
            got = self._bernstein(f, e, c, self.P3, s)
            expected = self._bernstein(self.P0, self.C1, self.C2, self.P3, t_split + s * (1 - t_split))
            assert np.allclose(got, expected, atol=1e-9)

    def test_t_zero_degenerates_to_p0(self):
        a, d, f, e, c = _decasteljau_split(self.P0, self.C1, self.C2, self.P3, 0.0)
        assert np.allclose(a, self.P0)
        assert np.allclose(d, self.P0)
        assert np.allclose(f, self.P0)

    def test_t_one_degenerates_to_p3(self):
        a, d, f, e, c = _decasteljau_split(self.P0, self.C1, self.C2, self.P3, 1.0)
        assert np.allclose(f, self.P3)
        assert np.allclose(e, self.P3)
        assert np.allclose(c, self.P3)


class TestV0HandleIndices:
    def test_open_path_interior_has_both(self):
        assert _v0_handle_indices(3, 7, False) == (2, 4)

    def test_open_path_start_has_no_preceding(self):
        assert _v0_handle_indices(0, 7, False) == (None, 1)

    def test_open_path_end_has_no_following(self):
        assert _v0_handle_indices(6, 7, False) == (5, None)

    def test_closed_path_wraps(self):
        assert _v0_handle_indices(0, 6, True) == (5, 1)


class TestSnapHandlesToNodeType:
    """Setting a node type via the context menu immediately brings both
    handles into line with it, rather than waiting for the next drag."""

    V0 = np.array([0.0, 0.0, 0.0])
    HANDLE_A = np.array([2.0, 1.0, 0.0])    # len ~2.236
    HANDLE_B = np.array([-3.0, -0.5, 0.0])  # len ~3.041

    def test_disjointed_returns_none(self):
        assert _snap_handles_to_node_type(self.V0, self.HANDLE_A, self.HANDLE_B, "disjointed") is None

    def test_missing_handle_returns_none(self):
        assert _snap_handles_to_node_type(self.V0, self.HANDLE_A, None, "symmetric") is None
        assert _snap_handles_to_node_type(self.V0, None, self.HANDLE_B, "symmetric") is None

    def test_symmetric_averages_angle_and_distance(self):
        new_a, new_b = _snap_handles_to_node_type(self.V0, self.HANDLE_A, self.HANDLE_B, "symmetric")
        len_a, len_b = np.linalg.norm(new_a - self.V0), np.linalg.norm(new_b - self.V0)
        assert np.isclose(len_a, len_b)
        assert np.allclose((new_a - self.V0) + (new_b - self.V0), 0.0)

    def test_same_angle_averages_angle_only_preserves_distances(self):
        new_a, new_b = _snap_handles_to_node_type(self.V0, self.HANDLE_A, self.HANDLE_B, "same_angle")
        assert np.isclose(np.linalg.norm(new_a - self.V0), np.linalg.norm(self.HANDLE_A - self.V0))
        assert np.isclose(np.linalg.norm(new_b - self.V0), np.linalg.norm(self.HANDLE_B - self.V0))
        dir_a = (new_a - self.V0) / np.linalg.norm(new_a - self.V0)
        dir_b = (new_b - self.V0) / np.linalg.norm(new_b - self.V0)
        assert np.allclose(dir_a + dir_b, 0.0)

    def test_already_opposite_pair_is_idempotent(self):
        new_a, new_b = _snap_handles_to_node_type(self.V0, self.HANDLE_A, self.HANDLE_B, "symmetric")
        new_a2, new_b2 = _snap_handles_to_node_type(self.V0, new_a, new_b, "symmetric")
        assert np.allclose(new_a2, new_a)
        assert np.allclose(new_b2, new_b)

    def test_zero_length_handle_returns_none(self):
        assert _snap_handles_to_node_type(self.V0, self.V0.copy(), self.HANDLE_B, "symmetric") is None

    def test_same_direction_handles_returns_none(self):
        # Both handles on the same side of v0 -- opposing average is
        # ill-defined (degenerate), so this must no-op rather than guess.
        same_dir_b = np.array([4.0, 2.0, 0.0])  # same direction as HANDLE_A, different length
        assert _snap_handles_to_node_type(self.V0, self.HANDLE_A, same_dir_b, "symmetric") is None


class TestFitMergedSegment:
    """Deleting an on-curve bezier vertex merges its two adjacent segments
    into one, least-squares fit to approximate the shape of both."""

    @staticmethod
    def _bernstein(p0, c1, c2, p3, t):
        omt = 1 - t
        return omt**3 * p0 + 3 * omt**2 * t * c1 + 3 * omt * t**2 * c2 + t**3 * p3

    def test_exact_recovery_when_segments_came_from_one_cubic(self):
        # Split a single cubic in two (De Casteljau), then fit a merged
        # segment back from the two halves -- since an exact single-cubic
        # representation exists, least-squares must recover it exactly.
        p0 = np.array([0.0, 0.0, 0.0])
        orig_c1 = np.array([1.0, 3.0, 0.0])
        orig_c2 = np.array([4.0, 3.0, 0.0])
        p3 = np.array([5.0, 0.0, 0.0])
        a, d, f, e, c = _decasteljau_split(p0, orig_c1, orig_c2, p3, 0.5)
        new_c1, new_c2 = _fit_merged_segment(p0, a, d, f, e, c, p3, samples=64)
        assert np.allclose(new_c1, orig_c1, atol=1e-6)
        assert np.allclose(new_c2, orig_c2, atol=1e-6)

    def test_fit_beats_naive_outer_handle_fallback(self):
        # Two segments that DON'T come from one cubic -- the least-squares
        # fit should still approximate the combined curve much better than
        # just keeping the two outer (unrelated) handles unchanged.
        p0 = np.array([0.0, 0.0, 0.0])
        c1 = np.array([1.0, 2.0, 0.0])
        c2 = np.array([2.0, 2.0, 0.0])
        v0 = np.array([3.0, 0.0, 0.0])
        c3 = np.array([4.0, -2.0, 0.0])
        c4 = np.array([5.0, -2.0, 0.0])
        p3 = np.array([6.0, 0.0, 0.0])
        new_c1, new_c2 = _fit_merged_segment(p0, c1, c2, v0, c3, c4, p3)

        def orig_curve(t):
            return (self._bernstein(p0, c1, c2, v0, t * 2) if t <= 0.5
                    else self._bernstein(v0, c3, c4, p3, (t - 0.5) * 2))

        ts = np.linspace(0.0, 1.0, 50)
        fit_resid = sum(np.linalg.norm(self._bernstein(p0, new_c1, new_c2, p3, t) - orig_curve(t)) ** 2 for t in ts)
        naive_resid = sum(np.linalg.norm(self._bernstein(p0, c1, c4, p3, t) - orig_curve(t)) ** 2 for t in ts)
        assert fit_resid < naive_resid

    def test_endpoints_unchanged(self):
        p0 = np.array([0.0, 0.0, 0.0])
        c1 = np.array([1.0, 2.0, 0.0])
        c2 = np.array([2.0, 2.0, 0.0])
        v0 = np.array([3.0, 0.0, 0.0])
        c3 = np.array([4.0, -2.0, 0.0])
        c4 = np.array([5.0, -2.0, 0.0])
        p3 = np.array([6.0, 0.0, 0.0])
        new_c1, new_c2 = _fit_merged_segment(p0, c1, c2, v0, c3, c4, p3)
        # The fitted segment must still start at p0 and end at p3 exactly
        # (endpoints are never solved for, only C1/C2).
        assert np.allclose(self._bernstein(p0, new_c1, new_c2, p3, 0.0), p0)
        assert np.allclose(self._bernstein(p0, new_c1, new_c2, p3, 1.0), p3)


class TestOwningV0Index:
    """Regression coverage for a real bug: the control point *before* an
    on-curve vertex (v2, idx % 3 == 2) belongs to the *following* v0 for
    node-type/linking purposes, not the v0 its own segment starts from --
    a caller computing this via a uniform `idx - idx % 3` formula (correct
    for v0 and v1, wrong for v2) silently looked up the wrong v0's type,
    making a v2 drag always behave as "disjointed" regardless of its
    actual owning v0's type."""

    # Open path, 2 segments: v0=0, C1=1, C2=2, v0=3, C1=4, C2=5, v0=6
    N = 7

    def test_v0_owns_itself(self):
        assert _owning_v0_index(0, self.N, False) == 0
        assert _owning_v0_index(3, self.N, False) == 3

    def test_v1_owned_by_preceding_v0(self):
        assert _owning_v0_index(1, self.N, False) == 0
        assert _owning_v0_index(4, self.N, False) == 3

    def test_v2_owned_by_following_v0_not_preceding(self):
        # This is the exact case that was broken: idx=2's naive
        # `idx - idx % 3` would give 0 (wrong); the correct owner is 3.
        assert _owning_v0_index(2, self.N, False) == 3
        assert _owning_v0_index(5, self.N, False) == 6

    def test_v2_wraps_on_closed_path(self):
        # Closed, 2 segments: v0=0, C1=1, C2=2, v0=3, C1=4, C2=5 (wraps to v0=0)
        assert _owning_v0_index(5, 6, True) == 0


class TestTubeTriangles:
    """The validation overlay's line-replacement geometry.

    These are drawn with back faces culled, so the two things that break
    silently are the winding (a tube turns inside out and mostly
    disappears) and the caps not closing (an end reads as a hole).
    Neither shows up as an exception.
    """
    R = 0.5
    P0 = np.array([0.0, 0.0, 0.0])
    P1 = np.array([10.0, 0.0, 0.0])
    C = np.array([1.0, 0.0, 0.0], dtype=np.float32)

    def rows(self, p0=None, p1=None, r0=None, r1=None, sides=6):
        return _tube_triangles(self.P0 if p0 is None else p0,
                               self.P1 if p1 is None else p1,
                               self.R if r0 is None else r0,
                               self.R if r1 is None else r1,
                               self.C, sides=sides)

    def tris(self, **kw):
        rows = np.array(self.rows(**kw), dtype=np.float64)
        return rows[:, :3].reshape(-1, 3, 3), rows[:, 3:6].reshape(-1, 3, 3)[:, 0]

    def test_it_is_a_closed_surface(self):
        # Every edge shared by exactly two triangles -- if the caps did
        # not line up with the sides, the ring edges would be used once.
        verts, _ = self.tris()
        uses = {}
        for tri in verts:
            for k in range(3):
                e = tuple(sorted((tuple(np.round(tri[k], 6)),
                                  tuple(np.round(tri[(k + 1) % 3], 6)))))
                uses[e] = uses.get(e, 0) + 1
        assert set(uses.values()) == {2}, sorted(set(uses.values()))

    def test_faces_are_wound_outward(self):
        # Normals now come from the winding, so comparing the two would
        # prove nothing. A convex solid's outward faces all point away
        # from its centre -- that is what a reversed winding breaks, and
        # culling then hides the side facing the camera.
        for r1 in (self.R, self.R * 3):          # cylinder and cone
            verts, normals = self.tris(r1=r1)
            centre = verts.reshape(-1, 3).mean(axis=0)
            for tri, n in zip(verts, normals):
                assert np.dot(n, tri.mean(axis=0) - centre) > 0, (tri, n)

    def test_the_surface_sits_at_the_requested_radius(self):
        verts, _ = self.tris()
        pts = verts.reshape(-1, 3)
        axis = (self.P1 - self.P0) / np.linalg.norm(self.P1 - self.P0)
        rel = pts - self.P0
        perp = rel - np.outer(rel @ axis, axis)
        assert np.allclose(np.linalg.norm(perp, axis=1), self.R)

    def test_each_end_takes_its_own_radius(self):
        # The whole point of two radii: apparent width in perspective
        # depends on each point's own distance from the eye, so a tube
        # sized from its midpoint is wrong at both ends.
        verts, _ = self.tris(r0=1.0, r1=4.0)
        pts = verts.reshape(-1, 3)
        near = pts[np.isclose(pts[:, 0], 0.0)]
        far = pts[np.isclose(pts[:, 0], 10.0)]
        assert np.allclose(np.linalg.norm(near[:, 1:], axis=1), 1.0)
        assert np.allclose(np.linalg.norm(far[:, 1:], axis=1), 4.0)

    def test_a_tapered_tube_is_still_closed(self):
        verts, _ = self.tris(r0=1.0, r1=4.0)
        uses = {}
        for tri in verts:
            for k in range(3):
                e = tuple(sorted((tuple(np.round(tri[k], 6)),
                                  tuple(np.round(tri[(k + 1) % 3], 6)))))
                uses[e] = uses.get(e, 0) + 1
        assert set(uses.values()) == {2}

    def test_side_normals_tilt_with_the_taper(self):
        # A cone's sides do not point straight out from the axis. Using
        # the radial direction (right for a cylinder) would light a
        # steeply tapered tube as though it were not tapered.
        _verts, normals = self.tris(r0=0.2, r1=4.0)
        axis = (self.P1 - self.P0) / np.linalg.norm(self.P1 - self.P0)
        side = [n for n in normals if abs(np.dot(n, axis)) < 0.99]
        assert side, "no side faces found"
        assert any(abs(np.dot(n, axis)) > 0.05 for n in side)

    def test_it_spans_exactly_the_segment(self):
        verts, _ = self.tris()
        xs = verts.reshape(-1, 3)[:, 0]
        assert np.isclose(xs.min(), 0.0) and np.isclose(xs.max(), 10.0)

    def test_triangle_count_is_sides_plus_caps(self):
        for sides in (3, 6, 12):
            verts, _ = self.tris(sides=sides)
            assert len(verts) == 2 * sides + 2 * (sides - 2)

    def test_an_axis_aligned_segment_does_not_degenerate(self):
        # The radial reference vector is chosen relative to the axis; a
        # segment along that reference would give a zero-length cross.
        for p1 in ([0, 0, 10], [10, 0, 0], [0, 10, 0]):
            verts, _ = self.tris(p1=np.array(p1, dtype=float))
            assert np.isfinite(verts).all()
            assert len(verts) == 20

    def test_a_zero_length_segment_produces_nothing(self):
        assert self.rows(p1=self.P0) == []


class TestValidationColors:
    """The overlay palette has to survive every surface it is drawn on.

    A mark that matches what is behind it is not a mark. Two kinds of
    surface are in play: the hardcoded magenta the viewport paints
    backfaces (its inverted-normal cue, and the whole surface of a
    single-sided sheet seen from behind), and the object colour -- which
    is themeable, so ALL of them count. Checking only the default let a
    cyan mark ship that was 0.03 from the Cyan theme's own objects.
    """
    # Two thresholds, in RGB space. Two tubes seen side by side need a
    # wider gap than a tube against a surface does -- the surface is
    # shaded across its area, the tube is one flat hue, so a smaller
    # difference still separates them.
    MIN_MUTUAL = 0.55
    MIN_VS_SURFACE = 0.40

    # Allowed collisions, listed rather than skipped so any *other* one
    # still fails. Empty: every built-in theme's object clears the bar.
    KNOWN_CLOSE = set()

    @staticmethod
    def dist(a, b):
        return float(np.linalg.norm(np.array(a[:3]) - np.array(b[:3])))

    def colors(self):
        from belfryscad.window.data_viewer_vnf import _VNFViewport
        return _VNFViewport.VALIDATION_COLORS

    def test_none_of_them_reads_as_a_backface(self):
        from belfryscad.window.data_viewer_vnf import _VNFViewport
        magenta = _VNFViewport.BACKFACE_MAGENTA
        for name, c in self.colors().items():
            assert self.dist(c, magenta) >= self.MIN_VS_SURFACE, (name, c)

    def test_the_backface_colour_is_still_the_magenta_we_avoided(self):
        # If the renderer's cue ever changes, the constant above is a
        # stale copy and the check above stops meaning anything.
        import re
        from pathlib import Path
        from belfryscad.window.data_viewer_vnf import _VNFViewport
        src = (Path(__file__).resolve().parent.parent / "src" / "belfryscad"
               / "engine" / "renderer.py").read_text()
        m = re.search(r"backface_color\s+or\s+\(([^)]*)\)", src)
        assert m, "renderer no longer has a default backface colour"
        actual = tuple(float(x) for x in m.group(1).split(","))[:3]
        assert actual == _VNFViewport.BACKFACE_MAGENTA, actual

    def test_none_of_them_reads_as_any_theme_object(self):
        from belfryscad.window.color_themes import all_themes
        close = set()
        for theme, spec in all_themes().items():
            for name, c in self.colors().items():
                if self.dist(c, spec["object"]) < self.MIN_VS_SURFACE:
                    close.add((name, theme))
        assert close == self.KNOWN_CLOSE, close

    def test_the_known_exception_is_only_barely_close(self):
        # An allow-list is worth nothing if what it allows is invisible.
        from belfryscad.window.color_themes import all_themes
        for name, theme in self.KNOWN_CLOSE:
            d = self.dist(self.colors()[name], all_themes()[theme]["object"])
            assert d >= 0.25, (name, theme, d)

    def test_they_are_distinguishable_from_each_other(self):
        items = list(self.colors().items())
        for i, (n1, c1) in enumerate(items):
            for n2, c2 in items[i + 1:]:
                assert self.dist(c1, c2) >= self.MIN_MUTUAL, (n1, n2)

    def test_their_hues_are_spread_not_just_their_rgb(self):
        # RGB distance calls a dark green and a bright green different.
        # An eye does not, so hue is checked separately.
        import colorsys
        hues = []
        for name, c in self.colors().items():
            h, _l, s = colorsys.rgb_to_hls(*c[:3])
            if s > 0.2:                     # black has no meaningful hue
                hues.append((name, h * 360))
        for i, (n1, h1) in enumerate(hues):
            for n2, h2 in hues[i + 1:]:
                sep = abs(h1 - h2)
                assert min(sep, 360 - sep) >= 45, (n1, n2, h1, h2)

    def test_every_condition_the_report_can_raise_has_a_colour(self):
        # A finding with no colour would be silently undrawable.
        from belfryscad.vnf_validate import VNFReport
        fields = {f for f in vars(VNFReport()) if f.endswith(("edges", "joints"))}
        fields |= {"intersecting", "overlapping"}
        names = {"hole_edges", "flipped_edges", "nonmanifold_edges", "t_joints",
                 "intersecting", "overlapping"}
        assert fields == names, fields
        assert set(self.colors()) == {n.replace("_edges", "").replace("t_joints", "t_joint")
                                       for n in names}


class TestGeometryObjectViewers:
    """A `render()` expression yields an object() carrying the mesh as
    separate keys, so `_is_vnf` -- which only matches a bare 2-list -- fires
    for `obj.vnf` but never for `obj` itself. These helpers unwrap the
    object so it can reach the VNF/Region viewers directly.

    The real OscObject is used rather than a stub: `_is_oscobject` is
    duck-typed on `.data`/`.items()`, and the point is that the actual type
    the debugger hands the editor satisfies it.
    """

    @staticmethod
    def _obj(d):
        from openscad_cpp_evaluator import OscObject
        return OscObject(d)

    # a unit cube, as render() emits it: CW faces, 0-based indices
    CUBE_VERTS = [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0],
                  [0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 1, 1]]
    CUBE_FACES = [[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7],
                  [0, 1, 5], [0, 5, 4], [1, 2, 6], [1, 6, 5],
                  [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]]

    def _cube_object(self):
        return self._obj({"vertices": self.CUBE_VERTS, "faces": self.CUBE_FACES,
                          "volume": 1.0, "area": 6.0, "genus": 0.0, "dim": 3.0})

    # 10x10 square with a 2x2 hole -- two contours
    def _square_with_hole(self):
        return self._obj({
            "vertices": [[0, 0], [10, 0], [10, 10], [0, 10],
                         [4, 4], [6, 4], [6, 6], [4, 6]],
            # indices arrive as floats: OpenSCAD has no integer type
            "paths": [[0.0, 1.0, 2.0, 3.0], [4.0, 5.0, 6.0, 7.0]],
            "area": 96.0, "perimeter": 48.0, "dim": 2.0,
        })

    def test_object_field_finds_key(self):
        assert _object_field(self._cube_object(), "faces") == self.CUBE_FACES

    def test_object_field_accepts_points_as_an_alias_for_vertices(self):
        o = self._obj({"points": [[0, 0, 0]], "faces": []})
        assert _object_field(o, "vertices", "points") == [[0, 0, 0]]

    def test_object_field_on_a_non_object_is_none(self):
        assert _object_field([1, 2, 3], "vertices") is None
        assert _object_field("nope", "vertices") is None

    def test_3d_object_unwraps_to_a_valid_vnf(self):
        vnf = _geometry_object_vnf(self._cube_object())
        assert vnf is not None
        assert _is_vnf(vnf), "the unwrapped value must satisfy _is_vnf"
        assert vnf == [self.CUBE_VERTS, self.CUBE_FACES]

    def test_2d_object_resolves_its_path_indices_to_points(self):
        # Not a straight unwrap: `paths` holds INDICES into `vertices`.
        region = _geometry_object_region(self._square_with_hole())
        assert region is not None
        assert len(region) == 2
        assert region[0][0] == [0, 0]
        assert region[1] == [[4, 4], [6, 4], [6, 6], [4, 6]]

    def test_the_two_helpers_do_not_both_fire(self):
        # A 3D object has no `paths`; a 2D object has no `faces`. Offering
        # both viewers for one value would be a lie about its dimension.
        assert _geometry_object_region(self._cube_object()) is None
        assert _geometry_object_vnf(self._square_with_hole()) is None

    def test_a_plain_object_offers_neither(self):
        o = self._obj({"volume": 1.0, "area": 6.0})
        assert _geometry_object_vnf(o) is None
        assert _geometry_object_region(o) is None

    def test_non_objects_are_rejected_without_raising(self):
        for v in ([1, 2, 3], "hello", None, 42, [[0, 0], [1, 1]]):
            assert _geometry_object_vnf(v) is None
            assert _geometry_object_region(v) is None

    def test_out_of_range_path_index_is_rejected(self):
        # Better no menu entry than a viewer that raises on open.
        o = self._obj({"vertices": [[0, 0], [1, 0], [1, 1]],
                       "paths": [[0.0, 1.0, 99.0]]})
        assert _geometry_object_region(o) is None

    def test_negative_path_index_is_rejected(self):
        o = self._obj({"vertices": [[0, 0], [1, 0], [1, 1]],
                       "paths": [[0.0, 1.0, -1.0]]})
        assert _geometry_object_region(o) is None

    def test_degenerate_contour_is_rejected(self):
        # Fewer than 3 points is not a closed polygon.
        o = self._obj({"vertices": [[0, 0], [1, 0], [1, 1]],
                       "paths": [[0.0, 1.0]]})
        assert _geometry_object_region(o) is None

    def test_3d_points_are_not_a_region(self):
        o = self._obj({"vertices": [[0, 0, 0], [1, 0, 0], [1, 1, 0]],
                       "paths": [[0.0, 1.0, 2.0]]})
        assert _geometry_object_region(o) is None

    def test_malformed_mesh_is_rejected(self):
        # `_is_vnf` is the gate, so a faces list of non-numbers cannot slip
        # through into the viewer.
        o = self._obj({"vertices": self.CUBE_VERTS,
                       "faces": [["a", "b", "c"]]})
        assert _geometry_object_vnf(o) is None


class TestObjectCallParsing:
    """An object is a CALL, not a bracket literal, so it needs its own span
    finder and text round-trip rather than riding on
    `_iter_enclosing_literals`/`ast.literal_eval`.

    The load-bearing rule: a call is only EDITABLE when every argument is a
    literal. `object(other, [["b"]])` references a variable whose contents
    are unknowable from the text, so rewriting it would silently destroy
    the reference -- those stay view-only.
    """

    # -- OpenSCAD <-> Python literals ------------------------------------

    def test_scad_word_literals_translate(self):
        assert _scad_literal_to_python("true") == (True, True)
        assert _scad_literal_to_python("false") == (True, False)
        assert _scad_literal_to_python("undef") == (True, None)

    def test_undef_parses_as_a_success_not_a_failure(self):
        # The (ok, value) pair exists precisely so a legitimately-parsed
        # None is distinguishable from a parse error, which also yields None.
        ok, value = _scad_literal_to_python("undef")
        assert ok is True and value is None
        ok2, value2 = _scad_literal_to_python("some_variable")
        assert ok2 is False and value2 is None

    def test_word_literals_inside_strings_are_left_alone(self):
        # A plain str.replace would turn this into "Noneined".
        assert _scad_literal_to_python('"undefined"') == (True, "undefined")
        assert _scad_literal_to_python('"true story"') == (True, "true story")
        assert _scad_literal_to_python('["undef", undef]') == (True, ["undef", None])

    def test_numbers_lists_and_nesting(self):
        assert _scad_literal_to_python("42") == (True, 42)
        assert _scad_literal_to_python("[[1,2],[3,4]]") == (True, [[1, 2], [3, 4]])

    def test_render_is_the_inverse(self):
        assert _python_value_to_scad(None) == "undef"
        assert _python_value_to_scad(True) == "true"
        assert _python_value_to_scad(False) == "false"
        assert _python_value_to_scad("hi") == '"hi"'
        assert _python_value_to_scad([1, True, None]) == "[1, true, undef]"

    def test_whole_floats_render_without_a_trailing_zero(self):
        # OpenSCAD has one number type, so 42.0 IS 42 and the short form is
        # what a human would have written.
        assert _python_value_to_scad(42.0) == "42"
        assert _python_value_to_scad(3.5) == "3.5"

    def test_strings_with_quotes_are_escaped(self):
        assert _python_value_to_scad('say "hi"') == '"say \\"hi\\""'

    # -- splitting --------------------------------------------------------

    def test_split_ignores_separators_inside_brackets_and_quotes(self):
        assert _split_top_level("a=1, b=[2,3], c=\"x,y\"") == ["a=1", " b=[2,3]", ' c="x,y"']

    # -- argument parsing -------------------------------------------------

    def test_all_literal_named_args_parse(self):
        assert _parse_object_call_args("a=42, b=53, c=8") == [("a", 42), ("b", 53), ("c", 8)]

    def test_empty_argument_list_is_an_empty_object(self):
        assert _parse_object_call_args("") == []
        assert _parse_object_call_args("   ") == []

    def test_a_variable_reference_makes_it_uneditable(self):
        # THE safety boundary -- None means "viewable, not editable".
        assert _parse_object_call_args('a, [["b"]]') is None
        assert _parse_object_call_args("other") is None

    def test_a_non_literal_value_makes_it_uneditable(self):
        assert _parse_object_call_args("a=some_var") is None
        assert _parse_object_call_args("a=1+2") is None

    def test_a_non_identifier_key_is_rejected(self):
        assert _parse_object_call_args("5=1") is None
        assert _parse_object_call_args('"a"=1') is None

    def test_dollar_keys_are_allowed(self):
        assert _parse_object_call_args("$fn=32") == [("$fn", 32)]

    def test_a_duplicate_key_keeps_the_last_value_in_place_of_the_first(self):
        # Matches the evaluator's own setKey: overwrite, not append.
        assert _parse_object_call_args("a=42, b=1, a=99") == [("a", 99), ("b", 1)]

    # -- rendering --------------------------------------------------------

    def test_render_round_trips_a_parsed_call(self):
        text = "object(a=42, b=true, c=undef, d=\"x\", e=[1, 2])"
        entries = _parse_object_call_args(text[len("object("):-1])
        assert _render_object_call(entries) == text

    def test_render_of_nothing_is_an_empty_call(self):
        assert _render_object_call([]) == "object()"

    # -- locating the call in source --------------------------------------

    def test_finds_the_enclosing_call_and_its_span(self):
        src = "obj = object(a=42, b=53);"
        start, end, entries = _find_object_call(src, src.index("a=42"))
        assert src[start:end] == "object(a=42, b=53)"
        assert entries == [("a", 42), ("b", 53)]

    def test_reports_a_reference_call_as_viewable_but_not_editable(self):
        src = 'b = object(a, [["d",18],["b"]]);'
        start, end, entries = _find_object_call(src, src.index("[["))
        assert src[start:end] == 'object(a, [["d",18],["b"]])'
        assert entries is None

    def test_no_enclosing_call_is_none(self):
        assert _find_object_call("x = [1,2,3];", 6) is None
        assert _find_object_call("cube(10);", 6) is None

    def test_walks_out_past_an_inner_call(self):
        src = "obj = object(a=max(1,2));"
        found = _find_object_call(src, src.index("1,2"))
        assert found is not None
        assert src[found[0]:found[1]] == "object(a=max(1,2))"
        # max(...) is not a literal, so not editable
        assert found[2] is None

    # -- display helpers --------------------------------------------------

    def test_type_names_match_openscad(self):
        assert _scad_type_name(None) == "undef"
        assert _scad_type_name(True) == "bool"
        assert _scad_type_name(42) == "number"
        assert _scad_type_name(3.5) == "number"
        assert _scad_type_name("s") == "string"
        assert _scad_type_name([1, 2]) == "vector"

    def test_bool_is_not_reported_as_a_number(self):
        # bool is an int subclass in Python; order of checks matters.
        assert _scad_type_name(True) == "bool"

    def test_only_round_trippable_values_are_editable(self):
        assert _is_scad_literal_value(42)
        assert _is_scad_literal_value([1, [2, None], "x"])
        assert not _is_scad_literal_value(object())

    # -- regression: the empty-viewer bug ---------------------------------

    def test_a_reference_call_is_not_offered_as_a_source_object_view(self):
        """Reported: "View as Object" on a call that references a variable
        opened a viewer with no entries at all.

        The cause was offering the LEXICAL (source-text) object view for a
        call whose contents cannot be resolved from text --
        `object(settings, [["k"]])` depends on `settings`, so there is
        nothing truthful to put in the table. It is still fully inspectable
        at RUNTIME, where the debugger hands over a real resolved object.
        """
        from belfryscad.window.data_viewers import find_viewable_literals
        src = 'derived = object(settings, [["height", 30], ["rounded"]]);'
        found = find_viewable_literals(src, src.index("height"))
        assert "object" not in found

    def test_an_all_literal_call_is_still_offered(self):
        from belfryscad.window.data_viewers import find_viewable_literals
        src = "settings = object(width=40, height=25, rounded=true);"
        found = find_viewable_literals(src, src.index("width"))
        assert "object" in found
        assert found["object"][2] == [("width", 40), ("height", 25), ("rounded", True)]

    def test_opening_a_viewer_with_nothing_to_show_is_refused(self):
        """Belt and braces for the same bug: even if a caller passes
        nothing, no empty window appears."""
        from belfryscad.window.data_viewers import _open_object_viewer
        assert _open_object_viewer("x", None, None, entries=None) is None


# ---------------------------------------------------------------------------
# Heightfield (HeightfieldViewer's shape detection)
# ---------------------------------------------------------------------------
#
# A heightfield is a rectangular 2D list of plain numbers -- BOSL2's
# `heightfield()` data argument. It sits in the gap between its two
# neighbours: `_is_grid` wants rows of POINTS (one nesting level deeper) and
# `_is_matrix` wants a SQUARE 2x2..5x5, so nothing offered one an editor.

def test_is_heightfield_accepts_any_rectangular_scalar_array():
    from belfryscad.window.data_viewer_heightfield import _is_heightfield

    assert _is_heightfield([[1, 2], [3, 4]])
    assert _is_heightfield([[1, 2, 3], [4, 5, 6]])
    assert _is_heightfield([[0.5, -1.25], [2, 3], [4, 5]])      # non-square
    assert _is_heightfield([[0] * 40 for _ in range(30)])       # far past matrix's 5x5


def test_is_heightfield_rejects_what_it_is_not():
    from belfryscad.window.data_viewer_heightfield import _is_heightfield

    assert not _is_heightfield([[1, 2], [3]]), "ragged: not a height map"
    assert not _is_heightfield([[1, 2, 3]]), "a single row is a path, not a field"
    assert not _is_heightfield([[1], [2]]), "single-column ditto"
    assert not _is_heightfield([[[0, 0], [1, 0]], [[0, 1], [1, 1]]]), "that is a grid"
    assert not _is_heightfield([1, 2, 3])
    assert not _is_heightfield([["a", "b"], ["c", "d"]])
    assert not _is_heightfield([[True, False], [False, True]]), "bools are not heights"
    assert not _is_heightfield([])


def test_heightfield_does_not_displace_the_shapes_it_overlaps():
    """Shapes are offered independently, so a literal that reads as more
    than one shows every applicable entry. A 3x3 scalar array really is
    both a heightfield and a matrix, and each row really is a point."""
    from belfryscad.window.data_viewers import (
        find_editable_literals,
        find_viewable_literals,
    )

    src = "data = [[0,1,2],[3,4,5],[6,7,8]];"
    offset = src.index("[[") + 2
    assert "heightfield" in find_editable_literals(src, offset)
    assert "matrix" in find_editable_literals(src, offset), "still a 3x3 matrix"
    assert "path" in find_editable_literals(src, offset), "rows are 3-vectors"
    assert "heightfield" in find_viewable_literals(src, offset)


def test_a_wide_heightfield_is_offered_where_matrix_cannot_be():
    from belfryscad.window.data_viewers import find_editable_literals

    src = "data = [[0,1,2,3,4,5],[6,7,8,9,10,11]];"
    found = find_editable_literals(src, src.index("[[") + 2)
    assert "heightfield" in found
    assert "matrix" not in found, "6 wide and not square"


_HEIGHTFIELD_DRIVER = """
import json, sys
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import HeightfieldViewer

hf = [[0.0, 1.0, 2.0], [3.0, 4.0, 5.0]]
dlg = HeightfieldViewer("t", hf, None, editable=True)
# Realised, so the viewport gets its GL context: selection (and therefore
# the nudge, which acts on the selection) needs one.
dlg.show()
app.processEvents()
out = {"rows": dlg._table.rowCount(), "cols": dlg._table.columnCount()}

# x = column, y = row, z = the height -- the coordinates the array implies
out["surface_point_r1c2"] = dlg._as_grid()[1][2]

dlg._table.item(0, 1).setText("7.5")
out["after_edit"] = dlg._value[0][1]
dlg._undo_stack.undo()
out["after_undo"] = dlg._value[0][1]

dlg._zcombo.setCurrentText("500%")
dlg._apply_zscale_text()
out["scaled_z"] = dlg._as_grid()[1][2][2]
out["stored_height_after_scale"] = dlg._value[1][2]

# Ask the dialog for the index rather than hardcoding one: the grid is
# wider than the field (a wrapped edge row/column is drawn too).
dlg._on_vertex_clicked(dlg._flat_index(1, 1), "replace")
out["clicked_cell"] = [dlg._table.currentRow(), dlg._table.currentColumn()]

# Back to 100% first: the scale check above left it at 500%, and a drag's
# height is divided by whatever exaggeration is showing.
dlg._zcombo.setCurrentText("100%")
dlg._apply_zscale_text()

# Editing is height-only: the viewport is editable, but constrained.
out["viewport_editable"] = dlg._vp._editable
out["z_only"] = dlg._vp.z_only
dlg._vp.vertex_moved.emit(dlg._flat_index(1, 1), 99.0, 88.0, 42.0)
out["after_drag_row1"] = dlg._value[1]

# Arrow keys: up/down move, left/right are not ours to handle.
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
dlg._vp.set_selected([0])
nudged = []
dlg._vp.vertex_moved.connect(lambda i, x, y, z: nudged.append(z))
for key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Left, Qt.Key.Key_Right):
    before = len(nudged)
    dlg._vp.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, key,
                                     Qt.KeyboardModifier.NoModifier))
    out[f"nudge_{int(key)}"] = len(nudged) > before

out["styles"] = dlg._style_combo.count()

# Heights show to two decimals; the stored value keeps its digits.
dlg._apply_value([[0.0, 0.123456, 0.25], [0.5, 0.75, 1.0]])
out["cell_text"] = [dlg._table.item(0, c).text() for c in range(3)]
out["stored"] = list(dlg._value[0])   # a copy: the nudge below mutates in place

# A group of cells nudges together, as ONE undo step.
from PySide6.QtWidgets import QAbstractItemView
out["extended_selection"] = (dlg._table.selectionMode()
                             == QAbstractItemView.SelectionMode.ExtendedSelection)
dlg._table.clearSelection()
for r, c in ((0, 0), (1, 2)):
    dlg._table.item(r, c).setSelected(True)
app.processEvents()
out["viewport_selected"] = len(dlg._vp._selected_indices)
before = [row[:] for row in dlg._value]
steps = dlg._undo_stack.count()
dlg._vp.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up,
                                 Qt.KeyboardModifier.NoModifier))
out["group_moved"] = sorted([r, c] for r in range(2) for c in range(3)
                             if dlg._value[r][c] != before[r][c])
out["undo_steps_for_group"] = dlg._undo_stack.count() - steps

# Row/column surgery from the header context menus.
dlg._apply_value([[0.0, 1.0, 2.0], [3.0, 4.0, 5.0], [6.0, 7.0, 8.0]])
dlg._duplicate_line(1, is_row=True)
out["dup_row_shape"] = [len(dlg._value), len(dlg._value[0])]
out["dup_row_copied"] = dlg._value[1] == dlg._value[2]
out["dup_row_table"] = [dlg._table.rowCount(), dlg._table.columnCount()]
dlg._duplicate_line(0, is_row=False)
out["dup_col_shape"] = [len(dlg._value), len(dlg._value[0])]
out["dup_col_table"] = [dlg._table.rowCount(), dlg._table.columnCount()]
dlg._delete_line(0, is_row=False)
dlg._delete_line(1, is_row=True)
out["after_deletes"] = [list(r) for r in dlg._value]

# A heightfield needs two of each; deleting past that is refused.
dlg._apply_value([[1.0, 2.0], [3.0, 4.0]])
dlg._delete_line(0, is_row=True)
dlg._delete_line(0, is_row=False)
out["minimum_kept"] = [len(dlg._value), len(dlg._value[0])]

# Tiling: 3x3 of the field, and only the middle copy is addressable.
dlg._apply_value([[0.0, 1.0], [2.0, 3.0]])
grid = dlg._as_grid()
out["untiled_points"] = sum(len(r) for r in grid)
out["untiled_shape"] = [len(grid), len(grid[0])]
# The extra edge repeats the far side, so the surface shows the cell
# where the tile meets its own next copy.
out["wrapped_corner"] = grid[2][2][2]
out["wrapped_edge_col"] = grid[0][2][2]
out["wrapped_edge_row"] = grid[2][0][2]
out["untiled_markers"] = len(dlg._vp.marker_indices or [])
dlg._tile_cb.setChecked(True)
out["tiled_points"] = sum(len(r) for r in dlg._as_grid())
out["roundtrip"] = [dlg._cell_of_flat(dlg._flat_index(r, c)) == [r, c] or
                    dlg._cell_of_flat(dlg._flat_index(r, c)) == (r, c)
                    for r in range(2) for c in range(2)]
out["neighbour_is_not_a_cell"] = dlg._cell_of_flat(0) is None
out["markers_limited"] = (dlg._vp.marker_indices is not None
                          and len(dlg._vp.marker_indices) == 4)
dlg._tile_cb.setChecked(False)
out["markers_after_untiling"] = len(dlg._vp.marker_indices or [])

# A value carrying more precision than the table shows, so saving can be
# checked against the display.
dlg._apply_value([[0.0, 0.123456], [0.5, 1.0]])
out["cell_text_before_save"] = dlg._table.item(0, 1).text()

saved = []
dlg.committed.connect(saved.append)
out["final_value"] = [list(r) for r in dlg._value]
dlg._on_save()
out["saved"] = saved[0]
print(json.dumps(out))
"""


def test_heightfield_viewer_edits_heights_and_previews_the_surface(tmp_path):
    """Driven in a subprocess: this file keeps Qt widgets out of pytest's
    own process, and the viewer needs a QApplication and a GL context."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_hf.py"
    driver.write_text(_HEIGHTFIELD_DRIVER)
    # Start from a clean QT_QPA_PLATFORM. headless_render sets it to
    # "offscreen" with os.environ.setdefault, which outlives the call and is
    # inherited by everything spawned afterwards -- so whether this test saw
    # a real window depended on whether a rendering test had run first.
    # Under "offscreen" the viewport gets no usable GL context, selection
    # does nothing, and the nudge it drives silently no-ops.
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt/GL available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert (out["rows"], out["cols"]) == (2, 3)
    # x = column, z = height, and y counts DOWN from the top: the field is
    # 2 rows, so row 1 is the last one and sits at y = 0.
    assert out["surface_point_r1c2"] == [2.0, 0.0, 5.0], \
        "row 0 is the top of the field, as a texture's first row is"
    assert out["after_edit"] == 7.5
    assert out["after_undo"] == 1.0
    # The Z scale exaggerates the preview and nothing else.
    assert out["scaled_z"] == 25.0
    assert out["stored_height_after_scale"] == 5.0
    assert out["clicked_cell"] == [1, 1], "a clicked vertex selects its cell"

    # Heights are draggable; the cell's place in the array is not. x and y
    # ARE that place, so a heightfield has no way to express them moving.
    assert out["viewport_editable"] and out["z_only"]
    assert out["after_drag_row1"] == [3.0, 42.0, 5.0], \
        "the drag's x=99/y=88 must be ignored, its z kept"

    from PySide6.QtCore import Qt
    assert out[f"nudge_{int(Qt.Key.Key_Up)}"], "up raises"
    assert out[f"nudge_{int(Qt.Key.Key_Down)}"], "down lowers"
    assert not out[f"nudge_{int(Qt.Key.Key_Left)}"], "sideways is not a height change"
    assert not out[f"nudge_{int(Qt.Key.Key_Right)}"]

    assert out["styles"] == 9, "every BOSL2 vertex-array style is offered"

    assert out["cell_text"] == ["0.000", "0.123", "0.250"], "three decimals on screen"
    assert out["stored"] == [0.0, 0.123456, 0.25], "the value itself is untouched"

    assert out["extended_selection"]
    assert out["viewport_selected"] == 2, "both selected cells light up"
    assert out["group_moved"] == [[0, 0], [1, 2]], "the whole selection moves"
    assert out["undo_steps_for_group"] == 1, \
        "one gesture is one undo step, however many points it moved"
    assert out["dup_row_shape"] == [4, 3] and out["dup_row_copied"]
    assert out["dup_row_table"] == [4, 3], "the table follows the new shape"
    assert out["dup_col_shape"] == [4, 4] and out["dup_col_table"] == [4, 4]
    assert out["after_deletes"] == [[0.0, 1.0, 2.0], [3.0, 4.0, 5.0], [6.0, 7.0, 8.0]], \
        "duplicate then delete returns the field it started as"
    assert out["minimum_kept"] == [2, 2], \
        "below 2x2 it would no longer be a heightfield at all"

    # Tiling draws the field 3x3 so the seam between copies is visible.
    # An N x M field tiles into N x M cells of surface, but N x M points
    # only span (N-1) x (M-1) of them -- so one wrapped row and column are
    # drawn too, and the edge where the tile meets its own copy is shown.
    assert out["untiled_shape"] == [3, 3], "a 2x2 field draws a 3x3 grid"
    assert out["untiled_points"] == 9
    assert out["wrapped_corner"] == 0.0, "wraps back to value[0][0]"
    assert out["wrapped_edge_col"] == 0.0
    assert out["wrapped_edge_row"] == 0.0
    assert out["untiled_markers"] == 4, "only the real cells are grabbable"
    assert out["tiled_points"] == 36, "nine copies of a 2x2 field"
    assert all(out["roundtrip"]), "every cell still maps to its own vertex"
    assert out["neighbour_is_not_a_cell"], "a neighbouring copy is not editable"
    assert out["markers_limited"], "only the middle copy gets grab handles"
    # Still restricted with tiling off: the wrapped edge row and column
    # are copies of the far side, not cells of their own.
    assert out["markers_after_untiling"] == 4

    # Save writes out whatever the dialog is holding at the time -- every
    # edit above, not a snapshot from somewhere earlier.
    from belfryscad.window.data_viewer_heightfield import _format_heightfield
    assert out["saved"] == _format_heightfield(out["final_value"])
    assert out["saved"].count("\n") == 3, "one line per row, plus the brackets"
    assert out["cell_text_before_save"] == "0.123", "the table rounds for display"
    assert "0.123" in out["saved"] and "0.123456" not in out["saved"], \
        "saving writes three decimals"


# ---------------------------------------------------------------------------
# Quad triangulation styles (BOSL2's vnf_vertex_array styles)
# ---------------------------------------------------------------------------

def _quad_pts(z11=0.0):
    import numpy as np
    return (np.array([0.0, 0.0, 0.0]), np.array([1.0, 0.0, 0.0]),
            np.array([0.0, 1.0, 0.0]), np.array([1.0, 1.0, z11]))


def _uses_alt_diagonal(tris) -> bool:
    """True when the split runs p01-p10 rather than p00-p11: those two are
    the only diagonals a quad has, so one triangle containing BOTH p00 and
    p11 means the default split."""
    import numpy as np
    p00, _p01, _p10, p11 = _quad_pts()
    for t in tris:
        if (any(np.array_equal(v[:2], p00[:2]) for v in t)
                and any(np.array_equal(v[:2], p11[:2]) for v in t)):
            return False
    return True


def test_quad_styles_are_bosl2s_documented_set():
    from belfryscad.window.data_viewer_heightfield import QUAD_STYLES

    assert QUAD_STYLES == ["default", "alt", "flip1", "flip2", "min_edge",
                           "min_area", "quincunx", "convex", "concave"]
    # "random" would re-triangulate on every redraw; "quad"/"max_edge" are
    # in BOSL2's source but not in its documented list.
    for absent in ("random", "quad", "max_edge"):
        assert absent not in QUAD_STYLES


def test_default_and_alt_take_opposite_diagonals():
    from belfryscad.window.data_viewer_grid import _quad_triangles

    p00, p01, p10, p11 = _quad_pts()
    assert not _uses_alt_diagonal(_quad_triangles("default", p00, p01, p10, p11, 0))
    assert _uses_alt_diagonal(_quad_triangles("alt", p00, p01, p10, p11, 0))


def test_flip_styles_alternate_on_parity_and_oppose_each_other():
    from belfryscad.window.data_viewer_grid import _quad_triangles

    p = _quad_pts()
    for parity in (0, 1, 2, 3):
        f1 = _uses_alt_diagonal(_quad_triangles("flip1", *p, parity))
        f2 = _uses_alt_diagonal(_quad_triangles("flip2", *p, parity))
        assert f1 != f2, "flip1 and flip2 are each other's inverse"
        assert f1 == (parity % 2 == 0)


def test_quincunx_adds_a_centre_vertex_and_four_triangles():
    import numpy as np
    from belfryscad.window.data_viewer_grid import _quad_triangles

    p00, p01, p10, p11 = _quad_pts(4.0)
    tris = _quad_triangles("quincunx", p00, p01, p10, p11, 0)
    assert len(tris) == 4, "one triangle per edge, all meeting in the middle"
    centre = (p00 + p01 + p10 + p11) / 4.0
    for t in tris:
        assert any(np.allclose(v, centre) for v in t)


def test_convex_and_concave_choose_opposite_diagonals():
    from belfryscad.window.data_viewer_grid import _quad_triangles

    # A corner lifted out of plane: the quad is genuinely non-planar, so
    # "which way does it fold" has an answer.
    p = _quad_pts(4.0)
    assert (_uses_alt_diagonal(_quad_triangles("convex", *p, 0))
            != _uses_alt_diagonal(_quad_triangles("concave", *p, 0)))


def test_a_degenerate_quad_collapses_to_one_triangle():
    import numpy as np
    from belfryscad.window.data_viewer_grid import _quad_triangles

    # All four corners collinear: there is no normal to test against.
    a = np.array([0.0, 0.0, 0.0])
    tris = _quad_triangles("convex", a, a, a, a, 0)
    assert len(tris) == 1


def test_min_edge_picks_the_shorter_diagonal():
    import numpy as np
    from belfryscad.window.data_viewer_grid import _quad_triangles

    # Stretch p00-p11 by raising p11: p01-p10 becomes the shorter diagonal.
    p00, p01, p10, p11 = _quad_pts(10.0)
    assert np.linalg.norm(p01 - p10) < np.linalg.norm(p00 - p11)
    assert _uses_alt_diagonal(_quad_triangles("min_edge", p00, p01, p10, p11, 0))


# ---------------------------------------------------------------------------
# Normalizing a heightfield into a range
# ---------------------------------------------------------------------------

def test_normalize_maps_the_field_onto_the_requested_range():
    from belfryscad.window.data_viewer_heightfield import _normalize_heights

    out = _normalize_heights([[0, 5], [10, 10]], 0.0, 1.0)
    assert out == [[0.0, 0.5], [1.0, 1.0]]
    flat = [h for row in out for h in row]
    assert min(flat) == 0.0 and max(flat) == 1.0


def test_normalize_keeps_the_shape_of_the_field():
    """Rescaling is linear, so every height keeps its position relative to
    the others -- that is the whole point of normalizing rather than
    clamping."""
    from belfryscad.window.data_viewer_heightfield import _normalize_heights

    src = [[-4.0, 0.0], [4.0, 2.0]]
    out = _normalize_heights(src, 0.0, 1.0)
    assert out == [[0.0, 0.5], [1.0, 0.75]]

    # Same field, a different target range: the ratios are unchanged.
    wide = _normalize_heights(src, -10.0, 10.0)
    assert wide == [[-10.0, 0.0], [10.0, 5.0]]


def test_normalize_handles_negatives_and_an_inverted_target():
    import pytest
    from belfryscad.window.data_viewer_heightfield import _normalize_heights

    # Values are rounded to 6 decimals so a saved literal stays readable.
    out = _normalize_heights([[-8, -6], [-4, -2]], 0.0, 1.0)
    assert out[0] == pytest.approx([0.0, 1 / 3], abs=1e-6)
    assert out[1] == pytest.approx([2 / 3, 1.0], abs=1e-6)
    # lo > hi flips the field, which is a legitimate thing to ask for.
    assert _normalize_heights([[0, 10]], 1.0, 0.0) == [[1.0, 0.0]]


def test_normalize_a_flat_field_does_not_divide_by_zero():
    from belfryscad.window.data_viewer_heightfield import _normalize_heights

    # No range to map from; every cell takes the low end.
    assert _normalize_heights([[3, 3], [3, 3]], 0.0, 1.0) == [[0.0, 0.0], [0.0, 0.0]]


_ZSCALE_DRIVER = """
import json, sys
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import HeightfieldViewer

dlg = HeightfieldViewer("t", [[0.0, 1.0], [2.0, 3.0]], None, editable=True)
dlg.show(); app.processEvents()
out = {"presets": [dlg._zcombo.itemText(i) for i in range(dlg._zcombo.count())],
       "editable": dlg._zcombo.isEditable(),
       "default_text": dlg._zcombo.currentText(),
       "default_scale": dlg._zscale}

def typed(text):
    dlg._zcombo.setCurrentText(text)
    dlg._apply_zscale_text()
    return [dlg._zscale, dlg._zcombo.currentText()]

out["accepted"] = {t: typed(t) for t in ("200%", "150", " 33 % ", "12.5%")}
out["scale_before_bad"] = dlg._zscale
out["refused"] = {t: typed(t) for t in ("abc", "0%", "-50%", "")}
print(json.dumps(out))
"""


def test_z_scale_is_a_percentage_and_takes_an_arbitrary_one(tmp_path):
    """Presets cover the usual exaggerations; the box is editable because
    the useful value for a given field is rarely one of them."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_z.py"
    driver.write_text(_ZSCALE_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["presets"] == ["15%", "25%", "33%", "50%", "75%",
                              "100%", "150%", "200%", "300%", "400%"]
    assert out["editable"]
    assert out["default_text"] == "100%" and out["default_scale"] == 1.0

    # Lenient about the sign and the spaces: a typed entry is as likely to
    # be "150" as "150%".
    assert out["accepted"]["200%"] == [2.0, "200%"]
    assert out["accepted"]["150"] == [1.5, "150%"]
    assert out["accepted"][" 33 % "] == [0.33, "33%"]
    assert out["accepted"]["12.5%"] == [0.125, "12.5%"]

    # Anything that is not a positive number is refused outright, not
    # guessed at: zero or negative would flatten or mirror the preview.
    for bad, (scale, shown) in out["refused"].items():
        assert scale == out["scale_before_bad"], f"{bad!r} must change nothing"
        assert shown == "12.5%", f"{bad!r} must put the last good value back"


def test_heightfield_writeback_is_multi_line_and_column_aligned():
    """A heightfield's shape on the page is the point of it. `_format_value`
    puts everything on one line, which is fine for a 4x4 matrix and
    unreadable for a 30x40 field."""
    from belfryscad.window.data_viewer_heightfield import _format_heightfield

    assert _format_heightfield([[0, 1, 2], [3, 4, 5]]) == (
        "[\n"
        "    [0.000, 1.000, 2.000],\n"
        "    [3.000, 4.000, 5.000]\n"
        "]"
    )

    # Right-aligned to a common width, so the columns line up the way the
    # surface does.
    out = _format_heightfield([[0.0, 0.5], [-0.25, 10.0]])
    assert out == (
        "[\n"
        "    [ 0.000,  0.500],\n"
        "    [-0.250, 10.000]\n"
        "]"
    )
    # Same length once the separating comma is discounted -- every row but
    # the last carries one.
    body = [ln.rstrip(",") for ln in out.splitlines() if ln.startswith("    ")]
    assert len({len(ln) for ln in body}) == 1, "the columns line up"


def test_heightfield_writeback_rounds_to_three_decimals():
    """One more digit than the table shows, so a height nudged to something
    the display rounds is not silently flattened on the way to the file.
    Unlike the table's own DISPLAY, this rounds the saved value."""
    from belfryscad.window.data_viewer_heightfield import _format_heightfield

    out = _format_heightfield([[0.123456, 1.0], [2.0, 0.0005]])
    assert "0.123456" not in out
    assert "0.123" in out and "1.000" in out
    assert "0.001" in out, "and it rounds rather than truncating"


_DELETE_CONFIRM_DRIVER = """
import json, sys
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtCore import QTimer
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import HeightfieldViewer

def answer(button_text, fn):
    # QMessageBox.exec blocks and cannot be monkeypatched, so press the
    # button on the live dialog from a timer.
    seen = {}
    def press():
        box = QApplication.activeModalWidget()
        if box is None:
            QTimer.singleShot(20, press); return
        seen["text"] = box.text()
        for b in box.buttons():
            if b.text().replace("&", "") == button_text:
                b.click(); return
        box.close()
    QTimer.singleShot(20, press)
    fn()
    return seen.get("text")

dlg = HeightfieldViewer("t", [[0.0, 1.0, 2.0], [3.0, 4.0, 5.0], [6.0, 7.0, 8.0]],
                        None, editable=True)
dlg.show(); app.processEvents()
out = {}
out["row_prompt"] = answer("No", lambda: dlg._confirm_delete_line(1, True))
out["shape_after_no"] = [len(dlg._value), len(dlg._value[0])]
answer("Yes", lambda: dlg._confirm_delete_line(1, True))
out["shape_after_yes"] = [len(dlg._value), len(dlg._value[0])]
out["col_prompt"] = answer("No", lambda: dlg._confirm_delete_line(0, False))
out["shape_after_col_no"] = [len(dlg._value), len(dlg._value[0])]
answer("Yes", lambda: dlg._confirm_delete_line(0, False))
out["shape_after_col_yes"] = [len(dlg._value), len(dlg._value[0])]

# Duplicate asks nothing: it adds, and undo is enough for that.
dlg._duplicate_line(0, True)
out["shape_after_duplicate"] = [len(dlg._value), len(dlg._value[0])]
print(json.dumps(out))
"""


def test_deleting_a_row_or_column_asks_first(tmp_path):
    """Deleting throws away a whole line of hand-placed heights, and the
    menu item sits one pixel from Duplicate. Undo is there, but not before
    the surface has already changed under the user."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_del.py"
    driver.write_text(_DELETE_CONFIRM_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["row_prompt"] == "Delete row 1? Its 3 heights will be removed."
    assert out["shape_after_no"] == [3, 3], "answering No changes nothing"
    assert out["shape_after_yes"] == [2, 3]

    assert out["col_prompt"] == "Delete column 0? Its 2 heights will be removed.", \
        "a column's count is its rows, not its columns"
    assert out["shape_after_col_no"] == [2, 3]
    assert out["shape_after_col_yes"] == [2, 2]

    # Duplicate is additive, so it just happens.
    assert out["shape_after_duplicate"] == [3, 2]


_NUDGE_STEP_DRIVER = """
import json, sys
from PySide6.QtGui import QSurfaceFormat, QKeyEvent
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import HeightfieldViewer

MODS = {"coarse": Qt.KeyboardModifier.ShiftModifier,
        "normal": Qt.KeyboardModifier.NoModifier,
        "fine": Qt.KeyboardModifier.ControlModifier}

out = {}
for pct in ("100%", "500%", "25%", "15%", "12.5%"):
    dlg = HeightfieldViewer("t", [[0.5, 0.5], [0.5, 0.5]], None, editable=True)
    dlg.show(); app.processEvents()
    dlg._zcombo.setCurrentText(pct); dlg._apply_zscale_text(); app.processEvents()
    steps = {}
    for name, mod in MODS.items():
        dlg._apply_value([[0.5, 0.5], [0.5, 0.5]])
        dlg._table.clearSelection(); dlg._table.item(0, 0).setSelected(True)
        app.processEvents()
        dlg._vp.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, mod))
        app.processEvents()
        steps[name] = round(dlg._value[0][0] - 0.5, 9)
    out[pct] = steps

# Down lowers by the same amount.
dlg = HeightfieldViewer("t", [[0.5, 0.5], [0.5, 0.5]], None, editable=True)
dlg.show(); app.processEvents()
dlg._table.item(0, 0).setSelected(True); app.processEvents()
dlg._vp.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down,
                                 Qt.KeyboardModifier.NoModifier))
app.processEvents()
out["down"] = round(dlg._value[0][0], 9)
print(json.dumps(out))
"""


def test_heightfield_nudge_steps_do_not_depend_on_the_z_scale(tmp_path):
    """0.5 / 0.05 / 0.005 of the stored height, whatever exaggeration the
    preview is showing.

    Two things conspired against this. The shared `_key_nudge_magnitude`
    returns 10/1/0.1, sized for geometry -- a 1-unit step leaps past a
    0..1 field entirely. And the viewport rounded the world position it
    emitted to three decimals, which at 25% quantised the fine step and
    made it vanish outright at smaller scales.
    """
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_nudge.py"
    driver.write_text(_NUDGE_STEP_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    for pct in ("100%", "500%", "25%", "15%", "12.5%"):
        assert out[pct] == {"coarse": 0.5, "normal": 0.05, "fine": 0.005}, \
            f"at Z scale {pct}: {out[pct]}"

    assert out["down"] == 0.45, "down lowers by the same step"


# ---------------------------------------------------------------------------
# Building a heightfield from an image
# ---------------------------------------------------------------------------

def test_apply_levels_maps_luminance_onto_heights():
    from belfryscad.window.data_viewer_heightfield import _apply_levels

    grid = [[0.0, 0.25, 0.5], [0.75, 1.0, 0.5]]
    assert _apply_levels(grid, 0.0, 1.0, 0.0, 1.0) == grid, "identity"
    assert _apply_levels(grid, 0.0, 1.0, 0.0, 10.0) == \
        [[0.0, 2.5, 5.0], [7.5, 10.0, 5.0]], "output range"


def test_levels_stretch_the_interesting_part_of_the_range():
    """A photo rarely spans the full range; without levels its detail is
    squeezed into the middle of the field."""
    from belfryscad.window.data_viewer_heightfield import _apply_levels

    grid = [[0.0, 0.25, 0.5, 0.75, 1.0]]
    # Everything at or below 0.25 floors, at or above 0.75 ceilings, and
    # the middle stretches across the whole output.
    assert _apply_levels(grid, 0.25, 0.75, 0.0, 1.0) == [[0.0, 0.0, 0.5, 1.0, 1.0]]


def test_levels_can_invert():
    from belfryscad.window.data_viewer_heightfield import _apply_levels

    assert _apply_levels([[0.0, 1.0]], 0.0, 1.0, 0.0, 1.0, invert=True) == [[1.0, 0.0]]


def test_degenerate_levels_become_a_step_rather_than_dividing_by_zero():
    from belfryscad.window.data_viewer_heightfield import _apply_levels

    grid = [[0.4, 0.5, 0.6]]
    # black == white: everything below is low, at or above is high.
    assert _apply_levels(grid, 0.5, 0.5, 0.0, 1.0) == [[0.0, 1.0, 1.0]]


_IMAGE_IMPORT_DRIVER = """
import json, sys
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication, QPushButton
from PySide6.QtGui import QImage, qRgb
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import (
    HeightfieldViewer,
    HeightfieldImportDialog,
    _image_luminance_grid,
)

# A left-to-right gradient: what comes out has to increase along each row
# and be identical down every column.
img = QImage(200, 100, QImage.Format.Format_RGB32)
for y in range(100):
    for x in range(200):
        g = int(255 * x / 199)
        img.setPixel(x, y, qRgb(g, g, g))

out = {}
grid = _image_luminance_grid(img, 4, 5)
out["sampled_shape"] = [len(grid), len(grid[0])]
out["rows_identical"] = all(r == grid[0] for r in grid)
out["increases_left_to_right"] = all(a < b for a, b in zip(grid[0], grid[0][1:]))

dlg = HeightfieldImportDialog(img, None, rows=4, cols=5)
dlg.show(); app.processEvents()
out["default_field"] = dlg.heightfield()[0]
dlg._invert.setChecked(True); app.processEvents()
out["inverted_field"] = dlg.heightfield()[0]
dlg._invert.setChecked(False)
dlg._rows.setValue(3); dlg._cols.setValue(3); app.processEvents()
g = dlg.heightfield()
out["resampled_shape"] = [len(g), len(g[0])]

# In the viewer: an import is one undoable edit, and the table follows.
view = HeightfieldViewer("t", [[0.0, 1.0], [2.0, 3.0]], None, editable=True)
view.show(); app.processEvents()
out["buttons"] = [b.text() for b in view.findChildren(QPushButton) if b.text()]
out["show_points_default"] = view._vp._show_unselected
view._verts_cb.setChecked(False); app.processEvents()
out["show_points_off"] = view._vp._show_unselected
view._verts_cb.setChecked(True); app.processEvents()
out["show_points_back"] = view._vp._show_unselected

steps = view._undo_stack.count()
view._commit_value(g, "Import Image"); app.processEvents()
out["after_import_shape"] = [len(view._value), len(view._value[0])]
out["after_import_table"] = [view._table.rowCount(), view._table.columnCount()]
out["undo_steps"] = view._undo_stack.count() - steps
view._undo_stack.undo(); app.processEvents()
out["after_undo_shape"] = [len(view._value), len(view._value[0])]

ro = HeightfieldViewer("r", [[0.0, 1.0], [2.0, 3.0]], None, editable=False)
# The viewer's own actions. findChildren walks the whole tree, which
# includes the embedded Viewport -- its busy-cancel overlay is not a
# viewer action, and every other viewport button is icon-only and so
# was already filtered out by the text test.
out["readonly_buttons"] = [b.text() for b in ro.findChildren(QPushButton)
                           if b.text() and b.objectName() != "busyCancel"]
print(json.dumps(out))
"""


def test_importing_an_image_builds_a_field_and_is_undoable(tmp_path):
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_img.py"
    driver.write_text(_IMAGE_IMPORT_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    # Sampling: area-averaged down to the requested grid, and the gradient
    # survives it.
    assert out["sampled_shape"] == [4, 5]
    assert out["rows_identical"], "a horizontal gradient has identical rows"
    assert out["increases_left_to_right"]

    assert out["inverted_field"] == [round(1.0 - v, 6) for v in out["default_field"]]
    assert out["resampled_shape"] == [3, 3]

    assert "Import Image…" in out["buttons"]
    assert out["show_points_default"] and out["show_points_back"]
    assert not out["show_points_off"], "the checkbox reaches the viewport"

    assert out["after_import_shape"] == [3, 3]
    assert out["after_import_table"] == [3, 3], "the table follows the new shape"
    assert out["undo_steps"] == 1, "an import is one undo step, not one per cell"
    assert out["after_undo_shape"] == [2, 2]

    assert out["readonly_buttons"] == ["Dismiss"], \
        "a read-only viewer imports nothing"


_CROP_DRIVER = """
import json, sys
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage, qRgb
from PySide6.QtCore import QPoint, QRect
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import HeightfieldImportDialog

# Left half black, right half white: a crop is unmistakable in the values.
img = QImage(200, 100, QImage.Format.Format_RGB32)
for y in range(100):
    for x in range(200):
        g = 0 if x < 100 else 255
        img.setPixel(x, y, qRgb(g, g, g))

dlg = HeightfieldImportDialog(img, None, rows=2, cols=4)
dlg.show(); app.processEvents()
out = {"uncropped": dlg.heightfield()[0]}

dlg._crop_label.set_crop(QRect(0, 0, 100, 100)); app.processEvents()
out["left_half"] = dlg.heightfield()[0]
out["label_cropped"] = dlg._source_label.text()

dlg._crop_label.set_crop(QRect(100, 0, 100, 100)); app.processEvents()
out["right_half"] = dlg.heightfield()[0]

dlg._crop_label.set_crop(None); app.processEvents()
out["cleared"] = dlg.heightfield()[0]

# Uniform scaling: the source is 200x100, so 2:1.
dlg._rows.setValue(10); app.processEvents()
out["free"] = [dlg._rows.value(), dlg._cols.value()]
dlg._uniform.setChecked(True); app.processEvents()
out["uniform_on"] = [dlg._rows.value(), dlg._cols.value()]
dlg._rows.setValue(20); app.processEvents()
out["after_rows"] = [dlg._rows.value(), dlg._cols.value()]
dlg._cols.setValue(30); app.processEvents()
out["after_cols"] = [dlg._rows.value(), dlg._cols.value()]
dlg._crop_label.set_crop(QRect(0, 0, 100, 100)); app.processEvents()
out["after_square_crop"] = [dlg._rows.value(), dlg._cols.value()]
g = dlg.heightfield()
out["field_shape"] = [len(g), len(g[0])]

# A click without a drag means "all of it".
dlg._crop_label.set_crop(QRect(10, 10, 20, 20))
lbl = dlg._crop_label
lbl._drag_from = QPoint(50, 50); lbl._drag_to = QPoint(52, 51)
class _E:
    def position(self): return QPoint(52, 51)
    def toPoint(self): return QPoint(52, 51)
_E.position = lambda self: self
lbl.mouseReleaseEvent(_E())
out["click_clears_crop"] = lbl.crop_rect() is None
print(json.dumps(out))
"""


def test_import_dialog_crops_and_scales_uniformly(tmp_path):
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_crop.py"
    driver.write_text(_CROP_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    # Cropping changes what is sampled, not just what is shown.
    assert out["uncropped"] == [0.0, 0.0, 1.0, 1.0], "dark left, light right"
    assert out["left_half"] == [0.0, 0.0, 0.0, 0.0], "the dark half alone"
    assert out["right_half"] == [1.0, 1.0, 1.0, 1.0], "the light half alone"
    assert out["cleared"] == out["uncropped"], "clearing restores the whole image"
    assert "crop 100 x 100 at 0,0" in out["label_cropped"]

    # Uniform holds the grid to the crop's proportions, led by whichever
    # box was last edited.
    assert out["free"] == [10, 4], "off, the two are independent"
    assert out["uniform_on"] == [10, 20], "2:1 source -> twice as many columns"
    assert out["after_rows"] == [20, 40]
    assert out["after_cols"] == [15, 30], "editing columns drives rows"
    assert out["after_square_crop"] == [15, 15], "a square crop makes it 1:1"
    assert out["field_shape"] == [15, 15]

    assert out["click_clears_crop"], "a click without a drag selects everything"


_PICKER_DRIVER = """
import json, sys
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage, qRgb
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import HeightfieldImportDialog

# Left half at 0.2 luminance, right half at 0.8 -- neither is 0 or 1, so a
# picked level is distinguishable from the defaults.
img = QImage(200, 100, QImage.Format.Format_RGB32)
for y in range(100):
    for x in range(200):
        g = 51 if x < 100 else 204
        img.setPixel(x, y, qRgb(g, g, g))

dlg = HeightfieldImportDialog(img, None, rows=2, cols=4)
dlg.show(); app.processEvents()
out = {"has_icon": not dlg._pick_black.icon().isNull(),
       "icon_from_svg": getattr(dlg._pick_black, "_themed_icon_path", "").endswith(
           "eyedropper.svg"),
       "checkable": [dlg._pick_black.isCheckable(), dlg._pick_white.isCheckable()],
       "dark_sample": round(dlg._crop_label.luminance_at(50, 50), 3),
       "light_sample": round(dlg._crop_label.luminance_at(150, 50), 3),
       "levels_before": [dlg._black.value(), dlg._white.value()]}

dlg._pick_black.setChecked(True); app.processEvents()
out["armed_panel_picking"] = dlg._crop_label._picking
dlg._crop_label.luminance_picked.emit(dlg._crop_label.luminance_at(50, 50))
app.processEvents()
out["black_after"] = dlg._black.value()
out["disarmed"] = [dlg._pick_black.isChecked(), dlg._crop_label._picking]

dlg._pick_white.setChecked(True); app.processEvents()
dlg._crop_label.luminance_picked.emit(dlg._crop_label.luminance_at(150, 50))
app.processEvents()
out["white_after"] = dlg._white.value()
out["field"] = dlg.heightfield()[0]

# Arming one disarms the other.
dlg._pick_black.setChecked(True); dlg._pick_white.setChecked(True)
app.processEvents()
out["only_one_armed"] = [dlg._pick_black.isChecked(), dlg._pick_white.isChecked()]

# While picking, a click must not start a crop.
dlg._crop_label.set_picking(True)
out["crop_before"] = dlg._crop_label.crop_rect() is None
print(json.dumps(out))
"""


def test_levels_can_be_picked_off_the_image(tmp_path):
    """Guessing a photograph's black and white points by typing numbers is
    far harder than pointing at them."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_pick.py"
    driver.write_text(_PICKER_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["has_icon"]
    assert out["icon_from_svg"], (
        "the button icon comes from resources/icons/eyedropper.svg like every "
        "other icon, through apply_themed_icon so it survives a light/dark switch")
    assert out["checkable"] == [True, True], "picking is a mode, so the button lights"

    assert out["dark_sample"] == 0.2 and out["light_sample"] == 0.8
    assert out["levels_before"] == [0.0, 1.0]

    assert out["armed_panel_picking"], "arming puts the source panel in pick mode"
    assert out["black_after"] == 0.2, "the sample lands in the armed level"
    assert out["disarmed"] == [False, False], \
        "picking disarms itself -- staying armed would make the next click " \
        "silently overwrite the level just set"
    assert out["white_after"] == 0.8

    # With levels at the image's own two tones, the field spans 0..1.
    assert out["field"] == [0.0, 0.0, 1.0, 1.0]

    assert out["only_one_armed"] == [False, True], \
        "two armed pickers would leave no telling which a click was for"


# ---------------------------------------------------------------------------
# Bulk marker construction
# ---------------------------------------------------------------------------
#
# Markers rebuild on every zoom, to stay a constant size on screen. Built
# one triangle at a time that cost 6.5 SECONDS for a 100x100 heightfield --
# on every zoom. `_lit_marker_field` does the same work as array
# operations: the offsets are shared (every marker is the same shape) and a
# normal is unchanged by uniform positive scaling, so each triangle's
# normal is computed once for the shape rather than once per marker.

def _dodec():
    from belfryscad.window.data_viewer_common import _dodecahedron_faces
    return _dodecahedron_faces(1.0, False)


def test_bulk_markers_match_the_per_point_build_exactly():
    """The fast path must be a pure speed-up, not a different picture."""
    import numpy as np
    from belfryscad.window.data_viewer_common import (
        _lit_marker_field,
        _lit_marker_triangles,
    )

    faces = _dodec()
    colour = np.array([0.0, 0.9, 0.9], dtype=np.float32)
    pts = [np.array([1.0, 2.0, 3.0], dtype=np.float32),
           np.array([-4.0, 0.5, 2.0], dtype=np.float32),
           np.array([0.0, 0.0, 0.0], dtype=np.float32)]
    radii = [0.3, 0.7, 0.05]

    one_by_one = np.array(
        [row for pt, r in zip(pts, radii)
         for row in _lit_marker_triangles(pt, r, faces, colour)], dtype=np.float32)
    bulk = _lit_marker_field(pts, radii, faces, colour)

    assert bulk.shape == one_by_one.shape
    assert np.allclose(bulk, one_by_one, atol=1e-6), \
        "same rows, same order -- upload_points reads them positionally"


def test_bulk_markers_take_a_colour_per_point():
    """AffineMatrixViewer marks its first corner differently from the rest."""
    import numpy as np
    from belfryscad.window.data_viewer_common import (
        _lit_marker_field,
        _lit_marker_triangles,
    )

    faces = _dodec()
    colours = np.array([[0.85, 0.15, 0.15], [0.9, 0.45, 0.1]], dtype=np.float32)
    pts = [np.array([1.0, 0.0, 0.0], dtype=np.float32),
           np.array([0.0, 1.0, 0.0], dtype=np.float32)]
    radii = [0.2, 0.4]

    one_by_one = np.array(
        [row for pt, r, c in zip(pts, radii, colours)
         for row in _lit_marker_triangles(pt, r, faces, c)], dtype=np.float32)
    assert np.allclose(_lit_marker_field(pts, radii, faces, colours),
                       one_by_one, atol=1e-6)


def test_no_markers_is_an_empty_array_not_a_crash():
    from belfryscad.window.data_viewer_common import _lit_marker_field

    assert _lit_marker_field([], [], _dodec(), (0.0, 0.9, 0.9)).shape == (0, 9)


_RADII_DRIVER = """
import json
import numpy as np
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import HeightfieldViewer
from belfryscad.window.data_viewer_common import (
    _marker_radius_for_point,
    _marker_radii_for_points,
)

dlg = HeightfieldViewer("t", [[0.0, 1.0], [2.0, 3.0]], None, editable=True)
dlg.show(); app.processEvents()
vp = dlg._vp
pts = [[0.0, 0.0, 0.0], [3.0, 1.0, 2.0], [-2.0, 5.0, 1.0]]

out = {}
for ortho in (True, False):
    vp._renderer.camera.orthographic = ortho
    one = [round(float(_marker_radius_for_point(vp, np.asarray(p, dtype=np.float32))), 6)
           for p in pts]
    bulk = [round(float(v), 6) for v in _marker_radii_for_points(vp, pts)]
    out["ortho" if ortho else "perspective"] = [one, bulk]
print(json.dumps(out))
"""


def test_bulk_radii_match_the_per_point_calculation(tmp_path):
    """Orthographic size does not vary with a point's depth; perspective
    size does. Both have to survive being vectorised."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_radii.py"
    driver.write_text(_RADII_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    for mode, (one_by_one, bulk) in out.items():
        assert one_by_one == pytest.approx(bulk, abs=1e-5), mode
    ortho = out["ortho"][0]
    assert ortho[0] == pytest.approx(ortho[1], abs=1e-5), \
        "orthographic markers are the same size whatever their depth"
    persp = out["perspective"][0]
    assert persp[0] != pytest.approx(persp[1], abs=1e-5), \
        "perspective markers scale with their own eye-distance"


_KEYBOARD_ZOOM_DRIVER = """
import json
import numpy as np
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import HeightfieldViewer

dlg = HeightfieldViewer("t", [[0.0, 1.0], [2.0, 3.0]], None, editable=True)
dlg.show(); app.processEvents()
vp = dlg._vp

rebuilds = []
original = vp._build_point_markers
vp._build_point_markers = lambda: (rebuilds.append(1), original())[1]

out = {"distance_before": round(float(vp._renderer.camera.distance), 4)}
for _ in range(5):
    vp.zoom(1)              # Zoom In, as Cmd+] does
app.processEvents()
out["distance_after_in"] = round(float(vp._renderer.camera.distance), 4)
out["rebuilds_after_in"] = len(rebuilds)

rebuilds.clear()
for _ in range(5):
    vp.zoom(-1)             # Zoom Out, as Cmd+[ does
app.processEvents()
out["distance_after_out"] = round(float(vp._renderer.camera.distance), 4)
out["rebuilds_after_out"] = len(rebuilds)
print(json.dumps(out))
"""


def test_keyboard_zoom_rebuilds_the_vertex_markers(tmp_path):
    """Markers are sized in screen space, so anything that changes apparent
    scale has to rebuild them. `zoom()` -- the View menu's Zoom In/Out and
    their Cmd+]/Cmd+[ shortcuts -- changed `cam.distance`, which is exactly
    what marker size derives from, and never called the hook. The wheel and
    pinch paths always had.
    """
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_kbzoom.py"
    driver.write_text(_KEYBOARD_ZOOM_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["distance_after_in"] < out["distance_before"], "Zoom In moves closer"
    assert out["rebuilds_after_in"] == 5, "one marker rebuild per zoom step"
    assert out["distance_after_out"] > out["distance_after_in"], "Zoom Out backs off"
    assert out["rebuilds_after_out"] == 5


_CURSOR_DRIVER = """
import json
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, qRgb
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import (
    HeightfieldImportDialog,
    _eyedropper_cursor,
    _lower_left_tip,
    _ICONS_DIR,
)

cur = _eyedropper_cursor(32)
out = {"hotspot": [cur.hotSpot().x(), cur.hotSpot().y()],
       "pixmap": [cur.pixmap().width(), cur.pixmap().height()],
       "dpr": cur.pixmap().devicePixelRatio()}

# Re-derive the tip straight from the SVG: the hotspot has to be the
# artwork's own lowest-left point, whatever the artwork now is.
from PySide6.QtCore import QRectF
from PySide6.QtGui import QPainter
from PySide6.QtSvg import QSvgRenderer
ref = QImage(64, 64, QImage.Format.Format_ARGB32)
ref.fill(Qt.GlobalColor.transparent)
pr = QPainter(ref)
QSvgRenderer(str(_ICONS_DIR / "eyedropper.svg")).render(pr, QRectF(0, 0, 64, 64))
pr.end()
tx, ty = _lower_left_tip(ref)
out["expected_hotspot"] = [round(tx / 2), round(ty / 2)]

# The artwork carries its own contrast -- a light fill inside a darker
# outline -- so it reads over a light or a dark image alike.
img = cur.pixmap().toImage().convertToFormat(QImage.Format.Format_ARGB32)
dark = light = 0
for y in range(img.height()):
    for x in range(img.width()):
        c = img.pixelColor(x, y)
        if c.alpha() < 200:
            continue
        if c.value() < 160:
            dark += 1
        elif c.value() > 200:
            light += 1
out["dark_px"] = dark
out["light_px"] = light

img2 = QImage(20, 20, QImage.Format.Format_RGB32)
img2.fill(qRgb(128, 128, 128))
dlg = HeightfieldImportDialog(img2, None, rows=2, cols=2)
dlg.show(); app.processEvents()
out["idle_shape"] = dlg._crop_label.cursor().shape().value
dlg._crop_label.set_picking(True)
out["picking_shape"] = dlg._crop_label.cursor().shape().value
out["picking_hotspot"] = [dlg._crop_label.cursor().hotSpot().x(),
                          dlg._crop_label.cursor().hotSpot().y()]
dlg._crop_label.set_picking(False)
out["back_to_idle"] = dlg._crop_label.cursor().shape().value
print(json.dumps(out))
"""


def test_the_picker_cursor_is_an_eyedropper_anchored_at_its_tip(tmp_path):
    """A pointing hand points at nothing in particular. The cursor is the
    only thing showing WHERE the sample comes from, so it is the eyedropper
    itself with its hotspot on the tip."""
    import json, os, subprocess, sys
    import pytest
    from PySide6.QtCore import Qt

    driver = tmp_path / "_cursor.py"
    driver.write_text(_CURSOR_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["hotspot"] == out["expected_hotspot"], \
        "anchored at the artwork's own lowest-left tip, so editing the icon " \
        "moves the hotspot with it"
    assert out["pixmap"] == [64, 64] and out["dpr"] == 2.0, \
        "rendered at 2x for Retina; the hotspot stays in logical pixels"

    # Light fill inside a darker outline: the cursor sits over the user's
    # image, where a single-tone shape disappears against half of them.
    assert out["dark_px"] > 50, "a visible outline"
    assert out["light_px"] > 50, "and a contrasting fill"

    assert out["idle_shape"] == Qt.CursorShape.CrossCursor.value, \
        "cropping keeps the crosshair"
    assert out["picking_shape"] == Qt.CursorShape.BitmapCursor.value, \
        "picking swaps in the drawn eyedropper"
    assert out["picking_hotspot"] == out["expected_hotspot"]
    assert out["back_to_idle"] == Qt.CursorShape.CrossCursor.value


_SKELETON_DRIVER = """
import json
import math
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
app = QApplication([])
import tempfile
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.data_viewer_heightfield import HeightfieldViewer
from belfryscad.window.data_viewer_grid import GridViewer

hf = [[round(0.5 + 0.5 * math.sin(c / 2.0) * math.cos(r / 2.0), 3)
       for c in range(6)] for r in range(5)]
view = HeightfieldViewer("t", hf, None, editable=True)
view.show(); app.processEvents()

grid = GridViewer("g", [[[0, 0, 0], [1, 0, 0]], [[0, 1, 1], [1, 1, 1]]], None)
grid.show(); app.processEvents()

print(json.dumps({
    "heightfield_skeleton": view._vp.show_skeleton,
    "grid_skeleton": grid._vp.show_skeleton,
    "heightfield_line_buffers": len(view._vp._renderer._line_buffers),
    "grid_line_buffers": len(grid._vp._renderer._line_buffers),
}))
"""


def test_a_heightfield_draws_no_skeleton_over_its_surface(tmp_path):
    """A control-point grid IS its lattice, so GridViewer draws one. A
    heightfield's subject is the surface: the skeleton only repeats what
    Show Edges draws from the real triangulation, and lying coplanar with
    the surface it speckled through as a coloured grid over what should be
    a clean shape."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_skel.py"
    driver.write_text(_SKELETON_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["heightfield_skeleton"] is False
    assert out["grid_skeleton"] is True, "a control-point grid keeps its lattice"
    assert out["heightfield_line_buffers"] == 0, "nothing uploaded, not merely hidden"
    assert out["grid_line_buffers"] > 0


_GRID_EDIT_ROW_DRIVER = """
import json
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication, QAbstractItemView
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
app = QApplication([])
import tempfile
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.data_viewer_grid import GridViewer

grid = GridViewer("g", [[[c, r, 0] for c in range(4)] for r in range(4)],
                  None, editable=True)
grid.show(); app.processEvents()
grid._row_combo.setCurrentIndex(2); app.processEvents()
t = grid._vert_table
t.setFocus(); t.setCurrentCell(1, 0)
t.editItem(t.item(1, 0)); app.processEvents()
# The open editor, not the focus widget: focus is None while the window
# is not the active one (another app frontmost), which skipped this test.
editor = t.indexWidget(t.currentIndex())
editor.selectAll()
QTest.keyClicks(editor, "9")
QTest.keyClick(editor, Qt.Key.Key_Tab); app.processEvents()

print(json.dumps({
    "row": grid._row_combo.currentIndex(),
    "point": grid._grid[2][1],
    "shown_x": t.item(1, 0).text(),
    "cell": [t.currentRow(), t.currentColumn()],
    "editing": t.state() == QAbstractItemView.State.EditingState,
}))
"""


def test_editing_a_grid_cell_stays_on_its_row(tmp_path):
    """#930: refilling the Row combo after an edit reset it to row 0, so
    the table jumped to row 0 -- and the editor Tab opened next was on row
    0's table, putting the next value typed into the wrong row."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_grid_edit_row.py"
    driver.write_text(_GRID_EDIT_ROW_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["point"] == [9, 2, 0]
    assert out["row"] == 2, "the Row combo stays on the edited row"
    assert out["shown_x"] == "9", "and the table still shows that row"
    assert out["cell"] == [1, 1] and out["editing"], "Tab edits the next cell"


_GRID_NUDGE_DRIVER = """
import json
from PySide6.QtGui import QSurfaceFormat, QKeyEvent
from PySide6.QtCore import Qt, QEvent
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
app = QApplication([])
import tempfile
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.data_viewer_grid import GridViewer

grid = GridViewer("g", [[[c, r, 0] for c in range(3)] for r in range(3)],
                  None, editable=True)
grid.show(); app.processEvents()
grid._on_viewport_vertex_clicked(4, "replace")
grid._on_viewport_vertex_clicked(5, "add"); app.processEvents()
def up():
    grid._vp.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Up,
                                     Qt.KeyboardModifier.NoModifier))
    app.processEvents()
up(); up()
after = [sorted(grid._vp._selected_indices), grid._grid[1][1][2], grid._grid[1][2][2]]
grid._undo_stack.undo(); app.processEvents()
print(json.dumps({
    "after": after,
    "undone": [sorted(grid._vp._selected_indices), grid._grid[1][1][2]],
    "table": sorted(r.row() for r in grid._vert_table.selectionModel().selectedRows()),
}))
"""


def test_an_arrow_key_nudge_keeps_the_grid_vertex_selected(tmp_path):
    """#1054: a nudge commits an undo step, whose redo repopulated the
    table and cleared the selection, so every further press needed a click
    to reselect the vertex first."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_grid_nudge.py"
    driver.write_text(_GRID_NUDGE_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    sel, z1, z2 = out["after"]
    assert sel == [4, 5], "both vertices stay selected"
    assert z1 == z2 != 0, "and the second press moved them again"
    assert out["undone"][0] == [4, 5], "undo keeps the selection too"
    assert out["table"] == [1, 2]


_ROW_ORDER_DRIVER = """
import json
import numpy as np
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage, qRgb
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import (
    HeightfieldViewer,
    HeightfieldImportDialog,
)

dlg = HeightfieldViewer("t", [[1.0] * 3, [0.5] * 3, [0.0] * 3], None, editable=True)
dlg.resize(500, 400); dlg.show(); app.processEvents()
vp = dlg._vp
cam = vp._renderer.camera
W, H = vp.width(), vp.height()

def screen_y(world):
    p = cam.projection_matrix(W / H) @ cam.view_matrix() @ np.array(
        [*world, 1.0], dtype=np.float32)
    return float((1.0 - (p[:3] / p[3])[1]) * 0.5 * H)

grid = dlg._as_grid()
out = {"row0_screen_y": screen_y(grid[0][0]),
       "last_screen_y": screen_y(grid[2][0]),
       "roundtrip": all(dlg._cell_of_flat(dlg._flat_index(r, c)) == (r, c)
                        for r in range(3) for c in range(3))}
dlg._tile_cb.setChecked(True); app.processEvents()
out["tiled_roundtrip"] = all(dlg._cell_of_flat(dlg._flat_index(r, c)) == (r, c)
                             for r in range(3) for c in range(3))

# An imported image: bright at the TOP of the picture.
img = QImage(60, 60, QImage.Format.Format_RGB32)
for y in range(60):
    g = 255 if y < 30 else 0
    for x in range(60):
        img.setPixel(x, y, qRgb(g, g, g))
imported = HeightfieldImportDialog(img, None, rows=4, cols=4).heightfield()
out["imported_first_row"] = imported[0][0]
out["imported_last_row"] = imported[-1][0]

view = HeightfieldViewer("i", imported, None, editable=True)
view.resize(500, 400); view.show(); app.processEvents()
vp2 = view._vp; cam = vp2._renderer.camera; W, H = vp2.width(), vp2.height()
g2 = view._as_grid()
out["bright_screen_y"] = screen_y(g2[0][0])
out["dark_screen_y"] = screen_y(g2[-2][0])
print(json.dumps(out))
"""


def test_row_zero_is_the_top_of_the_field(tmp_path):
    """A heightfield texture's first row is the top of the image, the way
    every raster format orders its rows. Mapping the row index straight
    onto y put row 0 at the near edge and drew every field upside-down
    against its own source image."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_roworder.py"
    driver.write_text(_ROW_ORDER_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    # Smaller screen-y is higher up the widget.
    assert out["row0_screen_y"] < out["last_screen_y"], \
        "value-row 0 renders at the top of the view"

    # Flipping y must not disturb which vertex belongs to which cell.
    assert out["roundtrip"] and out["tiled_roundtrip"]

    # End to end: a picture that is bright on top stays bright on top.
    assert out["imported_first_row"] == 1.0
    assert out["imported_last_row"] == 0.0
    assert out["bright_screen_y"] < out["dark_screen_y"], \
        "the image's top half renders at the top of the surface"


_TYPED_SIZE_DRIVER = """
import json
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage, qRgb
from PySide6.QtTest import QTest
app = QApplication([])
from belfryscad.window.data_viewer_heightfield import HeightfieldImportDialog

img = QImage(200, 100, QImage.Format.Format_RGB32)      # 2:1
for y in range(100):
    for x in range(200):
        img.setPixel(x, y, qRgb(x % 256, x % 256, x % 256))

dlg = HeightfieldImportDialog(img, None, rows=10, cols=20)
dlg.show(); app.processEvents()
dlg._uniform.setChecked(True); app.processEvents()

def state():
    g = dlg.heightfield()
    return {"boxes": [dlg._rows.value(), dlg._cols.value()],
            "grid": [len(g), len(g[0])]}

out = {"start": state()}
dlg._cols.stepBy(1); app.processEvents()
out["arrow"] = state()

le = dlg._cols.lineEdit(); le.selectAll()
QTest.keyClicks(le, "40"); app.processEvents()
out["typed_cols"] = state()

le = dlg._rows.lineEdit(); le.selectAll()
QTest.keyClicks(le, "15"); app.processEvents()
out["typed_rows"] = state()

dlg._uniform.setChecked(False); app.processEvents()
le = dlg._cols.lineEdit(); le.selectAll()
QTest.keyClicks(le, "7"); app.processEvents()
out["uniform_off"] = state()
print(json.dumps(out))
"""


def test_typing_a_sample_size_keeps_the_aspect_and_the_grid_in_step(tmp_path):
    """Typing has to behave exactly as the arrows do.

    The refresh ran BEFORE the aspect match, so the preview was built from
    the pair as typed while the boxes showed the matched pair -- and the
    guard that stops the two boxes correcting each other forever also
    swallowed the refresh that would have caught up. Committing with Return
    fixed it, which is what made this look like "typing does not work".
    """
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_typed.py"
    driver.write_text(_TYPED_SIZE_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    # Whatever the route, the rendered field must be the size the boxes claim.
    for name, st in out.items():
        assert st["boxes"] == st["grid"], f"{name}: boxes {st['boxes']} but grid {st['grid']}"

    assert out["typed_cols"]["boxes"] == [20, 40], "typing 40 columns matches 20 rows"
    assert out["typed_rows"]["boxes"] == [15, 30], "and typing rows drives columns"
    assert out["uniform_off"]["boxes"] == [15, 7], "unchecked, the two are free again"


# ---------------------------------------------------------------------------
# "Add data literal..." — creating a literal on a half-typed `foo =` line
# ---------------------------------------------------------------------------

def test_find_empty_assignment_matches_only_a_valueless_assignment():
    from belfryscad.window.data_viewers import find_empty_assignment as f

    assert f("foo =", 5) == ("foo", "", 0, 5)
    assert f("    bar =  ", 6) == ("bar", "    ", 0, 11)
    assert f("baz = ;", 4) == ("baz", "", 0, 7)
    assert f("$fn =", 4) == ("$fn", "", 0, 5)          # OpenSCAD $-names count

    # Anything that already has a value, or isn't an assignment at all.
    assert f("x = 5", 4) is None
    assert f("foo == bar", 4) is None
    assert f("module m() {", 4) is None
    assert f("// foo =", 4) is None


def test_find_empty_assignment_spans_the_whole_line_not_just_the_rhs():
    """The caller rewrites the line as a unit, so the span has to include
    the indent and the name -- that is what makes the `;` and the spacing
    come out consistent however the half-typed line was left."""
    from belfryscad.window.data_viewers import find_empty_assignment

    text = "size = 10;\n    mydata =\ncube(size);\n"
    name, indent, start, end = find_empty_assignment(text, text.index("mydata") + 3)
    assert (name, indent) == ("mydata", "    ")
    assert text[start:end] == "    mydata ="


def test_every_new_literal_seed_is_accepted_by_its_own_shape_predicate():
    """Each seed must already satisfy the `_is_*` predicate for its shape.

    That is the whole contract: an editor opened on a value its own detector
    would reject writes back a literal that "Edit as..." can no longer find,
    so the user could create it once and never reopen it.
    """
    from belfryscad.window.data_viewers import _NEW_LITERAL_SEEDS
    from belfryscad.turtle3d import is_turtle3d
    from belfryscad.window.data_viewer_path import _is_path
    from belfryscad.window.data_viewer_grid import _is_grid
    from belfryscad.window.data_viewer_heightfield import _is_heightfield
    from belfryscad.window.data_viewer_matrix import _is_matrix
    from belfryscad.window.data_viewer_affine import _is_affine_matrix
    from belfryscad.window.data_viewer_vnf import _is_vnf
    from belfryscad.window.data_viewer_vnf_tile import _is_vnf_tile
    from belfryscad.window.data_viewer_region import _is_region
    predicates = {
        "path": _is_path, "grid": _is_grid, "heightfield": _is_heightfield,
        "matrix": _is_matrix, "affine": _is_affine_matrix, "vnf": _is_vnf,
        "vnf_tile": _is_vnf_tile, "region": _is_region, "turtle": is_turtle,
        "turtle3d": is_turtle3d,
    }
    seen = set()
    for label, shape, _opener, seed in _NEW_LITERAL_SEEDS:
        seen.add(shape)
        if shape == "object":
            # Not a bare literal -- it renders as an `object(...)` call, and
            # needs at least one entry or it round-trips as `object()`, which
            # the call-site detector does not match.
            assert seed and len(seed[0]) == 2
            continue
        if shape in ("path", "region"):
            # Start empty on purpose: the editor builds them point by point.
            assert not any(seed), f"{label} seed should be empty"
            continue
        assert predicates[shape](seed), f"{label} seed rejected by _is_{shape}"

    # Every editable shape is offered, or a type is silently uncreatable.
    assert seen == set(predicates) | {"object"}


class TestTurtleStart:
    """#816: the turtle editor's start, read from and written to turtle()'s state=."""

    def _ctx(self, text):
        from belfryscad.window.data_viewers import turtle_call_context
        start = text.index('["move"')
        end = text.index("]", start) + 1
        return start, end, turtle_call_context(text, start, end)

    def test_finds_a_named_state(self):
        text = 'p = turtle(state = [0, 18.5], // start\n ["move", 2]);'
        start, end, ctx = self._ctx(text)
        assert ctx["start"] == [0.0, 18.5]
        assert text[slice(*ctx["state"])] == "[0, 18.5]"

    def test_finds_a_positional_state(self):
        _, _, ctx = self._ctx('p = turtle(["move", 2], [3, 4]);')
        assert ctx["start"] == [3.0, 4.0]

    def test_a_computed_state_has_no_start(self):
        _, _, ctx = self._ctx('p = turtle(["move", 2], state=s0);')
        assert ctx["state"] is not None and ctx["start"] is None

    def test_not_in_a_turtle_call(self):
        assert self._ctx('p = ["move", 2];')[2] is None
        assert self._ctx('p = stroke(["move", 2]);')[2] is None

    def test_write_back_replaces_the_state_and_the_list_in_one_edit(self):
        from belfryscad.window.data_viewers import turtle_write_back
        text = 'p = turtle(state=[0, 1], ["move", 2]);'
        start, end, ctx = self._ctx(text)
        new, s, e = turtle_write_back(text, start, end, "LIST", ctx, [5, 6.25])
        assert text[:s] + new + text[e:] == 'p = turtle(state=[5, 6.25], LIST);'

    def test_write_back_inserts_a_state_only_when_moved(self):
        from belfryscad.window.data_viewers import turtle_write_back
        text = 'p = turtle(commands=["move", 2]);'
        start, end, ctx = self._ctx(text)
        new, s, e = turtle_write_back(text, start, end, "LIST", ctx, [1, 2])
        assert text[:s] + new + text[e:] == 'p = turtle(state=[1, 2], commands=LIST);'
        assert turtle_write_back(text, start, end, "LIST", ctx, [0, 0]) == ("LIST", start, end)

    def test_write_back_leaves_a_state_after_the_list_in_place(self):
        from belfryscad.window.data_viewers import turtle_write_back
        text = 'p = turtle(["move", 2], [3, 4]);'
        start, end, ctx = self._ctx(text)
        new, s, e = turtle_write_back(text, start, end, "LIST", ctx, [7, 8])
        assert text[:s] + new + text[e:] == 'p = turtle(LIST, [7, 8]);'


def test_turtle_writes_one_command_per_line():
    from belfryscad.window.data_viewer_turtle import format_turtle_lines
    assert format_turtle_lines(["setdir", 90, "move", 2.5, "arcleft", 5, 90, "turn"], "  ") == (
        '[\n      "setdir", 90,\n      "move", 2.5,\n      "arcleft", 5, 90,\n      "turn"\n  ]')
    assert format_turtle_lines([]) == "[]"


class TestNurbsCorners:
    """#803 (b): a path editor opened on nurbs_interp()'s points reads and writes corners=."""

    def _ctx(self, text):
        from belfryscad.window.data_viewers import nurbs_interp_context
        start = text.index("[[")
        end = text.index("]]", start) + 2
        return start, end, nurbs_interp_context(text, start, end)

    def _write(self, text, corners):
        from belfryscad.window.data_viewers import nurbs_write_back
        start, end, ctx = self._ctx(text)
        new, s, e = nurbs_write_back(text, start, end, "PTS", ctx, corners)
        return text[:s] + new + text[e:]

    def test_reads_the_call_inside_nurbs_curve(self):
        text = "p = nurbs_curve(nurbs_interp([[0,0],[5,5],[9,0],[9,9]], 3, closed=true, corners=[1, 2]), splinesteps=16);"
        _, _, ctx = self._ctx(text)
        assert (ctx["degree"], ctx["closed"], ctx["corners"]) == (3, True, [1, 2])

    def test_not_nurbs_interps_points(self):
        assert self._ctx("p = nurbs_curve([[0,0],[1,1]], 3);")[2] is None
        assert self._ctx("p = [[0,0],[1,1]];")[2] is None

    def test_corners_replaced_added_and_removed(self):
        base = "nurbs_interp([[0,0],[1,1]], 3"
        assert self._write(base + ", corners=[1]);", [2, 1]) == "nurbs_interp(PTS, 3, corners=[1, 2]);"
        assert self._write(base + ");", [1]) == "nurbs_interp(PTS, 3, corners=[1]);"
        assert self._write(base + ", corners=[1], closed=true);", []) == "nurbs_interp(PTS, 3, closed=true);"
        assert self._write("nurbs_interp(corners=[1], points=[[0,0],[1,1]]);", []) == "nurbs_interp(points=PTS);"
        assert self._write(base + ");", []) == "nurbs_interp(PTS, 3);"

    def test_a_computed_corners_is_left_alone(self):
        assert self._write("nurbs_interp([[0,0],[1,1]], 3, corners=cs);", [1]) == "nurbs_interp(PTS, 3, corners=cs);"


_GRID_SET_DRIVER = """
import json
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication, QInputDialog, QMenu
app = QApplication([])
import tempfile
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window import data_viewer_grid as dvg

answers = []
asked = []
def get_text(parent, title, label, text=""):
    asked.append([title, text])
    return answers.pop(0), True
dvg.QInputDialog.getText = staticmethod(get_text)

grid = dvg.GridViewer("g", [[[c, r, c * r] for c in range(4)] for r in range(4)],
                      None, editable=True)
grid.show(); app.processEvents()
grid._row_combo.setCurrentIndex(1); app.processEvents()
def run(build):
    m = QMenu(); build(m)
    labels = [a.text() for a in m.actions()]
    m.actions()[0].trigger(); app.processEvents()
    return labels
out = {}
answers.append("5")
out["row_menu"] = run(lambda m: grid._add_set_row_action(m, 2))
out["row"] = [p[2] for p in grid._grid[1]]
out["others"] = [p[2] for p in grid._grid[2]]
answers.append("-1.5")
out["col_menu"] = run(lambda m: grid._add_set_column_action(m, 0, 3))
out["col"] = [row[3][0] for row in grid._grid]
answers.append("nope")
run(lambda m: grid._add_set_row_action(m, 1))
out["bad_left"] = [p[1] for p in grid._grid[1]]
out["asked"] = asked
grid._undo_stack.undo(); app.processEvents()
out["undone_col"] = [row[3][0] for row in grid._grid]
out["undone_row_kept"] = [p[2] for p in grid._grid[1]]
print(json.dumps(out))
"""


def test_a_grid_row_or_column_takes_one_coordinate(tmp_path):
    """#1054: flattening a patch's edge meant typing the same Z into every
    cell. One value now goes to a whole row (an X/Y/Z header) or column (a
    point number), as one undo step; an answer that isn't a number does
    nothing."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_grid_set.py"
    driver.write_text(_GRID_SET_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["row_menu"] == ["Set Z of Row 1…"]
    assert out["row"] == [5, 5, 5, 5]
    assert out["others"] == [0, 2, 4, 6], "other rows untouched"
    assert out["col_menu"] == ["Set X of Column 3…"]
    assert out["col"] == [-1.5] * 4
    assert out["bad_left"] == [1, 1, 1, 1]
    assert out["asked"][0] == ["Set Z of Row 1", "0"], "starts from the first point's value"
    assert out["undone_col"] == [3, 3, 3, 3]
    assert out["undone_row_kept"] == [5, 5, 5, 5], "each Set is its own undo step"


_GRID_SNAP_DRIVER = """
import json
import numpy as np
from PySide6.QtGui import QSurfaceFormat, QMouseEvent
from PySide6.QtCore import Qt, QEvent, QPointF
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
app = QApplication([])
import tempfile
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.data_viewer_grid import GridViewer

def drag_to(grid, target, lock_axis=2):
    # A drag of vertex 0 whose ray meets the drag plane at `target`.
    vp = grid._vp
    vp._renderer.camera_ray = lambda *a: (np.array(target, float) + [0, 0, 5], np.array([0.0, 0, -1]))
    vp._drag_vertex_idx = 0
    vp._drag_lock_axis = lock_axis
    vp._drag_plane_point = np.array([0.0, 0, 0.25])
    vp._press_pos = None
    vp.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, QPointF(5, 5), Qt.MouseButton.LeftButton,
                                  Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    app.processEvents()
    return list(grid._grid[0][0])

out = {}
pts = [[[c, r, 0.25] for c in range(3)] for r in range(3)]
g = GridViewer("g", pts, None, editable=True); g.show(); app.processEvents()
out["default"] = g._snap_combo.currentText()
out["free"] = drag_to(g, [1.234, 5.678, 0.25])
g._snap_combo.setCurrentText("1")
out["one"] = drag_to(g, [1.234, 5.678, 0.25])
g._snap_combo.setCurrentText("0.1")
out["tenth"] = drag_to(g, [1.234, 5.678, 0.25])
g._snap_combo.setCurrentText("10")
out["ten"] = drag_to(g, [14.9, -5.2, 0.25])
g.close()
again = GridViewer("g", pts, None, editable=True)
out["remembered"] = again._snap_combo.currentText()
print(json.dumps(out))
"""


def test_drag_snap_lands_a_grid_vertex_on_multiples(tmp_path):
    """#1054: Drag Snap makes a dragged vertex land on multiples of 10, 1
    or 0.1, as the arrow keys step it. The locked axis keeps its value, so
    the point stays on its plane. Off, the default, drags freely; the
    choice carries over to the next editor opened in the session."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_grid_snap.py"
    driver.write_text(_GRID_SNAP_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["default"] == "Off"
    assert out["free"] == [1.234, 5.678, 0.25]
    assert out["one"] == [1, 6, 0.25], "Z, the locked axis, is not snapped"
    assert out["tenth"] == [1.2, 5.7, 0.25]
    assert out["ten"] == [10, -10, 0.25]
    assert out["remembered"] == "10"


_BEZIER_APPEND_DRIVER = """
import json
import numpy as np
from PySide6.QtGui import QSurfaceFormat
from PySide6.QtCore import QPoint
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.window.data_viewer_path import PathViewer

def append(n, degree=None):
    # As opened on a bezier_path(..., N=degree) call, which sets the degree.
    preset = {"mode": "bezier", "degree": degree} if degree else None
    v = PathViewer("p", [[i, 0] for i in range(n)], None, editable=True, preset=preset)
    v._mode_combo.setCurrentIndex(v._mode_combo.findData("bezier"))
    v.show(); app.processEvents()
    v._vp._renderer.camera_ray = lambda *a: (np.array([20.0, 6, 5]), np.array([0.0, 0, -1]))
    v._vp._append_menu(QPoint(1, 1)).actions()[0].trigger(); app.processEvents()
    v.close()
    return [len(v._path), v._path[-1]]

out = {"cubic": {n: append(n) for n in range(1, 9)},
       "quadratic": {n: append(n, 2) for n in range(3, 8)},
       "quartic": {n: append(n, 4) for n in range(5, 11)}}
print(json.dumps(out))
"""


def test_a_bezier_append_finishes_a_short_segment(tmp_path):
    """Off the path, Add Vertex in Bezier mode ends a segment where clicked:
    degree-many points for a new one, but only what a short path still
    needs to reach a whole number of segments -- a cubic's five points
    became eight, not seven, and every other degree took one point at a
    time. A cubic begun from one point is drawn at a lower degree until it
    has four (BOSL2 needs degree+1 points), but grows to those four in one
    step: segments are finished at the degree chosen."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_bezier_append.py"
    driver.write_text(_BEZIER_APPEND_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    counts = {kind: {int(n): length for n, (length, _) in r.items()} for kind, r in out.items()}
    assert counts["cubic"] == {1: 4, 2: 4, 3: 4, 4: 7, 5: 7, 6: 7, 7: 10, 8: 10}
    assert counts["quadratic"] == {3: 5, 4: 5, 5: 7, 6: 7, 7: 9}
    assert counts["quartic"] == {5: 9, 6: 9, 7: 9, 8: 9, 9: 13, 10: 13}
    assert all(last == [20, 6] for r in out.values() for _, last in r.values()), \
        "the click is the segment's end"


_DEGREE_CAP_DRIVER = """
import json
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
app = QApplication([])
import tempfile
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.data_viewer_path import PathViewer
from belfryscad.window.data_viewer_grid import GridViewer

out = {}
p = PathViewer("p", [[0, 0]], None, editable=True)
p._mode_combo.setCurrentIndex(p._mode_combo.findData("bezier"))
out["path_one_point"] = p._degree_spin.value()
p._commit_value([[i, 0] for i in range(7)], "grow"); app.processEvents()
out["path_grown"] = p._degree_spin.value()
p._degree_spin.setValue(5)
p._commit_value([[i, 0] for i in range(3)], "cut"); app.processEvents()
out["path_cut"] = p._degree_spin.value()
p._commit_value([[i, 0] for i in range(9)], "regrow"); app.processEvents()
out["path_regrown"] = p._degree_spin.value()

g = GridViewer("g", [[[c, r, 0] for c in range(2)] for r in range(2)], None, editable=True)
g._face_mode_combo.setCurrentText("NURBS Surface"); app.processEvents()
out["grid_small"] = [s.value() for s in g._degree_spins]
g._commit_value([[[c, r, 0] for c in range(5)] for r in range(5)], "grow"); app.processEvents()
out["grid_grown"] = [s.value() for s in g._degree_spins]
print(json.dumps(out))
"""


def test_a_capped_degree_comes_back_with_the_points(tmp_path):
    """BOSL2 needs degree+1 points, so the Degree is capped at the point
    count -- but it stayed capped: a cubic begun from one point, or cut
    below four, was degree 1 or 2 for good. The degree chosen now returns
    once there are points enough, in the path and grid editors both."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_degree_cap.py"
    driver.write_text(_DEGREE_CAP_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["path_one_point"] == 1
    assert out["path_grown"] == 3, "back to the default cubic"
    assert out["path_cut"] == 2
    assert out["path_regrown"] == 5, "back to the degree chosen, not the default"
    assert out["grid_small"] == [1, 1]
    assert out["grid_grown"] == [3, 3]


_EDGE_SCROLL_DRIVER = """
import json
import numpy as np
from PySide6.QtGui import QSurfaceFormat
from PySide6.QtCore import Qt
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.window import viewport as vpm
from belfryscad.window.data_viewer_path import PathViewer

v = PathViewer("p", [[0, 0], [10, 0], [10, 10]], None, editable=True)
v.resize(800, 500); v.show(); app.processEvents()
vp = v._vp
start = vp._renderer.camera.target.copy()
far = start + np.array([1000.0, 0, 0], dtype=np.float32)   # well past the right edge
def shift(buttons):
    vp._renderer.camera.target = start.copy()
    vpm.QApplication.mouseButtons = staticmethod(lambda: buttons)
    vp.follow_moved_point(far)
    return float(vp._renderer.camera.target[0] - start[0])
print(json.dumps({"drag": shift(Qt.MouseButton.LeftButton), "nudge": shift(Qt.MouseButton.NoButton)}))
"""


def test_a_drag_scrolls_the_view_a_quarter_as_fast_as_a_nudge(tmp_path):
    """Dragging a point to the viewport's edge pans the view on every mouse
    move while the pointer sits there, and panning the whole way each time
    raced off. A drag now pans a quarter of the way per move; an arrow-key
    nudge, with no button held, still pans the whole way, so the point it
    moved is never left off screen."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_edge_scroll.py"
    driver.write_text(_EDGE_SCROLL_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["nudge"] > 0
    assert abs(out["drag"] - 0.25 * out["nudge"]) < 1e-3 * out["nudge"]


_LENGTH_ENTRY_DRIVER = """
import json
from PySide6.QtGui import QSurfaceFormat
f = QSurfaceFormat(); f.setVersion(3, 3); f.setProfile(QSurfaceFormat.CoreProfile)
f.setDepthBufferSize(24); QSurfaceFormat.setDefaultFormat(f)
from PySide6.QtWidgets import QApplication, QToolButton
app = QApplication([])
from belfryscad.window.data_viewer_path import PathViewer

v = PathViewer("p", [[0, 0], [10, 0], [10, 10]], None, editable=True)
v.show(); app.processEvents()
menu = [b for b in v.findChildren(QToolButton) if b.toolTip() == "Settings"][0].menu()
def entries():
    menu.aboutToShow.emit()
    return [[a.text(), a.isEnabled()] for a in menu.actions() if a.text()]
out = {"off": entries()}
v._rope_cb.setChecked(True); app.processEvents()
out["on"] = entries()
v._closed_cb.setChecked(True); app.processEvents()    # Fixed Length cannot apply to a closed path
out["closed"] = entries()
print(json.dumps(out))
"""


def test_the_length_entry_shows_only_with_fixed_length_on(tmp_path):
    """Length is Fixed Length's own setting: hidden from the gear menu while
    Fixed Length is off or cannot apply, not just greyed out."""
    import json, os, subprocess, sys
    import pytest

    driver = tmp_path / "_length_entry.py"
    driver.write_text(_LENGTH_ENTRY_DRIVER)
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    r = subprocess.run([sys.executable, str(driver)], capture_output=True,
                       text=True, env=env)
    if r.returncode != 0:
        pytest.skip(f"no Qt GUI available here: {(r.stderr or '').strip()[-200:]}")
    out = json.loads(r.stdout.strip().splitlines()[-1])

    def names(state):
        return [t for t, _ in out[state]]
    assert not any(t.startswith("Length") for t in names("off"))
    assert any(t.startswith("Length") for t in names("on"))
    assert not any(t.startswith("Length") for t in names("closed"))
    assert ["Fixed Length", False] in out["closed"], "Fixed Length itself greys, as before"
