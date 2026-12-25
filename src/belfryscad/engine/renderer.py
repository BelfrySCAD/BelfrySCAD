"""
ModernGL mesh renderer: uploads geometry and draws it with a simple Phong shader.
"""
from __future__ import annotations
import math
import numpy as np
from typing import Optional

import moderngl as mgl
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter

from openscad_cpp_evaluator import ColoredBody

# What `#` looks like: transparent red, as the reference draws it. Both
# numbers are measured against it rather than picked. The hue is a true
# red, not the pink this was: over the default surface it lands on
# (218, 130, 130) against the reference's (247, 124, 124). The alpha
# matters because below about 0.4 the wash comes within a shade of the
# untouched colour and reads as no highlight at all -- which is how the
# old 0.35 went unnoticed once it was the only thing drawn.
_HIGHLIGHT_COLOR = (1.0, 0.20, 0.20, 0.55)

# What `%` looks like: a neutral grey ghost. Deliberately not the body's
# own colour -- scenery is there to be looked past, and tinting it with
# the live theme (or an explicit color()) made it read as part of the
# model rather than as a backdrop.
_BACKGROUND_COLOR = (0.62, 0.62, 0.62, 0.35)

# Blend RGB with standard alpha blending while keeping destination alpha
# untouched (1.0), so translucent passes do not punch holes in the
# framebuffer alpha on compositing display servers (Wayland).
_BLEND_KEEP_ALPHA = (mgl.SRC_ALPHA, mgl.ONE_MINUS_SRC_ALPHA, mgl.ZERO, mgl.ONE)

_VERT = """
#version 330 core
in vec3 in_position;
in vec3 in_normal;
in vec4 in_vcolor;
uniform mat4 mvp;
uniform mat4 model;
// Pulls a translucent pass towards the camera; see the `%` pass in paint().
uniform float depth_bias;
out vec3 v_normal;
out vec3 v_world_pos;
out vec4 v_vcolor;
void main() {
    vec4 world = model * vec4(in_position, 1.0);
    v_world_pos = world.xyz;
    v_normal = mat3(model) * in_normal;
    v_vcolor = in_vcolor;
    gl_Position = mvp * vec4(in_position, 1.0);
    gl_Position.z -= depth_bias * gl_Position.w;
}
"""

_FRAG = """
#version 330 core
in vec3 v_normal;
in vec3 v_world_pos;
in vec4 v_vcolor;
uniform vec4 object_color;
uniform vec3 light_dir;
uniform vec3 eye_pos;
uniform bool flat_preview;
// 0 for ordinary geometry, 1 for a translucent body being drawn as glass.
// A plain float rather than a bool so the two looks can be mixed between
// rather than branched on.
uniform float glass;
// The X-ray flashlight. `beam` is (centre x, centre y, radius) in DEVICE
// pixels, matching gl_FragCoord; `beam_pass` selects what this draw is for:
//   0  no torch -- draw everything, the ordinary path
//   1  opaque pass with the torch on -- drop what the beam covers, leaving
//      no depth there, so the torch pass below can layer into the hole
//   2  the torch pass itself -- draw ONLY what the beam covers, translucent

// Splitting it this way is what keeps the rest of the model fully opaque
// with correct depth: only the lit disc pays for blending.
uniform vec3 beam;
uniform int beam_pass;
uniform float beam_alpha;
// Fraction of the radius held at a flat beam_alpha before the climb to
// opaque begins. At the rim alpha reaches exactly 1.0, which redraws the
// opaque surface the first pass discarded, so the two meet seamlessly.
uniform float beam_plateau;
// Per-shell depth cue, precomputed on the CPU: 1.0 for the outermost shell,
// falling toward torch_depth_dim for the innermost. MULTIPLIED into the lit
// colour, never added -- the torch stacks many surfaces, so anything additive
// accumulates and blows out to white (which is what a specular highlight and
// then a Fresnel rim light each did here in turn). Multiplying can only
// darken, so depth stays readable however many layers overlap.
uniform float beam_dim;
// 1.0 only for the nearest face of the outermost shell -- the surface you
// would be looking at with the torch off. It both keeps the specular
// highlight and ramps toward opaque at the rim; everything deeper loses the
// highlight and fades out instead.
uniform float beam_spec;

out vec4 fragColor;
void main() {
    float beam_d = distance(gl_FragCoord.xy, beam.xy) / beam.z;
    if (beam_pass == 2 && beam_d >= 1.0) discard;
    // At a silhouette edge, a manifold solid's front- and back-facing
    // triangles converge to nearly the same screen depth -- floating-
    // point/MSAA-sample precision can then let a sliver of the
    // (farther) backface win the depth test over the (nearer)
    // frontface for a few edge pixels, showing up as a thin magenta
    // fringe on an otherwise perfectly manifold shape. Nudging backface
    // fragments very slightly farther away resolves that tie in the
    // frontface's favor without visibly affecting genuine backface
    // visibility (an actual hole/gap, or flat_preview's intentional
    // double-sided shading) anywhere but that razor-thin edge case.
    // GLSL requires gl_FragDepth to be written on *every* path once any
    // path writes it, or its value is undefined on the others -- so the
    // frontface path must also assign it (to the untouched default),
    // not just the backface path. (Writing gl_FragDepth disables early-Z
    // for this shader; an acceptable tradeoff here, not a hot per-pixel
    // path.)
    gl_FragDepth = gl_FragCoord.z + (gl_FrontFacing ? 0.0 : 0.000002);
    vec3 n = normalize(v_normal);
    // Magenta means "you are seeing inside a solid, which is a bug" --
    // except under the torch, where it is exactly what was asked for.
    // Under either beam, a visible backface is the point, not a bug.
    bool inverted = !gl_FrontFacing && !flat_preview && beam_pass != 2;
    // Flip on EVERY backface, inverted or not. The interpolated normal
    // points away from the viewer there, so leaving it alone lights the
    // surface as if from behind and the magenta comes out flat -- which is
    // what it used to do, by returning a constant before the lighting ran.
    // Shading it is what makes the shape of the hole readable, and it is
    // what the reference does too: OpenSCAD draws its backface pass as
    // ordinary lit geometry with the colour overridden
    // (ThrownTogetherRenderer.cc:218), not as an unlit constant.
    if (!gl_FrontFacing) n = -n;
    vec3 L = normalize(light_dir);
    float diff_key  = max(dot(n, L), 0.0);
    float diff_fill = max(dot(n, normalize(-light_dir * vec3(1.0, 1.0, 0.3))), 0.0);
    // in_vcolor defaults to (1,1,1,1) for ordinary single-color bodies, so
    // this multiply is a no-op there; multi-color CSG-merge bodies (see
    // ColoredBody.tri_colors) bake their real per-triangle color into
    // in_vcolor and use a neutral (1,1,1,1) object_color instead.
    vec3 col = inverted ? vec3(1.0, 0.0, 1.0) : object_color.rgb * v_vcolor.rgb;
    vec3 lit = 0.35 * col
             + 0.50 * diff_key  * col
             + 0.20 * diff_fill * col;

    vec3 V = normalize(eye_pos - v_world_pos);
    vec3 H = normalize(L + V);
    // Glass reads as a tighter, brighter highlight than a matte surface's.
    float spec = pow(max(dot(n, H), 0.0), mix(64.0, 120.0, glass))
               * mix(0.5, 1.15, glass);
    // Under the torch, only the outermost surface facing you keeps a
    // highlight. A specular term is a claim about a surface you are looking
    // AT, and it is additive -- on interior shells it both reads wrongly, as
    // shine on something buried, and accumulates across every layer the beam
    // stacks. The one surface that keeps it is the one that ramps back to
    // opaque at the rim, so the beam edge still matches its surroundings.
    lit += vec3(spec * (beam_pass == 2 ? beam_spec : 1.0));

    if (beam_pass == 2) lit *= beam_dim;

    // The inverted-normal cue stays opaque whatever the object's own alpha
    // is: it is a warning, and a warning you can see through is not one.
    float alpha = inverted ? 1.0 : object_color.a * v_vcolor.a;
    if (beam_pass == 2) {
        // Ramps back to alpha 1.0 at the rim, which is what makes the hole
        // the opaque pass cut invisible: the same surface is redrawn there
        // at full opacity, so the two meet seamlessly.
        // Everything drawn in this pass is hidden geometry, composited OVER
        // an outer surface that was never removed -- so the only thing that
        // varies across the rim is how strongly the hidden stuff shows, and
        // it simply fades to nothing. There is no boundary to hide.
        float t = clamp((beam_d - beam_plateau) / max(1.0 - beam_plateau, 1e-6),
                        0.0, 1.0);
        alpha = alpha * beam_alpha * (1.0 - t);
    }
    // Fresnel: a real pane reflects far more at a grazing angle than
    // face-on, which is what actually makes something read as glass rather
    // than as a flat wash of colour -- the silhouette and the far wall's
    // edges pick up a bright rim and go more opaque, while the face-on
    // centre is left alone. Deliberately zero at normal incidence
    // (dot(n,V)==1), so a flat face still composites to exactly the alpha
    // the script asked for and stays comparable with the reference.
    if (glass > 0.0) {
        float fres = pow(1.0 - max(dot(n, V), 0.0), 3.0);
        lit += vec3(0.30 * fres * glass);
        alpha = clamp(alpha + (1.0 - alpha) * fres * 0.6 * glass, 0.0, 1.0);
    }


    fragColor = vec4(lit, alpha);
}
"""

#: Gizmo size as a fraction of the camera distance, so the handles hold the
#: same apparent size however far out you are zoomed. Both the drawing and
#: the hit tests read it -- it lived as a bare 0.14 in four places, which is
#: how a handle and the region that picks it drift apart.
GIZMO_SCALE = 0.07

#: gizmo_type values for the extrude tools: 3 extrudes up from the shape,
#: 4 extrudes centred on it. Both draw and pick a single +Z arrow.
EXTRUDE_GIZMOS = (3, 4)

#: How thick the viewport draws a top-level 2D shape: thin enough to read as
#: the flat contour it is. OpenSCAD's preview uses 1 unit, and docs images
#: and headless renders keep that (the evaluator's default); only the
#: interactive viewport asks for this.
FLAT_PREVIEW_HEIGHT = 0.01

#: How much darker than the theme's object colour a face cut by an
#: uncoloured difference() tool is drawn (SceneRenderer.buffer_color).
CUT_FACE_SHADE = 0.6


_GIZMO_VERT = """
#version 330 core
in vec3 in_position;
in vec3 in_color;
uniform mat4 mvp;
out vec3 v_color;
void main() {
    gl_Position = mvp * vec4(in_position, 1.0);
    v_color = in_color;
}
"""

_GIZMO_FRAG = """
#version 330 core
in vec3 v_color;
out vec4 fragColor;
void main() {
    fragColor = vec4(v_color, 1.0);
}
"""

# Lines wider than 1 px, which core-profile GL on macOS does not draw at all
# (GL_ALIASED_LINE_WIDTH_RANGE is 1..1 there): each segment becomes a quad
# `width` device pixels across, built in screen space.
_WIDE_LINE_GEOM = """
#version 330 core
layout(lines) in;
layout(triangle_strip, max_vertices = 4) out;
in vec3 v_color[];
out vec3 g_color;
uniform vec2 viewport;
uniform float width;
void main() {
    vec4 p0 = gl_in[0].gl_Position;
    vec4 p1 = gl_in[1].gl_Position;
    vec2 d = (p1.xy / p1.w - p0.xy / p0.w) * viewport;
    vec2 n = length(d) > 0.0 ? normalize(vec2(-d.y, d.x)) : vec2(0.0, 1.0);
    vec2 off = n * width / viewport;
    g_color = v_color[0]; gl_Position = p0 + vec4(off * p0.w, 0.0, 0.0); EmitVertex();
    g_color = v_color[0]; gl_Position = p0 - vec4(off * p0.w, 0.0, 0.0); EmitVertex();
    g_color = v_color[1]; gl_Position = p1 + vec4(off * p1.w, 0.0, 0.0); EmitVertex();
    g_color = v_color[1]; gl_Position = p1 - vec4(off * p1.w, 0.0, 0.0); EmitVertex();
    EndPrimitive();
}
"""

_WIDE_LINE_FRAG = """
#version 330 core
in vec3 g_color;
out vec4 fragColor;
void main() {
    fragColor = vec4(g_color, 1.0);
}
"""

_EDGE_VERT = """
#version 330 core
in vec3 in_position;
uniform mat4 mvp;
// One colour for the whole body, so it is a uniform rather than a copy per
// vertex. That also lets it follow a live colour-theme change, which a
// value baked into the buffer at build time could not.
uniform vec3 edge_color;
out vec3 v_color;
void main() {
    gl_Position = mvp * vec4(in_position, 1.0);
    // Pull the line toward the viewer so it wins the depth test against the
    // surface it lies on, instead of pushing the SURFACE away with a
    // polygon offset. The offset was slope-scaled, and at a silhouette a
    // front face is nearly edge-on -- so it got shoved back past its own
    // backface, and the backface's magenta inverted-normal cue showed
    // through on a perfectly closed solid. A constant bias here has no
    // slope term, so it cannot do that.
    //
    // Scaled by w so it is a constant offset in NDC at any distance. Big
    // enough to beat depth-buffer quantisation on the coplanar line, small
    // enough that a line never shows through the far side of a solid.
    gl_Position.z -= 0.00001 * gl_Position.w;
    v_color = edge_color;
}
"""

_MARKER_VERT = """
#version 330 core
in vec3 in_position;
in vec3 in_normal;
in vec3 in_color;
uniform mat4 mvp;
out vec3 v_normal;
out vec3 v_world_pos;
out vec3 v_color;
void main() {
    v_world_pos = in_position;
    v_normal = in_normal;
    v_color = in_color;
    gl_Position = mvp * vec4(in_position, 1.0);
}
"""

# Phong-lit point markers (vertex/corner indicator polyhedra -- dodecahedra
# etc.) -- same lighting formula as _MESH_FRAG, but per-vertex in_color
# instead of a uniform object_color, since a single batched draw call can
# mix differently-colored markers (e.g. green "unselected" vs red/white
# blink toggle). No model matrix: marker geometry is already baked to
# world space at build time, same as _gizmo_prog's markers were.
_MARKER_FRAG = """
#version 330 core
in vec3 v_normal;
in vec3 v_world_pos;
in vec3 v_color;
uniform vec3 light_dir;
uniform vec3 eye_pos;
out vec4 fragColor;
void main() {
    vec3 n = normalize(v_normal);
    if (!gl_FrontFacing) {
        n = -n;
    }
    vec3 L = normalize(light_dir);
    float diff_key  = max(dot(n, L), 0.0);
    float diff_fill = max(dot(n, normalize(-light_dir * vec3(1.0, 1.0, 0.3))), 0.0);
    vec3 lit = 0.35 * v_color + 0.50 * diff_key * v_color + 0.20 * diff_fill * v_color;

    vec3 V = normalize(eye_pos - v_world_pos);
    vec3 H = normalize(L + V);
    float spec = pow(max(dot(n, H), 0.0), 64.0) * 0.5;
    lit += vec3(spec);

    fragColor = vec4(lit, 1.0);
}
"""

_LABEL_VERT = """
#version 330 core
in vec2 in_position;
in vec2 in_uv;
uniform mat4 mvp;
uniform vec3 center;
uniform vec3 right;
uniform vec3 up;
uniform vec2 half_size;
out vec2 v_uv;
void main() {
    vec3 world = center
        + right * (in_position.x * half_size.x)
        + up    * (in_position.y * half_size.y);
    gl_Position = mvp * vec4(world, 1.0);
    v_uv = in_uv;
}
"""

_LABEL_FRAG = """
#version 330 core
in vec2 v_uv;
uniform sampler2D tex;
out vec4 fragColor;
void main() {
    vec4 c = texture(tex, v_uv);
    // A label's texture is mostly empty -- the glyphs cover a fraction of
    // the quad. Skipping those texels outright is cheaper than blending
    // nothing over the framebuffer. What actually keeps a label from
    // cutting a hole in the ghost/highlight passes behind it is the depth
    // mask, not this; see _render_axis_labels.
    if (c.a < 0.01) discard;
    fragColor = c;
}
"""

# Anaglyph composite: each eye is rendered in full colour to its own
# texture, then this mixes them with one 3x3 matrix per eye
# (ANAGLYPH_MATRICES). The gray style puts the LEFT eye's brightness in red
# and the RIGHT eye's in green and blue. Brightness, not colour: a pure red part would
# otherwise be invisible to the cyan eye and a pure blue one to the red eye,
# and two images that different cannot be fused. Green and blue together
# suit red/cyan glasses as well as red/blue.
_ANAGLYPH_VERT = """
#version 330 core
in vec2 in_position;
out vec2 v_uv;
void main() {
    v_uv = in_position * 0.5 + 0.5;
    gl_Position = vec4(in_position, 0.0, 1.0);
}
"""

_ANAGLYPH_FRAG = """
#version 330 core
in vec2 v_uv;
uniform sampler2D left_eye;
uniform sampler2D right_eye;
out vec4 fragColor;
uniform mat3 left_mat;
uniform mat3 right_mat;
void main() {
    vec3 c = left_mat * texture(left_eye, v_uv).rgb + right_mat * texture(right_eye, v_uv).rgb;
    fragColor = vec4(clamp(c, 0.0, 1.0), 1.0);
}
"""

_LUMA = (0.299, 0.587, 0.114)
_ZERO = (0.0, 0.0, 0.0)

#: (left eye, right eye) matrices, rows = output R, G, B, for each anaglyph
#: style. "gray" is the brightness composite described above. "color" is
#: Eric Dubois' least-squares red/cyan matrices (the "optimized" anaglyph,
#: as ffmpeg's stereo3d `arcd`), applied to the gamma-encoded colours as
#: ffmpeg does: most of each eye's colour survives, with the least ghosting
#: of the colour methods. It needs red/CYAN glasses -- red/blue loses green.
#: Both map white to white and black to black, so the background stays put.
ANAGLYPH_MATRICES = {
    "gray": (np.array([_LUMA, _ZERO, _ZERO]), np.array([_ZERO, _LUMA, _LUMA])),
    "color": (np.array([[0.437, 0.449, 0.164],
                        [-0.062, -0.062, -0.024],
                        [-0.048, -0.050, -0.017]]),
              np.array([[-0.011, -0.032, -0.007],
                        [0.377, 0.761, 0.009],
                        [-0.026, -0.093, 1.234]])),
}


def anaglyph_matrices(camera) -> tuple[np.ndarray, np.ndarray]:
    """The (left, right) matrices to draw `camera`'s anaglyph with. The gray
    style draws each eye's brightness in that eye's calibrated colour; the
    defaults, pure red and cyan, give ANAGLYPH_MATRICES["gray"] exactly.
    The colour style is Dubois' fixed matrices, uncalibrated."""
    if camera.anaglyph_style != "gray":
        return ANAGLYPH_MATRICES[camera.anaglyph_style]
    return (np.outer(camera.anaglyph_left_rgb, _LUMA),
            np.outer(camera.anaglyph_right_rgb, _LUMA))


# Generic (no CSG model matrix, no flat_preview) mesh shader for raw geometry
# uploaded via SceneRenderer.upload_mesh — used by data viewers (VNF/Grid
# meshes) rather than evaluated ColoredBody scenes. Unlike `_VERT`/`_FRAG`
# (which show a hardcoded unlit magenta backface as an "inverted normal"
# CSG warning), this shader lights the backface with a caller-supplied
# `backface_color` — used as an orientation cue for arbitrary mesh data.
_MESH_VERT = """
#version 330 core
in vec3 in_position;
in vec3 in_normal;
uniform mat4 mvp;
out vec3 v_normal;
out vec3 v_world_pos;
void main() {
    v_world_pos = in_position;
    v_normal = in_normal;
    gl_Position = mvp * vec4(in_position, 1.0);
}
"""

_MESH_FRAG = """
#version 330 core
in vec3 v_normal;
in vec3 v_world_pos;
uniform vec4 object_color;
uniform vec4 backface_color;
uniform vec3 light_dir;
uniform vec3 eye_pos;
out vec4 fragColor;
void main() {
    // Same silhouette-edge depth-tie fix as _FRAG -- see its comment.
    // gl_FragDepth must be written on every path, not just the backface
    // one, or its value is undefined where the shader doesn't write it.
    gl_FragDepth = gl_FragCoord.z + (gl_FrontFacing ? 0.0 : 0.000002);
    vec3 n = normalize(v_normal);
    vec3 col;
    if (!gl_FrontFacing) {
        n = -n;
        col = backface_color.rgb;
    } else {
        col = object_color.rgb;
    }
    vec3 L = normalize(light_dir);
    float diff = max(dot(n, L), 0.0);
    float fill = max(dot(n, normalize(-light_dir * vec3(1.0, 1.0, 0.3))), 0.0);
    vec3 lit = 0.35 * col + 0.50 * diff * col + 0.20 * fill * col;
    vec3 V = normalize(eye_pos - v_world_pos);
    vec3 H = normalize(L + V);
    float spec = pow(max(dot(n, H), 0.0), 64.0) * 0.5;
    lit += vec3(spec);
    fragColor = vec4(lit, object_color.a);
}
"""



def as_rendered(bodies):
    """The bodies as OpenSCAD's Render (F6, `--render`) shows them: a `#`
    object is an ordinary solid, and the see-through copies of `#` boolean
    operands and every `%` object are gone -- exactly what an export writes.
    Preview, the default, draws them all (#884)."""
    from dataclasses import replace
    return [replace(b, role="normal") if b.role == "highlight" else b
            for b in bodies if b.role not in ("highlight_ghost", "background")]

class Camera:
    """Spherical-coordinate orbit camera."""

    DEFAULT_FOV = 22.5
    # How close the camera may get to its target. OpenSCAD zooms to about a
    # 1e-12 cube (#568); vertices are float32, which holds that near the
    # origin (the exponent reaches 1e-38) but not far from it -- a 1e-12
    # detail at x=100 is below float32's resolution there, in OpenSCAD too.
    MIN_DISTANCE = 1e-13

    #: Fraction of the viewport left empty on EACH side by the projection
    #: fit (`_frame_bounds_projected`), so a fitted model has some air
    #: around it instead of touching the edge. Only that fit reads it --
    #: the bounding-sphere path keeps exact `radius/sin(fov/2)` reference
    #: parity, because every docsgen image depends on that distance.
    FIT_MARGIN = 0.10

    def __init__(self):
        self.azimuth = 295.0
        self.elevation = 35.0
        self.roll = 0.0
        self.distance = 50.0
        self.target = np.array([0.0, 0.0, 0.0], dtype=np.float32)
        # (bb_min, bb_max) of what is drawn, for the clip planes; None until
        # a scene is framed (frame_bounds / Viewport.frame_scene).
        self.scene_bounds = None
        self.fov = self.DEFAULT_FOV
        self.orthographic = False
        self.stereo = False              # side by side: cross-eyed, or
        self.wall_eyed = False           # ...wall-eyed (eyes not swapped)
        self.anaglyph = False            # red/blue, full width (never both)
        self.anaglyph_style = "gray"     # a key of ANAGLYPH_MATRICES
        # The colours each eye's brightness is drawn in (grayscale style),
        # set by Preferences > Viewport > Calibrate Anaglyph Colors.
        self.anaglyph_left_rgb = (1.0, 0.0, 0.0)
        self.anaglyph_right_rgb = (0.0, 1.0, 1.0)
        self.viewer_ipd = 65.0           # mm — interpupillary distance
        self.viewer_screen_dist = 600.0  # mm — eye-to-screen distance
        self.stereo_depth_scale = 0.75   # comfort trim (1.0 = geometrically correct)
        self.screen_dpi = 96.0           # physical DPI, updated from QScreen at pref-apply

    def _natural_up(self) -> np.ndarray:
        """Screen-up with no roll: the direction the eye moves as elevation
        rises. World up projected onto the view plane for |elevation| < 90,
        but defined at the poles too (it follows the azimuth there, so a
        $vpr of [0, 0, 45] turns the top view as OpenSCAD's does) and
        pointing DOWN once elevation passes a pole -- dragging over the top
        leaves the model upside down rather than flipping it upright, as
        OpenSCAD's unclamped $vpr does (#953)."""
        az = math.radians(self.azimuth)
        el = math.radians(self.elevation)
        return np.array([-math.sin(el) * math.cos(az),
                         -math.sin(el) * math.sin(az),
                         math.cos(el)], dtype=np.float32)

    def _rolled_up(self, forward: np.ndarray) -> np.ndarray:
        """_natural_up() rotated by self.roll (degrees) around the current
        view direction -- lets the "Orbit" drag mode tilt the horizon
        freely. Eye position stays purely spherical (azimuth/elevation/
        distance); roll only ever affects the up vector fed into _look_at."""
        up = self._natural_up()
        if not self.roll:
            return up
        norm = np.linalg.norm(forward)
        if norm <= 0:
            return up
        return _rotate_around_axis(up, forward / norm, math.radians(self.roll))

    def orbit_free(self, dx_deg: float, dy_deg: float) -> None:
        """True trackball/arcball rotation for the "Orbit" drag mode
        (Shift+drag) -- unlike azimuth/elevation drag (Turntable mode,
        always relative to the fixed world-up), this rotates the camera
        around ITS OWN current up/right axes, determined fresh each call:
        dx_deg rotates the eye around the current up ("vertical") axis,
        dy_deg rotates it around the current right ("horizontal") axis,
        target stays fixed (centered) throughout. Successive calls compose
        in the camera's own local frame, and there's no elevation clamp --
        the view can tumble all the way through either pole with no
        gimbal-style jump, unlike Turntable mode's azimuth/elevation.

        azimuth/elevation/roll are re-derived from the resulting
        orientation afterward (see _set_from_eye_and_up) so every other
        consumer (view presets, $vpr, zoom-to-point, Turntable dragging
        picking back up afterward) keeps reading/writing the same three
        fields unchanged -- Orbit mode is a different *update rule* for
        the same state, not a separate camera representation."""
        eye = self.eye_position()
        offset = eye - self.target
        distance = float(np.linalg.norm(offset))
        if distance <= 0:          # not 1e-9: the camera may be closer than that (#568)
            return
        forward = -offset / distance  # target - eye, normalized
        up = self._rolled_up(forward)
        right = np.cross(forward, up)
        r_len = np.linalg.norm(right)
        if r_len < 1e-8:
            right = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        else:
            right = right / r_len
        true_up = np.cross(right, forward)

        offset = _rotate_around_axis(offset, true_up, math.radians(dx_deg))
        offset = _rotate_around_axis(offset, right, math.radians(dy_deg))
        new_up = _rotate_around_axis(true_up, right, math.radians(dy_deg))

        self._set_from_eye_and_up(self.target + offset, new_up)

    def _set_from_eye_and_up(self, eye: np.ndarray, up: np.ndarray) -> None:
        """Back-computes azimuth/elevation/distance/roll from an explicit
        eye position + up vector -- the inverse of eye_position()/
        _rolled_up(), used by orbit_free() to fold a free trackball
        rotation back into this camera's normal (az/el/roll) state."""
        offset = eye - self.target
        distance = float(np.linalg.norm(offset))
        if distance <= 0:
            return
        self.distance = distance
        d = offset / distance
        self.elevation = math.degrees(math.asin(max(-1.0, min(1.0, float(d[2])))))
        self.azimuth = math.degrees(math.atan2(float(d[1]), float(d[0])))

        forward = -d
        natural_up = self._natural_up()

        up_len = np.linalg.norm(up)
        if up_len < 1e-9:
            return
        up_norm = up / up_len
        cos_t = float(np.dot(natural_up, up_norm))
        sin_t = float(np.dot(np.cross(natural_up, up_norm), forward))
        self.roll = math.degrees(math.atan2(sin_t, cos_t))

    def view_matrix(self) -> np.ndarray:
        eye = self.eye_position()
        up = self._rolled_up(self.target - eye)
        return _look_at(eye, self.target, up)

    def clip_planes(self) -> tuple[float, float]:
        """(near, far), scaled to self.distance rather than fixed constants.

        frame_bounds() sets distance proportional to the framed object's
        radius (same distance-scaling heuristic _render_axes/_axis_extent
        use for tick/axis extent) -- a fixed far=10000 clipped large or elongated
        models once that pushed the camera far enough away to fit them at
        the default FOV: cylinder(h=3500, d=1000) needs distance~10438 to
        fit at fov=22.5, already past far=10000, silently clipping
        whichever end of the cylinder was farther from the eye (and
        varying with zoom, since that changes distance).

        far grows with distance so the whole framed object stays in view;
        near grows proportionally (same far/near ratio as the original
        10000/0.1 = 100000) rather than staying fixed, since holding it
        fixed while far grows would only worsen depth-buffer precision for
        large scenes on top of the clipping bug. Floors at the original
        constants, so typical/small scenes are completely unaffected."""
        if self.scene_bounds is None:
            far = max(10000.0, self.distance * 3.0)
            near = max(0.1, far / 100000.0)
            return near, far
        # With the scene known, bracket what is actually there, as OpenSCAD
        # does: the model's bounding sphere, and the axes, which run
        # _axis_extent() past the target (_axis_halves). Fixed floors (near >= 0.1) clipped
        # everything once the camera came closer than that, which is what
        # stopped zooming at ~0.0005 (#568); the ratio is also far tighter
        # than 1e5 at ordinary zoom, which only helps depth precision.
        eye = self.eye_position().astype(np.float64)
        lo, hi = (np.asarray(b, dtype=np.float64) for b in self.scene_bounds)
        center, radius = (lo + hi) / 2, float(np.linalg.norm(hi - lo)) / 2
        to_center = float(np.linalg.norm(eye - center))
        far = 1.05 * max(to_center + radius,
                         self.distance + float(np.linalg.norm(self.target)) + _axis_extent(self),
                         self.distance * 3.0)
        # Inside the scene's bounding sphere the bracket gives nothing, so the
        # floor decides. It follows the orbit distance, as OpenSCAD's does
        # (0.1 * dist; ours clips less): a floor of far * 1e-7 left a 1e7
        # ratio whose depth step at the model was ~40mm, so a big flat
        # square under a 50mm model turned it to confetti on zooming in
        # (#663). Distance-relative, so a 1e-12 model still works (#568).
        near = max(0.9 * (to_center - radius), 0.01 * self.distance)
        return near, far

    def projection_matrix(self, aspect: float) -> np.ndarray:
        near, far = self.clip_planes()
        if self.orthographic:
            half_h = self.distance * math.tan(math.radians(self.fov / 2))
            return _ortho(half_h * aspect, half_h, -far, far)
        return _perspective(math.radians(self.fov), aspect, near, far)

    def eye_position(self) -> np.ndarray:
        az = math.radians(self.azimuth)
        el = math.radians(self.elevation)
        return self.target + self.distance * np.array([
            math.cos(el) * math.cos(az),
            math.cos(el) * math.sin(az),
            math.sin(el),
        ], dtype=np.float32)

    def zoom_to_point(self, ray_origin: np.ndarray, ray_dir: np.ndarray,
                       factor: float, min_distance: float = MIN_DISTANCE) -> None:
        """Dolly by `factor`, keeping the world point under (ray_origin,
        ray_dir) -- typically a cursor's camera_ray() -- fixed on screen
        (standard scroll-to-cursor zoom) instead of dollying toward target.

        Finds that point via ray/plane intersection against the current
        focal plane (through target, perpendicular to the view direction)
        rather than raycasting actual geometry, so it works the same over
        empty space as over a model. Must take the ray's own per-pixel
        origin, not a single eye_position() point: that's only valid for
        perspective, where rays diverge from one eye point -- in
        orthographic mode rays are parallel (all share one direction) but
        originate from different points across the frustum, so a
        single-origin assumption silently collapses every pixel's hit
        point onto the same spot (target, in fact -- verified by a prior
        buggy version of this method).

        Once `hit` is found, scale the vector from it to both eye and
        target by the same factor -- the standard "zoom toward a fixed
        point" identity for an orbit camera (eye = target -
        forward*distance): scaling (target - hit) and distance by the
        same factor reproduces scaling (eye - hit) by that factor too, so
        the ray from the new eye through the cursor still passes through
        hit."""
        new_distance = max(min_distance, self.distance * factor)
        az, el = math.radians(self.azimuth), math.radians(self.elevation)
        forward = -np.array([
            math.cos(el) * math.cos(az),
            math.cos(el) * math.sin(az),
            math.sin(el),
        ], dtype=np.float32)
        denom = float(np.dot(ray_dir, forward))
        if abs(denom) < 1e-6:
            self.distance = new_distance
            return
        t = float(np.dot(self.target - ray_origin, forward)) / denom
        hit = ray_origin + ray_dir * t
        self.target = hit + (self.target - hit) * (new_distance / self.distance)
        self.distance = new_distance

    def stereo_view_matrices(
        self, half_vp_w: int, vp_h: int, behind_screen: bool = False
    ) -> tuple[np.ndarray, np.ndarray]:
        """(left_panel_view, right_panel_view) for cross-eye stereo.

        Cross-eye: left panel = right eye, right panel = left eye.
        Both cameras toe-in toward the same point, which is what sits AT the
        screen: nearer comes out of it, farther goes into it. That point is
        the target, or with `behind_screen` the front of the model's bounding
        box (see `_depth_span`), so the whole model sits behind the screen
        like a view through a window -- its edges are never cut off by the
        window frame while appearing in front of it, which is what makes an
        anaglyph hard to fuse.

        Eye separation is computed from physical viewer measurements:
          stereo_fraction = (IPD / screen_dist)
                          × (physical_half_fov_h / rendered_half_fov_h)
                          × depth_scale
        This gives ~3–5 % of camera distance for typical desktop setups.
        """
        if half_vp_w <= 0 or vp_h <= 0:
            v = self.view_matrix()
            return v, v
        rendered_half_fov_h = math.atan(
            math.tan(math.radians(self.fov / 2)) * half_vp_w / vp_h
        )
        physical_half_fov_h = math.atan(
            (half_vp_w * 25.4 / self.screen_dpi) / (2.0 * self.viewer_screen_dist)
        )
        stereo_eye_sep = (
            (self.viewer_ipd / self.viewer_screen_dist)
            * (physical_half_fov_h / rendered_half_fov_h)
            * self.stereo_depth_scale
        )
        view = self.view_matrix()
        right_vec = view[0, :3].astype(np.float32)
        eye = self.eye_position()
        # The VIEW's up, not world-up: each eye's look-at took world-up
        # against its own toed-in direction, and near a pole (Top, Bottom)
        # the toe-in is most of that direction's horizontal part, so each
        # eye rolled up to 90 degrees off the view. The view's up is square
        # to its direction and so never close to either eye's, and sharing
        # it leaves the two images no vertical offset anywhere.
        up = view[1, :3].astype(np.float32)
        focus = self.target
        half = self.distance * stereo_eye_sep * 0.5
        span = self._depth_span() if behind_screen else None
        if span is not None:
            front, back, center, radius = span
            fwd = (self.target - eye) / self.distance
            focus = (eye + fwd * front).astype(np.float32)
            # What a zoom should do to the depth: magnify it with the model,
            # no more. Separation in proportion to the distance to the
            # screen (the model's front), as a viewer's eyes are to theirs,
            # does that while the model is small in the view. Close up, the
            # back of the model is many times farther than its front and the
            # disparity kept climbing (6x for an 8x zoom on a cube, and the
            # model had long since overflowed the view). So once the model
            # is wider than the view, separation shrinks to hold the back's
            # disparity where it was at that point. Scaled by the camera's
            # distance, as it first was, depth grew 16x for that 8x zoom.
            s = 1.0 / math.tan(rendered_half_fov_h)          # NDC x per unit, at unit depth
            overflow = min(1.0, center / (radius * s))       # < 1 once wider than the view
            half = 0.5 * stereo_eye_sep * min(front, front * back / center * overflow)
        right_eye = _look_at(eye + right_vec * half, focus, up)
        left_eye  = _look_at(eye - right_vec * half, focus, up)
        return right_eye, left_eye  # left panel = right eye (cross-eye)

    def _depth_span(self) -> tuple[float, float, float, float] | None:
        """(front, back, center, radius) of scene_bounds along the view: the
        distances to its nearest and farthest corners and to its centre, and
        its bounding radius. None with no scene, or with the eye inside it
        (there is no front to put at the screen then). The box's nearest
        corner is at or in front of the nearest surface, so the model lands
        just behind the screen, never through it."""
        if self.scene_bounds is None or self.distance <= 0:
            return None
        lo, hi = (np.asarray(b, dtype=np.float64) for b in self.scene_bounds)
        eye = self.eye_position().astype(np.float64)
        fwd = (self.target.astype(np.float64) - eye) / self.distance
        corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1])
                            for z in (lo[2], hi[2])])
        depths = (corners - eye) @ fwd
        front, back = float(depths.min()), float(depths.max())
        if front <= 0:
            return None
        center = (lo + hi) / 2
        return front, back, float(np.linalg.norm(center - eye)), float(np.linalg.norm(hi - lo)) / 2

    def frame_bounds(self, bb_min: np.ndarray, bb_max: np.ndarray,
                      aspect: float | None = None):
        """Fit the bounding sphere, the way the reference's own viewAll does.

        With `aspect` (viewport width/height) given, fits the model's
        PROJECTION in the current orientation instead -- see
        `_frame_bounds_projected`. Without it, the bounding-sphere fit
        below, which is what `--viewall` and every docsgen image must keep
        using: its distance is deliberately identical to OpenSCAD's and was
        measured against it.

        `radius / sin(fov/2)` is the exact distance at which a sphere of that
        radius fills the view cone -- no fudge factor needed, and `sin` is
        already more generous than `tan` (which fits only the sphere's centre
        plane). This was `radius / tan(fov/2) * 1.1`, which sits
        `1.1 * cos(fov/2)` = 7.9% further out at the default 22.5 fov, so
        every `--viewall` docs image came out 7% smaller than the published
        one. Measured against OpenSCAD before the change: 0.928 on two
        different examples, against the 1/1.0789 this predicts.

        Camera::viewAll also adds the distance from the camera target to the
        bbox centre, which is zero here -- `target` is set to that centre on
        the line above, exactly as its `autocenter` branch does.
        """
        center = (bb_min + bb_max) / 2
        self.target = center.astype(np.float32)
        self.scene_bounds = (np.array(bb_min, dtype=np.float64), np.array(bb_max, dtype=np.float64))
        if aspect is not None and aspect > 0:
            self._frame_bounds_projected(bb_min, bb_max, aspect)
            return
        radius = np.linalg.norm(bb_max - bb_min) / 2
        # Only an empty or single-point model falls back to 1: a floor of 1
        # framed a 1e-6 part as an invisible speck (#568).
        need = radius / math.sin(math.radians(self.fov / 2))
        self.distance = max(need, self.MIN_DISTANCE) if need > 0 else 1.0

    def _frame_bounds_projected(self, bb_min: np.ndarray, bb_max: np.ndarray,
                                 aspect: float) -> None:
        """Fit what the model actually covers on screen right now.

        The bounding-sphere fit is orientation-independent by construction:
        it uses the bbox DIAGONAL, so it frames the model as if it might be
        rotated to any angle. For a compact model that is barely different
        from fitting the projection, which is why it went unnoticed. For a
        high-aspect-ratio one it is badly wrong -- `cube([2,2,200])` viewed
        down Z is a 2x2 square, and the sphere fit backs off to distance
        ~513 to accommodate a 200-long axis pointing straight at the eye.
        The thing you are looking at ends up a speck (issue #518).

        Here each bbox corner is projected onto the camera basis and asked
        what distance it needs to stay inside the frustum, and the largest
        answer wins. `fov` is VERTICAL (see projection_matrix ->
        _perspective), so the horizontal half-angle is `aspect` times the
        vertical tangent. `FIT_MARGIN` of the viewport is kept clear on each
        side, so the model has air around it rather than touching the edge.

        Deliberately a departure from OpenSCAD, whose View All behaves like
        the sphere fit. The reporter noticed and said so; this is the
        divergence they asked for. `--viewall` and docsgen do NOT come
        through here -- they call frame_bounds with no aspect and keep exact
        reference parity, because every published example image depends on
        that distance.
        """
        center = ((bb_min + bb_max) / 2).astype(np.float64)
        # Basis from the CURRENT orientation. Direction depends only on
        # azimuth/elevation/roll, never on distance, so it is safe to read
        # before distance is solved for.
        eye = self.eye_position().astype(np.float64)
        fwd = eye - center                      # camera-ward, so +z is toward the eye
        norm = np.linalg.norm(fwd)
        if norm < 1e-9:
            fwd = np.array([1.0, 0.0, 0.0])
        else:
            fwd = fwd / norm
        up_world = self._rolled_up(-fwd).astype(np.float64)
        right = np.cross(-fwd, up_world)
        rnorm = np.linalg.norm(right)
        if rnorm < 1e-9:
            # Looking straight along world up: any perpendicular will do.
            right = np.array([1.0, 0.0, 0.0])
        else:
            right = right / rnorm
        up = np.cross(right, -fwd)

        # Shrink the frustum by the margin rather than scaling the answer
        # afterwards: in perspective the depth term below is an absolute
        # offset along the view axis, so multiplying the final distance
        # would pad the depth too and overshoot for a deep model.
        usable = 1.0 - 2.0 * self.FIT_MARGIN
        tan_v = math.tan(math.radians(self.fov / 2)) * usable
        tan_h = tan_v * aspect
        if tan_v <= 0 or tan_h <= 0:
            return
        need = 0.0
        for cx in (bb_min[0], bb_max[0]):
            for cy in (bb_min[1], bb_max[1]):
                for cz in (bb_min[2], bb_max[2]):
                    d = np.array([cx, cy, cz], dtype=np.float64) - center
                    x, y = float(np.dot(d, right)), float(np.dot(d, up))
                    # Toward the eye is positive, so a corner nearer the
                    # camera needs MORE distance to stay in frame.
                    toward = float(np.dot(d, fwd))
                    if self.orthographic:
                        # No perspective divide: the ortho half-height is
                        # distance * tan(fov/2) flat (projection_matrix),
                        # so depth does not enter.
                        need = max(need, abs(y) / tan_v, abs(x) / tan_h)
                    else:
                        need = max(need,
                                   abs(y) / tan_v + toward,
                                   abs(x) / tan_h + toward)
        self.distance = max(need, self.MIN_DISTANCE) if need > 0 else 1.0


def _axis_extent(camera: Camera) -> float:
    """World-space half-length used for both the drawn axis-line extent and
    the target tick/label density (_nice_spacings' raw = L / 15). Scaled by
    fov as well as distance -- previously distance-only (a flat `* 2.5`),
    so narrowing fov (Shift+wheel optical zoom-in, distance unchanged) left
    tick spacing unchanged in world-space while showing far fewer ticks on
    screen, and widening fov left the view looking sparse. Dividing by
    tan(DEFAULT_FOV/2) keeps this identical to the old flat formula at the
    default fov, so typical (never-zoomed-via-fov) views are unaffected."""
    return (camera.distance * math.tan(math.radians(camera.fov / 2))
            / math.tan(math.radians(Camera.DEFAULT_FOV / 2)) * 2.5)


def _axis_density(camera: Camera) -> tuple[list[bool], list[int]]:
    """Per-axis (end_on, stride), shared by SceneRenderer's tick-mark and
    label rendering (`_render_axes`/`_axis_tick_world_points`). end_on[ai]
    is the hard cutoff: axis within 5 degrees of pointing straight at/away
    from the camera, ticks/labels fully suppressed. stride[ai] is how many
    ticks to skip between each rendered one (1 = show all), growing as the
    axis's foreshortening (its apparent on-screen length per world unit)
    shrinks approaching that cutoff -- otherwise evenly-spaced-in-world
    ticks/labels crowd into an ever-smaller on-screen span and start
    overlapping well before the hard cutoff kicks in.

    view_dir[ai] is the cosine of the angle between the view direction and
    world axis ai (since that axis's unit vector has a single 1 in
    position ai, the dot product is just that component). Foreshortening
    -- the fraction of the axis's world-length that's visible on screen --
    is sin of that same angle, i.e. sqrt(1 - view_dir[ai]**2): 1 when the
    axis lies broadside in the view plane (no thinning), 0 as it swings
    end-on. stride is snapped to a power of two so the visible subset
    nests as the camera rotates (every 4th-tick set is a subset of
    every-2nd, a subset of every tick) instead of jumping to an unrelated
    set of ticks each frame."""
    eye = camera.eye_position().astype(np.float64)
    view_dir = eye - np.asarray(camera.target, dtype=np.float64)
    view_norm = np.linalg.norm(view_dir)
    end_on = [False, False, False]
    stride = [1, 1, 1]
    if view_norm > 0:
        view_dir /= view_norm
        for ai in range(3):
            c = abs(view_dir[ai])
            if c > math.cos(math.radians(5.0)):
                end_on[ai] = True
                continue
            foreshorten = math.sqrt(max(0.0, 1.0 - c * c))
            raw = 0.5 / foreshorten  # halved -- doubles density vs. a plain 1/foreshorten stride
            if raw > 1.0:
                stride[ai] = 2 ** max(0, round(math.log2(raw)))
    return end_on, stride


def _axis_halves(camera: Camera, L: float, ai: int) -> list[tuple[float, float, float]]:
    """(sign, start, end) for each half of axis `ai` worth drawing: the
    stretch within L of the camera's target along that axis, as distances
    from the origin. Drawn from the origin out to L instead, an axis ended
    short of a view zoomed in far along it -- zooming toward the pointer
    moves the target -- and the view showed nothing at all (#984). With the
    target at the origin this is 0..L each way, as it always was."""
    c = float(camera.target[ai])
    lo, hi = c - L, c + L
    halves = []
    if hi > 0.0:
        halves.append((1.0, max(0.0, lo), hi))
    if lo < 0.0:
        halves.append((-1.0, max(0.0, -hi), -lo))
    return halves


def _clip_to_view(mvp, ai: int, sign: float, start: float, end: float,
                  w_min: float, margin: float = 1.1):
    """The part start..end of axis half `sign` along `ai` that lies in front
    of the camera and on screen, as (start, end), or None if none does.

    The near plane is NOT one of the limits. It sits just in front of the
    model (Camera.clip_planes keeps it there for depth precision), so an
    axis swung toward the viewer crossed it while still mid-screen and was
    cut off there. The axes are drawn with depth clamping instead
    (_render_axes), so this keeps only what is in front of the eye (clip w
    at least `w_min`) and within the frustum's sides widened by `margin`,
    which lets the line run just off the edge. No piece is ever behind the
    eye or projected far off screen, which software GL can drop.

    Clip space is linear along the axis: c(t) = a + t*b, and each limit is a
    linear inequality in t (Cyrus-Beck)."""
    m = np.asarray(mvp, dtype=np.float64)
    a, b = m[:, 3], sign * m[:, ai]
    lo, hi = start, end
    limits = (                      # (f0, f1): f0 + t*f1 >= 0
        (margin * a[3] - a[0], margin * b[3] - b[0]),
        (margin * a[3] + a[0], margin * b[3] + b[0]),
        (margin * a[3] - a[1], margin * b[3] - b[1]),
        (margin * a[3] + a[1], margin * b[3] + b[1]),
        (a[3] - a[2], b[3] - b[2]),                 # far plane
        (a[3] - w_min, b[3]),                       # in front of the eye
    )
    for f0, f1 in limits:
        if abs(f1) < 1e-15:
            if f0 < 0:
                return None
            continue
        t = -f0 / f1
        if f1 > 0:
            lo = max(lo, t)
        else:
            hi = min(hi, t)
        if lo >= hi:
            return None
    return lo, hi


def _axis_spans(L: float, seg: float, start: float = 0.0) -> list[tuple[float, float]]:
    """One axis half, start..L, as consecutive (start, end) spans of at most
    `seg` -- the pieces `_render_axes` draws instead of a single long line.

    A single 0..L line is what the geometry is, and a GPU draws it. Apple's
    Software Renderer does not: GitHub's macOS runners have no GPU, that is
    what builds BOSL2's wiki images, and L is ~2.5x the camera distance, so
    an axis' far end lands several screens outside the frustum -- the Y axis
    in cube()'s second example reached ndc y +5.7. That renderer drops the
    whole primitive rather than clipping it, which left an axis with no line
    but a full set of tick marks: ticks are separate short primitives in the
    same draw call, well inside the view, so they were drawn. Confirmed both
    ways on a macos-latest runner.

    Splitting keeps every primitive near the view, so nothing depends on how
    a rasteriser treats a far out-of-range endpoint. It also puts an axis on
    the same footing as its own ticks: depth interpolated across a 0..L span
    and across a few-pixel tick disagree in the low bits where they meet,
    the same z-fighting the XY grid avoids by drawing with depth writes off.

    seg <= 0 (no sensible tick spacing to divide by) yields the single
    0..L span, i.e. exactly the old behaviour.
    """
    if not (seg > 0.0) or L <= start:
        return [(start, L)] if L > start else []
    spans = []
    t = start
    while t < L * (1 - 1e-9):   # relative: an absolute 1e-9 drew no axis at L < 1e-9 (#568)
        t_next = min(t + seg, L)
        spans.append((t, t_next))
        t = t_next
    return spans


def _tick_is_drawn(k: int, major_steps: int, end_on: bool, stride: int) -> bool:
    """Whether _render_axes draws the tick at minor-spacing index k (1, 2,
    3, ...). At the hard end-on cutoff, only major ticks draw (unchanged
    long-standing behavior: majors always show, even dead-on end-on).
    Below that cutoff, the stride filter applies uniformly to major AND
    minor ticks alike -- exempting majors there (as the hard cutoff does)
    would let an every-major-step tick land arbitrarily close to a kept
    minor tick, since major_steps and stride aren't related, producing
    visibly inconsistent gaps between consecutive drawn ticks. Requiring
    just k % stride == 0 keeps the drawn set a strict, evenly-spaced
    arithmetic subsequence regardless of where major_steps falls."""
    is_major = (k % major_steps == 0)
    if end_on:
        return is_major
    return k % stride == 0


def _release_buffer(buf) -> None:
    for gl in (buf.vao, buf.vbo, buf.ibo, buf.edge_vao, buf.edge_vbo):
        if gl is not None:
            gl.release()


class MeshBuffer:
    def __init__(self, ctx: mgl.Context, vbo: mgl.Buffer, ibo: Optional[mgl.Buffer],
                 vao: mgl.VertexArray, num_indices: int, color: tuple,
                 cpu_v0: np.ndarray, cpu_v1: np.ndarray, cpu_v2: np.ndarray,
                 program: mgl.Program,
                 tri_ids: Optional[np.ndarray] = None,
                 backface_color: Optional[tuple] = None,
                 edge_vbo: Optional[mgl.Buffer] = None,
                 edge_vao: Optional[mgl.VertexArray] = None,
                 flat_preview: bool = False,
                 role: str = "normal",
                 uses_vertex_color: bool = False,
                 tri_colors: Optional[np.ndarray] = None):
        self.ctx = ctx
        self.vbo = vbo
        self.ibo = ibo
        self.vao = vao
        self.num_indices = num_indices
        self.color = color
        self.cpu_v0 = cpu_v0
        self.cpu_v1 = cpu_v1
        self.cpu_v2 = cpu_v2
        self.program = program
        self.backface_color = backface_color
        # tri_ids/original_ids drive CSG selection/ray_cast picking; buffers
        # uploaded via SceneRenderer.upload_mesh (data viewers) with no
        # tri_ids default to an all-zero id per triangle.
        self.tri_ids = tri_ids if tri_ids is not None else np.zeros(len(cpu_v0), dtype=np.int32)
        self.original_ids: set[int] = set(int(x) for x in self.tri_ids)
        self.edge_vbo = edge_vbo
        self.edge_vao = edge_vao
        #: Boundary shells, for the X-ray flashlight. None until built; see
        #: SceneRenderer._ensure_shells. Lazy for the same reason the edge
        #: buffer is: the torch is off by default and most bodies are a
        #: single shell, for which this buys nothing.
        self.shells: Optional[list] = None
        #: Per-triangle RGBA, when this buffer carries its colour in the
        #: vertex stream rather than in a uniform (uses_vertex_color). Kept
        #: because a shell VAO has to rebuild that stream: filling it with
        #: ones instead renders a multi-coloured body as flat grey, since
        #: object_color is a neutral for these buffers by design.
        self.tri_colors = tri_colors
        self.flat_preview = flat_preview
        self.role = role
        # True for a buffer built from ColoredBody.tri_colors (a multi-color
        # CSG merge) -- its per-vertex color already carries the real,
        # resolved RGBA, so paint() must force the object_color uniform's
        # alpha to 1.0 (a pure multiplicative identity) rather than letting
        # the buf.color bucketing value (a dummy opaque/translucent marker,
        # see _upload_body) leak into the actual blend.
        self.uses_vertex_color = uses_vertex_color
        #: Faces a difference() cut, from an uncoloured tool: drawn in a
        #: shade of the live theme's colour (SceneRenderer.buffer_color).
        self.theme_cut = False


class LineBuffer:
    """A raw line-segment VBO/VAO uploaded via `SceneRenderer.upload_lines`;
    `wide_vao` draws the same data through the wide-line program."""
    def __init__(self, vbo: mgl.Buffer, vao: mgl.VertexArray, wide_vao=None):
        self.vbo = vbo
        self.vao = vao
        self.wide_vao = wide_vao


class PointBuffer:
    """A raw point-marker (pre-tessellated, e.g. dodecahedra) VBO/VAO
    uploaded via `SceneRenderer.upload_points`, phong-lit via `_marker_prog`."""
    def __init__(self, vbo: mgl.Buffer, vao: mgl.VertexArray):
        self.vbo = vbo
        self.vao = vao


def light_from_pointer(x: float, y: float, w: int, h: int) -> tuple[float, float, float]:
    """Eye-space direction to a light sitting where the pointer is on screen,
    out towards the viewer: x and y in units of half the viewport's shorter
    side (so the light swings as far either way on a wide view), z one unit
    towards the eye. The default (0.6, 0.8, 1.0) is the pointer up and to
    the right of centre."""
    half = max(min(w, h), 1) / 2
    return ((x - w / 2) / half, (h / 2 - y) / half, 1.0)


class SceneRenderer:
    #: Called with each eye's mvp before anything else is drawn: a data
    #: viewer's background image, which then lies under the whole shape (#802).
    under_paint = None

    def __init__(self):
        self._ctx: Optional[mgl.Context] = None
        self._active_fbo: Optional[mgl.Framebuffer] = None
        self._prog: Optional[mgl.Program] = None
        self._gizmo_prog: Optional[mgl.Program] = None
        self._edge_prog: Optional[mgl.Program] = None
        self._label_prog: Optional[mgl.Program] = None
        self._label_quad_vbo: Optional[mgl.Buffer] = None
        self._label_quad_vao: Optional[mgl.VertexArray] = None
        self._label_tex_cache: dict[tuple[str, tuple], tuple[mgl.Texture, int, int]] = {}
        # Labels are rasterised at the size they are drawn -- 1:1 texel to
        # pixel. Supersampling and minifying instead loses the glyph: the
        # texture's background is transparent black, so every mip level
        # bleeds it into the strokes and a small label fades to a grey
        # smudge. Qt antialiases the text far better at the real size than
        # any amount of downsampling does.
        self._label_supersample = 1
        self._gizmo_vbo: Optional[mgl.Buffer] = None
        self._gizmo_vao: Optional[mgl.VertexArray] = None
        self._mesh_prog: Optional[mgl.Program] = None
        self._marker_prog: Optional[mgl.Program] = None
        self._buffers: list[MeshBuffer] = []
        #: id(buf) -> (selected ids in it, [selected part, the rest]); see
        #: _drawn_buffers.
        self._splits: dict = {}
        self._line_buffers: list[LineBuffer] = []
        self._point_buffers: list[PointBuffer] = []
        self.depth_test_points: bool = False
        self.line_width: float = 1.0
        self.camera = Camera()
        self._viewport: tuple[int, int] = (800, 600)
        self._default_color = (0.9, 0.85, 0.1, 1.0)
        self.bg_color = (0.82, 0.82, 0.82, 1.0)
        self.axes_color = (0.2, 0.2, 0.2, 1.0)
        self.unselected_vertex_color = (0.0, 0.9, 0.9, 1.0)
        self.selected_id: Optional[int] = None
        # The other ids drawn, and dragged, as part of the selection: every
        # body built under the call level the user picked, so choosing a
        # module call shows -- and moves -- the whole module (#1123).
        self.selected_group: frozenset = frozenset()
        self.show_gizmo: bool = False
        self.active_gizmo_axis: int = -1   # -1=none, 0=X, 1=Y, 2=Z
        self.drag_offset: np.ndarray = np.zeros(3, dtype=np.float32)
        # An extrude drag's preview: the selection's z mapped to k*z + off,
        # stretching it to the extrusion the drag would commit. None when off.
        self.drag_extrude: Optional[tuple] = None
        self.gizmo_type: int = 0           # 0=translate, 1=rotate
        self.drag_rotation_axis: int = -1
        self.drag_rotation_angle: float = 0.0
        self.drag_scale_axis: int = -1
        self.drag_scale_factor: float = 1.0
        self.drag_scale_uniform: bool = False
        # A released translate/rotate/scale drag, still drawn on the
        # selection until the render its edit started lands (#817). See
        # hold_drag().
        self.held_model: Optional[np.ndarray] = None
        # Light backfaces with the object colour instead of painting them
        # the hardcoded magenta inverted-normal cue. OFF in the GUI, where
        # that cue is the point: on a closed manifold you never see a
        # backface, so magenta means something is genuinely wrong.
        #
        # Headless docs rendering turns it ON, because docsgen asks for
        # OpenSCAD's PREVIEW mode, which lights open surfaces normally --
        # and BOSL2 documents open surfaces on purpose
        # (`vnf_halfspace(..., closed=false)`). Without this an intended
        # open surface comes out magenta where OpenSCAD shows the object
        # colour, measured as 6.5% of one such frame.
        self.light_backfaces: bool = False
        # How glassy a translucent body looks: 0 is the plain matte wash,
        # 1 adds a tighter/brighter highlight and a Fresnel rim so it reads
        # as glass rather than as flat tinted colour. Only ever applied to
        # translucent bodies; opaque geometry is unaffected either way, and
        # the effect is zero at normal incidence so a flat face still
        # composites to exactly the alpha the script asked for.
        self.glass_translucent: float = 1.0
        self.show_axes: bool = True
        # The XY grid is drawn from _render_axes but toggles on its own:
        # it is the one overlay dense enough to be worth hiding while
        # leaving the axes and their labels up. Off by default for that
        # same reason -- Ctrl+G brings it up when it is wanted.
        #
        # Must stay in step with the "Show Grid" menu item's own initial
        # state (main_window._add_checkable), which sets its checkbox
        # BEFORE connecting the slot, so the default never fires the
        # toggle. A mismatch here shows an unchecked menu item over a
        # visible grid.
        self.show_grid: bool = False
        self.show_scale_markers: bool = True
        #: Keep each axis's numbers on screen when looking straight down,
        #: pinned to the window's edge once the axis line itself is off it.
        #: For the 2D data viewers (#1203); the main viewport leaves it off.
        self.edge_rulers: bool = False
        self.show_edges: bool = False

        #: The X-ray flashlight. `torch_centre` is in DEVICE pixels with a
        #: bottom-left origin, to match gl_FragCoord -- the viewport converts
        #: from Qt's top-left logical pixels. Radius is device pixels too.
        self.torch_on: bool = False
        self.torch_centre: tuple = (0.0, 0.0)
        self.torch_radius: float = 146.0
        #: How strongly hidden geometry shows through the model under the
        #: beam. The model itself is never removed, so this is the weight of
        #: what is composited OVER it, not a hole's transparency.
        self.torch_alpha: float = 0.67
        #: How much of the radius stays at a flat torch_alpha before hidden
        #: geometry fades out. The outer 1 - this is the fade, and it reaches
        #: zero at the rim so the beam has no visible boundary.
        self.torch_plateau: float = 0.80
        #: How glassy the torch looks. ZERO on purpose, unlike the ordinary
        #: translucent pass. The glass path's Fresnel term RAISES alpha at
        #: grazing angles, which on a sphere is the silhouette -- a hollow
        #: sphere then draws as a dense ring around a see-through middle, ie
        #: a torus. It also adds a highlight per surface, and those are
        #: additive, so five stacked layers in the beam centre wash out to
        #: white. Both are right for a glass bauble and wrong for an X-ray,
        #: whose job is to show structure, not material.
        self.torch_glass: float = 0.0
        #: How far the innermost shell is darkened relative to the outermost,
        #: so depth is visible rather than inferred. 1.0 disables the cue.
        self.torch_depth_dim: float = 0.45

        self.show_crosshairs: bool = False
        # Eye-space direction towards the light; None is the default.
        # Option-drag sets it from the pointer (light_from_pointer).
        self.light_view: tuple[float, float, float] | None = None
        self._axes_vbo: Optional[mgl.Buffer] = None
        # The XY grid draws separately from the axes so it can go down
        # with depth writes off -- see _render_axes.
        self._grid_vbo: Optional[mgl.Buffer] = None
        self._grid_vao = None
        self._axes_vao: Optional[mgl.VertexArray] = None

    def initialize(self, ctx: mgl.Context):
        # Old GL context (if any) is already destroyed by Qt — just drop stale refs.
        self._label_tex_cache.clear()
        self._buffers.clear()
        self._line_buffers.clear()
        self._point_buffers.clear()
        self._ctx = ctx
        self._prog = ctx.program(vertex_shader=_VERT, fragment_shader=_FRAG)
        self._mesh_prog = ctx.program(vertex_shader=_MESH_VERT, fragment_shader=_MESH_FRAG)
        self._marker_prog = ctx.program(vertex_shader=_MARKER_VERT, fragment_shader=_MARKER_FRAG)
        self._gizmo_prog = ctx.program(vertex_shader=_GIZMO_VERT, fragment_shader=_GIZMO_FRAG)
        self._edge_prog = ctx.program(vertex_shader=_EDGE_VERT, fragment_shader=_GIZMO_FRAG)
        self._wide_line_prog = ctx.program(vertex_shader=_GIZMO_VERT, geometry_shader=_WIDE_LINE_GEOM,
                                           fragment_shader=_WIDE_LINE_FRAG)
        self._label_prog = ctx.program(vertex_shader=_LABEL_VERT, fragment_shader=_LABEL_FRAG)
        self._anaglyph_prog = ctx.program(vertex_shader=_ANAGLYPH_VERT, fragment_shader=_ANAGLYPH_FRAG)
        self._anaglyph_prog["left_eye"].value = 0
        self._anaglyph_prog["right_eye"].value = 1
        self._anaglyph_vbo = ctx.buffer(np.array(
            [-1.0, -1.0, 1.0, -1.0, -1.0, 1.0, 1.0, 1.0], dtype=np.float32).tobytes())
        self._anaglyph_vao = ctx.vertex_array(
            self._anaglyph_prog, [(self._anaglyph_vbo, "2f", "in_position")])
        self._anaglyph_targets_cache = None     # ((w, h), [per-eye GL objects])

        # Unit quad (-1..1) for label billboards, fanned around vertex 0.
        quad = np.array([
            [-1.0, -1.0, 0.0, 1.0],
            [ 1.0, -1.0, 1.0, 1.0],
            [ 1.0,  1.0, 1.0, 0.0],
            [-1.0,  1.0, 0.0, 0.0],
        ], dtype=np.float32)
        self._label_quad_vbo = ctx.buffer(quad.tobytes())
        self._label_quad_vao = ctx.vertex_array(
            self._label_prog,
            [(self._label_quad_vbo, "2f 2f", "in_position", "in_uv")],
        )

    def set_viewport(self, w: int, h: int):
        self._viewport = (w, h)

    def load_geometry(self, bodies: list[ColoredBody]):
        self._clear_buffers()
        self.selected_id = None
        self.selected_group = frozenset()
        self.drag_offset = np.zeros(3, dtype=np.float32)
        self.drag_extrude = None
        self.drag_rotation_angle = 0.0
        self.drag_rotation_axis = -1
        self.drag_scale_axis = -1
        self.drag_scale_factor = 1.0
        self.drag_scale_uniform = False
        self.held_model = None
        if not bodies or self._ctx is None:
            return

        for cb in bodies:
            if cb.body.is_empty():
                continue
            self._buffers.extend(self._upload_body(cb))

    def _clear_buffers(self):
        for buf in self._buffers + [b for _, parts in self._splits.values() for b in parts]:
            _release_buffer(buf)
        self._buffers.clear()
        self._splits.clear()

    def _selection_ids(self) -> frozenset:
        if self.selected_id is None:
            return self.selected_group
        return self.selected_group | {self.selected_id}

    def _drawn_buffers(self) -> list:
        """`_buffers`, with each one the selection covers only PART of cut
        in two: the selected triangles and the rest. A union is one body,
        so one buffer, and the highlight, drag and extrude preview of one
        of its parts took the whole of it (#1123). Cut on demand, kept while
        the selection stays, so an unselected model draws as it was."""
        sel = self._selection_ids()
        splits, out = {}, []
        for buf in self._buffers:
            hit = sel & buf.original_ids if sel and buf.program is self._prog else None
            if not hit or hit == buf.original_ids:
                out.append(buf)
                continue
            key = id(buf)
            old = self._splits.pop(key, None)
            if old is not None and old[0] == hit:
                parts = old[1]
            else:
                if old is not None:
                    for b in old[1]:
                        _release_buffer(b)
                mask = np.isin(buf.tri_ids, list(hit))
                parts = [self._sub_buffer(buf, m) for m in (mask, ~mask)]
            splits[key] = (hit, parts)
            out.extend(parts)
        for _, parts in self._splits.values():
            for b in parts:
                _release_buffer(b)
        self._splits = splits
        return out

    def _sub_buffer(self, buf, mask):
        tc = buf.tri_colors[mask] if buf.tri_colors is not None else None
        sub = self._make_mesh_buffer(buf.cpu_v0[mask], buf.cpu_v1[mask], buf.cpu_v2[mask],
                                     buf.tri_ids[mask], tc, buf.color, buf.flat_preview,
                                     buf.role, buf.uses_vertex_color)
        sub.theme_cut = getattr(buf, "theme_cut", False)
        return sub

    def _selected_vertices(self):
        """Every vertex of a selected triangle, or None."""
        sel = self._selection_ids()
        vs = []
        for buf in self._buffers:
            if sel.isdisjoint(buf.original_ids):
                continue
            mask = np.isin(buf.tri_ids, list(sel))
            vs += [buf.cpu_v0[mask], buf.cpu_v1[mask], buf.cpu_v2[mask]]
        return np.vstack(vs) if vs else None

    def _upload_body(self, cb: ColoredBody) -> list[MeshBuffer]:
        mesh = cb.body.to_mesh()
        verts = np.array(mesh.vert_properties, dtype=np.float32)[:, :3]
        tris = np.array(mesh.tri_verts, dtype=np.int32)

        if len(verts) == 0 or len(tris) == 0:
            return []

        T = len(tris)

        run_ids = np.array(mesh.run_original_id, dtype=np.int32)
        # run_index counts flattened vertex corners (3 per triangle), not
        # triangles -- dividing by 3 was missing here, which misattributed
        # triangles near a CSG-merge run boundary to the wrong original ID
        # (and therefore the wrong AST node for ray-cast picking).
        run_idx = np.array(mesh.run_index, dtype=np.int32) // 3
        tri_ids = np.zeros(T, dtype=np.int32)
        for i in range(len(run_idx) - 1):
            s, e = int(run_idx[i]), min(int(run_idx[i + 1]), T)
            if s < T:
                tri_ids[s:e] = run_ids[i]

        v0 = verts[tris[:, 0]]
        v1 = verts[tris[:, 1]]
        v2 = verts[tris[:, 2]]

        # cb.tri_colors (see Evaluator._attach_tri_colors) is set only when a
        # real boolean CSG merge combined children resolving to more than one
        # distinct color -- e.g. union()-ing an opaque cube with a
        # translucent sphere. That single ColoredBody's triangles can now
        # span both an opaque and a translucent alpha, which the renderer's
        # opaque/translucent passes need as two separate buffers; ordinary
        # (single-color) bodies skip all of this and upload exactly as
        # before, one buffer, real color resolved live off buf.color at
        # draw time.
        if cb.tri_colors is None:
            return [self._make_mesh_buffer(v0, v1, v2, tri_ids, None, cb.color,
                                           cb.flat_preview, cb.role, uses_vertex_color=False)]

        # The evaluator marks a run with no colour of its own with a stand-in
        # (negative RGB), not a baked colour, so it can follow the live
        # theme: -1 is the body colour, -2 a cut face. Those go in buffers of
        # their own with no colour, resolved at draw time like any
        # uncoloured body; only real colours use the vertex stream.
        red = cb.tri_colors[:, 0]
        buffers = []
        for mark in (-1.0, -2.0):
            m = red == mark
            if m.any():
                buf = self._make_mesh_buffer(v0[m], v1[m], v2[m], tri_ids[m], None, None,
                                             cb.flat_preview, cb.role, uses_vertex_color=False)
                buf.theme_cut = mark == -2.0
                buffers.append(buf)
        real = red >= 0.0
        alpha = cb.tri_colors[:, 3]
        opaque_mask = real & (alpha >= 1.0)
        if opaque_mask.any():
            m = opaque_mask
            buffers.append(self._make_mesh_buffer(
                v0[m], v1[m], v2[m], tri_ids[m], cb.tri_colors[m],
                (1.0, 1.0, 1.0, 1.0), cb.flat_preview, cb.role, uses_vertex_color=True))
        if (real & ~opaque_mask).any():
            m = real & ~opaque_mask
            buffers.append(self._make_mesh_buffer(
                v0[m], v1[m], v2[m], tri_ids[m], cb.tri_colors[m],
                (1.0, 1.0, 1.0, 0.5), cb.flat_preview, cb.role, uses_vertex_color=True))
        # Selection works per triangle (_drawn_buffers), so each colour's
        # buffer keeps its own ids: a selected part moves in both.
        return buffers

    def buffer_color(self, buf) -> tuple:
        """The colour `buf` is drawn in: its own, or the live theme's -- and
        for faces an uncoloured difference() tool cut, a darker shade of it,
        so the cut reads as a cut in every theme (the reference paints its
        scheme's back-face colour there)."""
        if buf.color is not None:
            return buf.color
        if getattr(buf, "theme_cut", False):
            r, g, b, a = self._default_color
            return (r * CUT_FACE_SHADE, g * CUT_FACE_SHADE, b * CUT_FACE_SHADE, a)
        return self._default_color

    def _make_mesh_buffer(self, v0: np.ndarray, v1: np.ndarray, v2: np.ndarray,
                          tri_ids: np.ndarray, tri_colors: Optional[np.ndarray],
                          color: Optional[tuple], flat_preview: bool, role: str,
                          uses_vertex_color: bool) -> MeshBuffer:
        """Builds one MeshBuffer from an already-selected subset of a body's
        triangles (v0/v1/v2/tri_ids all the same length, one row per
        triangle). `color` is the uniform passed at draw time -- either the
        body's real (possibly None, resolved live) color, or, when
        `uses_vertex_color`, a dummy opaque(1.0)/translucent(<1.0) alpha
        marker only used to route this buffer into the right render pass
        (see SceneRenderer._paint_scene's Pass 1/1b bucketing)."""
        T = len(v0)
        face_normals = _unit_normals(v0, v1, v2)

        normals_per_corner = np.repeat(face_normals, 3, axis=0)
        positions_per_corner = np.concatenate([v0, v1, v2], axis=1).reshape(-1, 3)
        if tri_colors is None:
            vcolor_per_corner = np.ones((3 * T, 4), dtype=np.float32)
        else:
            vcolor_per_corner = np.repeat(tri_colors.astype(np.float32), 3, axis=0)

        interleaved = np.concatenate(
            [positions_per_corner, normals_per_corner, vcolor_per_corner], axis=1
        ).astype(np.float32)

        vbo = self._ctx.buffer(interleaved.tobytes())
        vao = self._ctx.vertex_array(
            self._prog,
            [(vbo, "3f 3f 4f", "in_position", "in_normal", "in_vcolor")],
        )

        # No edge/wireframe buffer here -- see _ensure_edge_buffer. It is
        # built on first draw with show_edges on, not on every upload.

        # color may be None (no explicit color() override) — kept as None
        # here rather than resolved now, so a later color-theme change is
        # picked up at draw time without needing to re-upload the mesh.
        return MeshBuffer(self._ctx, vbo, None, vao, len(interleaved), color,
                          cpu_v0=v0.copy(), cpu_v1=v1.copy(), cpu_v2=v2.copy(),
                          program=self._prog,
                          tri_ids=tri_ids,
                          flat_preview=flat_preview, role=role,
                          uses_vertex_color=uses_vertex_color,
                          tri_colors=tri_colors)

    def _ensure_shells(self, buf: MeshBuffer) -> None:
        """Split `buf` into its boundary shells, once, on first torch use.

        A closed body's surface can consist of several disjoint shells: the
        outside, any sealed cavity within it, anything solid inside that
        cavity, and so on. They matter to the torch because blending is
        order-dependent, and a single buffer's triangles are drawn in raw
        mesh order -- so a body enclosing its own void composites its layers
        arbitrarily. Drawn shell by shell, in nesting order, it composites
        correctly.

        Two facts do the work, both verified against real geometry rather
        than assumed:

        * **Signed volume gives kind.** A shell wound so its normals face
          outward encloses material and integrates positive; a cavity's
          normals face into the void and integrate negative.
        * **Ray parity gives position.** Shells never intersect, so every
          point of one is consistently inside or outside another. Casting
          from a point ON a shell and counting crossings with each other
          shell gives its nesting depth. It must be a point on the surface:
          a shell's CENTROID sits inside everything nested within it, which
          counts the containment backwards and reports every shell at
          depth 1.
        """
        if buf.shells is not None:
            return
        v0, v1, v2 = buf.cpu_v0, buf.cpu_v1, buf.cpu_v2
        T = len(v0)
        buf.shells = []
        if T == 0:
            return

        # The buffers hold de-indexed triangle soup, so weld corners by
        # position to recover which triangles share a vertex.
        corners = np.concatenate([v0, v1, v2], axis=0)
        _uniq, inverse = np.unique(corners, axis=0, return_inverse=True)
        tri_verts = inverse.reshape(3, T).T

        parent = list(range(len(_uniq)))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for a, b, c in tri_verts:
            ra = find(int(a))
            for other in (find(int(b)), find(int(c))):
                if other != ra:
                    parent[other] = ra

        groups: dict = {}
        for i, tri in enumerate(tri_verts):
            groups.setdefault(find(int(tri[0])), []).append(i)
        if len(groups) < 2:
            return                      # one shell: nothing for this to fix

        members = [np.array(idx) for idx in groups.values()]
        signed = []
        probes = []
        for idx in members:
            a, b, c = v0[idx], v1[idx], v2[idx]
            signed.append(float(np.einsum("ij,ij->i", a, np.cross(b, c)).sum() / 6.0))
            probes.append((a[0] + b[0] + c[0]) / 3.0)   # a point ON this shell

        shells = []
        for i, idx in enumerate(members):
            depth = 0
            for j, other in enumerate(members):
                if i != j and self._ray_crossings(probes[i], v0[other], v1[other],
                                                  v2[other]) % 2 == 1:
                    depth += 1
            shells.append({
                "vao": self._shell_vao(buf, idx),
                "depth": depth,
                "is_void": signed[i] < 0.0,
            })
        buf.shells = shells

    @staticmethod
    def _ray_crossings(origin: np.ndarray, a: np.ndarray, b: np.ndarray,
                       c: np.ndarray) -> int:
        """How many times a +X ray from `origin` pierces these triangles.
        Parity answers inside/outside whichever way the shell is wound."""
        d = np.array([1.0, 0.0, 0.0], dtype=np.float64)
        e1, e2 = (b - a).astype(np.float64), (c - a).astype(np.float64)
        h = np.cross(d, e2)
        det = np.einsum("ij,ij->i", e1, h)
        # Relative to the triangle's own size: an absolute 1e-12 rejected
        # every face of a model smaller than ~1e-6 (#568).
        scale = np.linalg.norm(e1, axis=1) * np.linalg.norm(e2, axis=1)
        ok = np.abs(det) > 1e-12 * scale
        inv = np.zeros_like(det)
        inv[ok] = 1.0 / det[ok]
        s = origin.astype(np.float64) - a
        u = inv * np.einsum("ij,ij->i", s, h)
        q = np.cross(s, e1)
        v = inv * np.einsum("j,ij->i", d, q)
        t = inv * np.einsum("ij,ij->i", e2, q)
        hit = ok & (u >= 0.0) & (u <= 1.0) & (v >= 0.0) & (u + v <= 1.0) & (t > 0.0)
        return int(hit.sum())

    def _shell_vao(self, buf: MeshBuffer, idx: np.ndarray):
        """A VAO for just this shell's triangles, laid out exactly as
        _make_mesh_buffer does so the same program can draw it."""
        v0, v1, v2 = buf.cpu_v0[idx], buf.cpu_v1[idx], buf.cpu_v2[idx]
        normals = _unit_normals(v0, v1, v2)
        if buf.tri_colors is None:
            vcolor = np.ones((3 * len(idx), 4), dtype=np.float32)
        else:
            vcolor = np.repeat(buf.tri_colors[idx].astype(np.float32), 3, axis=0)
        interleaved = np.concatenate(
            [np.concatenate([v0, v1, v2], axis=1).reshape(-1, 3),
             np.repeat(normals, 3, axis=0),
             vcolor], axis=1).astype(np.float32)
        vbo = self._ctx.buffer(interleaved.tobytes())
        return self._ctx.vertex_array(
            self._prog, [(vbo, "3f 3f 4f", "in_position", "in_normal", "in_vcolor")])

    def _ensure_edge_buffer(self, buf: MeshBuffer) -> None:
        """Builds `buf`'s wireframe geometry, once, on first use.

        Deliberately lazy: `show_edges` defaults to False and is only
        consulted at draw time, but this buffer used to be built for every
        body on every render regardless. It is a (6T, 6) float32 array --
        6 vertices per triangle, LARGER than the mesh buffer itself -- so
        on a 133k-triangle model that was 19.2MB of VRAM and 37% of
        load_geometry's time, spent on something usually never drawn.
        Measured, not assumed: 22-38% of upload across four test models.

        Everything needed is already on the buffer (cpu_v0/v1/v2, kept for
        drag/pick anyway), so this costs no extra storage, and the draw
        path already tolerated a None edge_vao. Rebuilt after a release
        because _clear_buffers drops the whole MeshBuffer with it.
        """
        if buf.edge_vao is not None or self._edge_prog is None:
            return
        v0, v1, v2 = buf.cpu_v0, buf.cpu_v1, buf.cpu_v2
        T = len(v0)
        if T == 0:
            return
        starts = np.concatenate([v0, v1, v2], axis=0)   # (3T, 3)
        ends   = np.concatenate([v1, v2, v0], axis=0)   # (3T, 3)
        edge_rows = np.empty((6 * T, 3), dtype=np.float32)
        edge_rows[0::2] = starts
        edge_rows[1::2] = ends
        buf.edge_vbo = self._ctx.buffer(edge_rows.tobytes())
        buf.edge_vao = self._ctx.vertex_array(
            self._edge_prog,
            [(buf.edge_vbo, "3f", "in_position")],
        )

    # ------------------------------------------------------------------
    # Generic raw-buffer upload API — for data viewers displaying arbitrary
    # geometry (VNF meshes, paths, grids), not evaluated ColoredBody scenes.
    # These append to the same `_buffers`/`_line_buffers`/`_point_buffers`
    # lists the CSG/axes/gizmo rendering already uses, so camera framing and
    # `ray_cast` picking work generically across both kinds of content.
    # ------------------------------------------------------------------

    def upload_mesh(self, positions: np.ndarray, normals: np.ndarray,
                     color: Optional[tuple] = None,
                     backface_color: Optional[tuple] = None,
                     edge_positions: Optional[np.ndarray] = None,
                     tri_ids: Optional[np.ndarray] = None) -> MeshBuffer:
        """Upload a raw triangle mesh with no CSG model-matrix/highlight
        support. `positions`/`normals` are (3T, 3) arrays, one row per
        triangle corner (T triangles, ordered tri0.v0, tri0.v1, tri0.v2,
        tri1.v0, ...). Pass `tri_ids` (one id per triangle) to make the mesh
        participate in `ray_cast` picking. `color=None` (the default) tracks
        the live color theme's object color (`self._default_color`,
        resolved fresh every draw -- see `buffer_color`); pass an
        explicit RGBA tuple only to pin a fixed color regardless of theme."""
        interleaved = np.concatenate([positions, normals], axis=1).astype(np.float32)
        vbo = self._ctx.buffer(interleaved.tobytes())
        vao = self._ctx.vertex_array(
            self._mesh_prog, [(vbo, "3f 3f", "in_position", "in_normal")],
        )
        edge_vbo = edge_vao = None
        if edge_positions is not None:
            # Positions only: _EDGE_VERT takes its colour as a uniform, set
            # from the body at draw time (#348). Binding an `in_color` it
            # no longer declares raised KeyError, so the mesh never loaded.
            edge_vbo = self._ctx.buffer(np.ascontiguousarray(edge_positions, dtype=np.float32).tobytes())
            edge_vao = self._ctx.vertex_array(
                self._edge_prog, [(edge_vbo, "3f", "in_position")],
            )
        v0, v1, v2 = positions[0::3], positions[1::3], positions[2::3]
        buf = MeshBuffer(self._ctx, vbo, None, vao, len(interleaved), color,
                          cpu_v0=v0.copy(), cpu_v1=v1.copy(), cpu_v2=v2.copy(),
                          program=self._mesh_prog, tri_ids=tri_ids,
                          backface_color=backface_color,
                          edge_vbo=edge_vbo, edge_vao=edge_vao, role="normal")
        self._buffers.append(buf)
        return buf

    def upload_lines(self, data: np.ndarray) -> LineBuffer:
        """`data` rows are `[x, y, z, r, g, b]`; each consecutive pair of rows
        is one line segment (drawn with `GL_LINES`)."""
        vbo = self._ctx.buffer(data.astype(np.float32).tobytes())
        vao = self._ctx.vertex_array(
            self._gizmo_prog, [(vbo, "3f 3f", "in_position", "in_color")],
        )
        wide_vao = self._ctx.vertex_array(
            self._wide_line_prog, [(vbo, "3f 3f", "in_position", "in_color")],
        )
        lb = LineBuffer(vbo, vao, wide_vao)
        self._line_buffers.append(lb)
        return lb

    def upload_points(self, data: np.ndarray) -> PointBuffer:
        """`data` rows are `[x, y, z, nx, ny, nz, r, g, b]`; drawn as
        `GL_TRIANGLES` (pre-tessellated point markers, e.g. dodecahedra,
        one per point), phong-lit via `_marker_prog` using each row's own
        normal and color -- see `_paint_scene`'s `_render_simple_points`
        call for the `light_dir`/`eye_pos` uniforms."""
        vbo = self._ctx.buffer(data.astype(np.float32).tobytes())
        vao = self._ctx.vertex_array(
            self._marker_prog, [(vbo, "3f 3f 3f", "in_position", "in_normal", "in_color")],
        )
        pb = PointBuffer(vbo, vao)
        self._point_buffers.append(pb)
        return pb

    def clear_lines(self):
        """Release only `upload_lines` buffers."""
        for lb in self._line_buffers:
            lb.vao.release()
            lb.wide_vao.release()
            lb.vbo.release()
        self._line_buffers.clear()

    def clear_points(self):
        """Release only `upload_points` buffers (data viewers rebuild these
        frequently — on zoom or selection change — without touching lines)."""
        for pb in self._point_buffers:
            pb.vao.release()
            pb.vbo.release()
        self._point_buffers.clear()

    def clear_simple_buffers(self):
        """Release everything uploaded via `upload_lines`/`upload_points`
        (does not touch CSG or `upload_mesh` buffers — see `_clear_buffers`)."""
        self.clear_lines()
        self.clear_points()

    def pick_nearest_point(self, points: np.ndarray, px: float, py: float, w: int, h: int) -> int:
        """Screen-project `points` (N, 3) through the current camera and
        return the index of the nearest one to `(px, py)`, or -1 if none is
        within the pick threshold. See `nearest_point_index` for the pure
        projection math."""
        aspect = w / h if h > 0 else 1.0
        mvp = self.camera.projection_matrix(aspect) @ self.camera.view_matrix()
        return nearest_point_index(points, mvp, px, py, w, h)

    def pick_nearest_segment(self, points: np.ndarray, segments: list,
                              px: float, py: float, w: int, h: int):
        """Like `pick_nearest_point`, but for line segments -- `segments`
        is a list of `(i, j)` index pairs into `points` (N, 3). Returns
        `(segment_index, world_point)` for whichever segment's closest
        point to the pick ray projects nearest `(px, py)` on screen, or
        `None` if none is within the pick threshold. See
        `nearest_segment_index` for the pure math."""
        aspect = w / h if h > 0 else 1.0
        mvp = self.camera.projection_matrix(aspect) @ self.camera.view_matrix()
        ray_o, ray_d = self.camera_ray(px, py, w, h)
        return nearest_segment_index(points, segments, ray_o, ray_d, mvp, px, py, w, h)

    def _render_simple_lines(self, mvp: np.ndarray):
        if not self._line_buffers or self._gizmo_prog is None:
            return
        if self.line_width > 1:
            # Device pixels, like GL's own line width.
            prog = self._wide_line_prog
            prog["mvp"].write(mvp.T.astype(np.float32).tobytes())
            prog["viewport"].value = tuple(float(v) for v in self._ctx.viewport[2:])
            prog["width"].value = float(self.line_width)
            for lb in self._line_buffers:
                lb.wide_vao.render(mgl.LINES)
            return
        self._gizmo_prog["mvp"].write(mvp.T.astype(np.float32).tobytes())
        for lb in self._line_buffers:
            lb.vao.render(mgl.LINES)

    def _render_simple_points(self, mvp: np.ndarray, eye_pos: np.ndarray, L_world: np.ndarray):
        if not self._point_buffers or self._marker_prog is None:
            return
        if not self.depth_test_points:
            self._ctx.disable(mgl.DEPTH_TEST)
        else:
            # Vertex markers sit exactly on top of the wireframe lines drawn
            # just before them (same coincident depth) -- pull markers
            # slightly toward the camera so they win that tie and stay
            # visible over grid/path lines, while still being properly
            # occluded by real opaque faces farther in front.
            self._ctx.polygon_offset = (-1.0, -1.0)
            self._ctx.enable_direct(0x8037)  # GL_POLYGON_OFFSET_FILL
        self._marker_prog["mvp"].write(mvp.T.astype(np.float32).tobytes())
        self._marker_prog["light_dir"].value = tuple(L_world)
        self._marker_prog["eye_pos"].value = tuple(eye_pos)
        for pb in self._point_buffers:
            pb.vao.render(mgl.TRIANGLES)
        if not self.depth_test_points:
            self._ctx.enable(mgl.DEPTH_TEST)
        else:
            self._ctx.disable_direct(0x8037)
            self._ctx.polygon_offset = (0.0, 0.0)

    def paint(self, bg_color: tuple = None, qt_fbo_id: int = 0,
              extra_paint=None, fbo: Optional[mgl.Framebuffer] = None):
        if self._ctx is None or self._prog is None:
            return

        # `fbo`, when given, targets it directly instead of looking one up
        # by Qt's own OpenGL framebuffer id -- used for headless/offscreen
        # rendering (a standalone moderngl context has no Qt-managed
        # default framebuffer at all), see belfryscad.headless_render.
        # Every live GUI call site is unaffected: they never pass `fbo`, so
        # this falls through to the original Qt-framebuffer lookup exactly
        # as before.
        if fbo is None:
            fbo = self._ctx.detect_framebuffer(qt_fbo_id)
        fbo.use()
        # depth_mask lives on Framebuffer, not Context -- _paint_scene's
        # translucent passes need it to disable depth writes while blending.
        self._active_fbo = fbo

        # Pass alpha=1.0 explicitly: moderngl's Context.clear() defaults alpha
        # to 0.0, which makes the viewport transparent on Wayland compositors.
        bg = bg_color if bg_color is not None else self.bg_color
        self._ctx.clear(*bg[:3], 1.0)
        self._ctx.blend_func = _BLEND_KEEP_ALPHA
        self._ctx.enable(mgl.DEPTH_TEST)
        self._ctx.enable_direct(0x809D)  # GL_MULTISAMPLE

        center_view = self.camera.view_matrix()
        L_view = np.array(self.light_view or (0.6, 0.8, 1.0), dtype=np.float64)
        L_world = (center_view[:3, :3].T @ L_view).astype(np.float32)
        L_world /= np.linalg.norm(L_world)

        w, h = self._viewport
        if self.camera.stereo:
            # Qt sets the GL viewport to device pixels before paintGL, which may
            # differ from self._viewport (logical pixels) on HiDPI displays.
            # Read the actual device-pixel viewport from the GL context so our
            # sub-viewport splits land in the right place.
            gl_vp = self._ctx.viewport  # (x, y, gl_w, gl_h) in device pixels
            gl_w, gl_h = gl_vp[2], gl_vp[3]
            half_gl_w = gl_w // 2

            aspect = half_gl_w / gl_h if gl_h > 0 else 1.0
            proj = self.camera.projection_matrix(aspect)
            left_view, right_view = self.camera.stereo_view_matrices(half_gl_w, gl_h)
            if self.camera.wall_eyed:
                # Each eye looks at the panel on its own side.
                left_view, right_view = right_view, left_view

            # Use logical half-width for scale-dependent calculations (labels, ticks)
            self._viewport = (w // 2, h)

            self._ctx.viewport = (0, 0, half_gl_w, gl_h)
            self._paint_scene(left_view, proj, L_world, extra_paint)

            self._ctx.viewport = (half_gl_w, 0, half_gl_w, gl_h)
            self._paint_scene(right_view, proj, L_world, extra_paint)

            self._viewport = (w, h)
            self._ctx.viewport = (0, 0, gl_w, gl_h)
        elif self.camera.anaglyph:
            self._paint_anaglyph(fbo, bg_color, L_world, extra_paint)
        else:
            aspect = w / h if h > 0 else 1.0
            proj = self.camera.projection_matrix(aspect)
            self._paint_scene(center_view, proj, L_world, extra_paint)

    def _anaglyph_targets(self, w: int, h: int) -> list:
        """Per eye: a multisampled framebuffer to draw into (so edges stay
        as smooth as the normal view's) and a texture it resolves to, for
        the composite to sample. Rebuilt only when the viewport resizes."""
        cached = self._anaglyph_targets_cache
        if cached is not None and cached[0] == (w, h):
            return cached[1]
        self._release_anaglyph_targets()
        ctx = self._ctx
        samples = min(4, ctx.max_samples)
        eyes = []
        for _ in range(2):
            color = ctx.renderbuffer((w, h), 4, samples=samples)
            depth = ctx.depth_renderbuffer((w, h), samples=samples)
            tex = ctx.texture((w, h), 4)
            eyes.append({"msaa": ctx.framebuffer([color], depth), "tex": tex,
                         "resolved": ctx.framebuffer([tex]), "_rb": (color, depth)})
        self._anaglyph_targets_cache = ((w, h), eyes)
        return eyes

    def _release_anaglyph_targets(self):
        cached = getattr(self, "_anaglyph_targets_cache", None)
        if cached is None:
            return
        for eye in cached[1]:
            for obj in (eye["msaa"], eye["resolved"], eye["tex"], *eye["_rb"]):
                obj.release()
        self._anaglyph_targets_cache = None

    def _paint_anaglyph(self, fbo, bg_color, L_world: np.ndarray, extra_paint=None):
        """Red/blue anaglyph: the scene from each eye, full width, combined
        by _ANAGLYPH_FRAG. Eyes placed exactly as cross-eye stereo places
        them (same IPD / screen-distance / depth-scale maths) but not
        swapped: the left eye is the one behind the red lens."""
        gl_w, gl_h = self._ctx.viewport[2], self._ctx.viewport[3]
        if gl_w <= 0 or gl_h <= 0:
            return
        proj = self.camera.projection_matrix(gl_w / gl_h)
        right_view, left_view = self.camera.stereo_view_matrices(gl_w, gl_h, behind_screen=True)
        bg = (bg_color if bg_color is not None else self.bg_color)[:3]
        eyes = self._anaglyph_targets(gl_w, gl_h)
        for eye, view in zip(eyes, (left_view, right_view)):
            eye["msaa"].use()
            self._active_fbo = eye["msaa"]
            self._ctx.clear(*bg, 1.0)
            self._paint_scene(view, proj, L_world, extra_paint)
            self._ctx.copy_framebuffer(eye["resolved"], eye["msaa"])
        fbo.use()
        self._active_fbo = fbo
        self._ctx.disable(mgl.DEPTH_TEST)
        left_mat, right_mat = anaglyph_matrices(self.camera)
        # GLSL mat3 is column-major, so the rows above go in transposed.
        self._anaglyph_prog["left_mat"].value = tuple(left_mat.T.ravel())
        self._anaglyph_prog["right_mat"].value = tuple(right_mat.T.ravel())
        eyes[0]["tex"].use(0)
        eyes[1]["tex"].use(1)
        self._anaglyph_vao.render(mgl.TRIANGLE_STRIP)
        self._ctx.enable(mgl.DEPTH_TEST)

    def _paint_scene(self, view: np.ndarray, proj: np.ndarray, L_world: np.ndarray, extra_paint=None):
        """Render one eye's worth of scene: geometry, edges, axes, labels, gizmo."""
        mvp = proj @ view
        if self.under_paint is not None:
            self.under_paint(mvp)
        model = np.eye(4, dtype=np.float32)
        eye_pos = -(view[:3, :3].T @ view[:3, 3]).astype(np.float32)

        self._prog["light_dir"].value = tuple(L_world)
        self._prog["eye_pos"].value = tuple(eye_pos)

        # An extrude drag moves only its arrow: the shape stays where it is
        # until the commit renders the extrusion.
        has_drag = np.any(self.drag_offset != 0) and self.gizmo_type not in EXTRUDE_GIZMOS
        has_rotation = self.drag_rotation_axis >= 0 and self.drag_rotation_angle != 0.0
        has_scale = self.drag_scale_axis >= 0 and self.drag_scale_factor != 1.0

        rot_center = None
        if has_rotation:
            bbox = self._selected_buffer_bbox()
            if bbox is not None:
                rot_center, _ = bbox

        scale_center = None
        if has_scale:
            bbox = self._selected_buffer_bbox()
            if bbox is not None:
                scale_center, _ = bbox

        def drag_model(buf):
            """Where a drag, or a released one still held, puts `buf`. Every
            pass asks: a `%` or `#` part of a dragged module stayed put
            while the rest of it moved (#1123)."""
            if not self.is_selected_buffer(buf):
                return model
            if has_drag:
                m = np.eye(4, dtype=np.float32)
                m[:3, 3] = self.drag_offset
            elif self.drag_extrude is not None:
                m = np.eye(4, dtype=np.float32)
                m[2, 2], m[2, 3] = self.drag_extrude
            elif has_rotation and rot_center is not None:
                m = _rotation_model(rot_center, self.drag_rotation_axis, self.drag_rotation_angle)
            elif has_scale and scale_center is not None:
                m = _scale_model(scale_center, self.drag_scale_axis,
                                 self.drag_scale_factor, self.drag_scale_uniform)
            else:
                m = model
            return m if self.held_model is None else m @ self.held_model

        # Edge lines bias themselves toward the viewer instead (see
        # _EDGE_VERT). A polygon offset here would be slope-scaled, which is
        # what used to shove a near-edge-on silhouette face back past its own
        # backface and leak the magenta inverted-normal cue on a closed solid.

        # --- Pass 1: opaque bodies (normal, show_only) ---
        # Highlighted bodies are drawn only in the overlay pass below, never
        # opaquely: `#` means "show me this see-through", and a solid draw
        # underneath leaves nothing to see through to.
        drawn = self._drawn_buffers()
        opaque_bufs = [buf for buf in drawn
                       if buf.role not in ("background", "highlight", "highlight_ghost")]
        # The torch is a property of the frame, not of any one buffer.
        self._prog["beam"].value = (float(self.torch_centre[0]),
                                    float(self.torch_centre[1]),
                                    float(self.torch_radius))
        self._prog["beam_alpha"].value = float(self.torch_alpha)
        self._prog["beam_plateau"].value = float(self.torch_plateau)
        self._prog["beam_dim"].value = 1.0
        self._prog["beam_spec"].value = 1.0
        # The opaque pass is now untouched by the torch: the model is drawn
        # normally, in full, writing depth. Cutting a hole and refilling it
        # is what created a visible boundary in the first place.
        self._prog["beam_pass"].value = 0
        buf_models: list[np.ndarray] = []
        translucent: list[tuple] = []  # (buf, buf_model, color) deferred to Pass 1b
        for buf in opaque_bufs:
            if buf.program is not self._prog:
                # Generic (data-viewer) mesh uploaded via upload_mesh: no CSG
                # model matrix, selection highlight, or drag transform — draw
                # it in place, lit with its own caller-supplied backface color.
                self._mesh_prog["mvp"].write((proj @ view).T.astype(np.float32).tobytes())
                self._mesh_prog["light_dir"].value = tuple(L_world)
                self._mesh_prog["eye_pos"].value = tuple(eye_pos)
                color = self.buffer_color(buf)
                self._mesh_prog["object_color"].value = color
                self._mesh_prog["backface_color"].value = buf.backface_color or (1.0, 0.0, 1.0, 1.0)
                # See-through when asked: a region's fill over its
                # background image.
                see_through = len(color) > 3 and color[3] < 1.0
                if see_through:
                    # Destination alpha untouched: Qt composites the widget
                    # by it, and blending it turned the fill blue.
                    self._ctx.enable(mgl.BLEND)
                    self._ctx.blend_func = _BLEND_KEEP_ALPHA
                    self._active_fbo.depth_mask = False
                buf.vao.render()
                if see_through:
                    self._active_fbo.depth_mask = True
                    self._ctx.disable(mgl.BLEND)
                buf_models.append(model)
                continue

            is_selected = self.is_selected_buffer(buf)
            base_color = self.buffer_color(buf)
            color = _highlight_color(base_color) if is_selected else base_color
            buf_model = drag_model(buf)

            buf_models.append(buf_model)
            if color[3] < 1.0:
                # color()'s alpha is only honored via blending in Pass 1b below
                # -- drawing it here would depth-write it fully opaque.
                translucent.append((buf, buf_model, color))
                continue

            self._prog["model"].write(buf_model.T.tobytes())
            self._prog["mvp"].write((proj @ view @ buf_model).T.astype(np.float32).tobytes())
            self._prog["object_color"].value = color
            self._prog["flat_preview"].value = buf.flat_preview or self.light_backfaces
            self._prog["glass"].value = 0.0
            # A 2D shape is drawn as a wafer-thin slab, and every 2D shape in
            # a script gets the SAME slab -- so two that overlap are exactly
            # coplanar. Under the default '<' depth test the second one's
            # fragments are rejected and the first drawn wins, which threw
            # away every layer of a figure built by stacking 2D shapes:
            # BOSL2's cyl() chamfer figure lost its coloured overlay, its
            # labels and its arc arrows, keeping only the grey silhouette
            # underneath. '<=' lets the later shape win instead, which is
            # both the reference's behaviour and the obvious reading of
            # source order.
            self._ctx.depth_func = "<=" if buf.flat_preview else "<"
            buf.vao.render()

        # Back to the default for every later pass: the '<=' above is only
        # right for coplanar 2D slabs, and leaving it set would let any
        # equal-depth fragment overwrite in passes that do not want that.
        self._ctx.depth_func = "<"

        # --- Pass 1b: translucent normal/show_only/highlight bodies (color()'s
        # alpha<1) -- blended, no depth write, back-to-front by centroid distance
        # so overlapping translucent bodies composite reasonably (not exact
        # per-triangle order, but avoids the worst near/far swaps).
        if translucent:
            def _centroid_dist(item):
                buf, buf_model, _ = item
                centroid = buf.cpu_v0.mean(axis=0) if len(buf.cpu_v0) else np.zeros(3, dtype=np.float32)
                world = (buf_model[:3, :3] @ centroid) + buf_model[:3, 3]
                return -float(np.linalg.norm(world - eye_pos))

            translucent.sort(key=_centroid_dist)
            self._ctx.enable(mgl.BLEND)
            self._ctx.blend_func = _BLEND_KEEP_ALPHA
            self._active_fbo.depth_mask = False
            # Two sub-passes, far wall first, rather than culling one away.
            #
            # With depth write off, a body's own faces are drawn in raw
            # mesh-triangle order rather than depth-sorted, so a hidden face
            # can land after the visible one and wrongly overwrite it. That
            # was originally fixed by culling back faces outright -- which
            # also threw away the far wall, and with it half the body's
            # opacity: a solid at alpha 0.2 showed one layer (0.2) where the
            # reference shows two (1 - 0.8^2 = 0.36). Measured against
            # OpenSCAD on BOSL2's expose_anchors() example, whose translucent
            # cube came out 204 on a 255 background where the reference gives
            # 163 -- pale enough to read as no cube at all in a small docs
            # image.
            #
            # Ordering by cull mode gets both: back faces then front faces is
            # exactly the near/far order the raw triangle order could not be
            # trusted to give.
            self._ctx.enable(mgl.CULL_FACE)
            for cull in ("front", "back"):
                self._ctx.cull_face = cull
                # Culling the FRONT leaves the far wall, so the faces this
                # sub-pass draws are backfaces by design.
                far_wall = (cull == "front")
                for buf, buf_model, color in translucent:
                    self._prog["model"].write(buf_model.T.tobytes())
                    self._prog["mvp"].write((proj @ view @ buf_model).T.astype(np.float32).tobytes())
                    # uses_vertex_color buffers carry their real per-triangle
                    # alpha in in_vcolor.a already -- color[3] here is just a
                    # dummy <1.0 marker used to route the buffer into this
                    # pass, and must not also multiply into the real alpha.
                    uniform_color = (*color[:3], 1.0) if buf.uses_vertex_color else color
                    self._prog["object_color"].value = uniform_color
                    # Light the far wall with the object colour rather than
                    # the magenta inverted-normal cue. That cue is for the
                    # opposite case -- a backface visible through a closed
                    # OPAQUE body means something is genuinely wrong -- but
                    # seeing the inside of a translucent one is the whole
                    # point, and it came out solid magenta without this.
                    self._prog["flat_preview"].value = (
                        True if far_wall else (buf.flat_preview or self.light_backfaces))
                    # Only translucent bodies get the glass treatment; every
                    # other pass sets this back to 0.
                    self._prog["glass"].value = self.glass_translucent
                    buf.vao.render()
            self._ctx.cull_face = "back"        # moderngl's default
            self._ctx.disable(mgl.CULL_FACE)
            self._active_fbo.depth_mask = True
            self._ctx.disable(mgl.BLEND)

        # --- Pass 1c: the X-ray flashlight ---
        # The opaque pass left a hole where the beam falls, so these draws
        # layer into it. Far-to-near by centroid and back faces before front,
        # for the same reason Pass 1b does: with depth writes off, raw
        # triangle order cannot be trusted to composite near over far.
        #
        # Known limit: ordering is per BUFFER, so one body enclosing its own
        # void composites its shells in mesh order. Splitting a body into its
        # boundary shells (connected components, ordered by nesting depth)
        # would fix that, and is the next thing to do here.
        if self.torch_on and opaque_bufs:
            self._prog["beam_pass"].value = 2
            self._ctx.enable(mgl.BLEND)
            self._ctx.blend_func = _BLEND_KEEP_ALPHA
            self._active_fbo.depth_mask = False
            # Draw only what the opaque pass HID: a reversed depth test picks
            # out fragments behind the surface already on screen. That is the
            # whole trick -- hidden geometry is added over an intact model
            # rather than exposed through a hole in it.
            self._ctx.depth_func = ">"
            self._ctx.enable(mgl.CULL_FACE)

            lit = [(buf, bm) for buf, bm in zip(opaque_bufs, buf_models)
                   if buf.program is self._prog]

            def _torch_dist(item):
                buf, buf_model = item
                centroid = (buf.cpu_v0.mean(axis=0) if len(buf.cpu_v0)
                            else np.zeros(3, dtype=np.float32))
                world = (buf_model[:3, :3] @ centroid) + buf_model[:3, 3]
                return -float(np.linalg.norm(world - eye_pos))

            lit.sort(key=_torch_dist)
            for buf, _bm in lit:
                self._ensure_shells(buf)

            for far_wall in (True, False):
                for buf, buf_model in lit:
                    base = self.buffer_color(buf)
                    self._prog["model"].write(buf_model.T.tobytes())
                    self._prog["mvp"].write(
                        (proj @ view @ buf_model).T.astype(np.float32).tobytes())
                    self._prog["object_color"].value = (
                        (*base[:3], 1.0) if buf.uses_vertex_color else base)
                    self._prog["flat_preview"].value = (
                        True if far_wall else (buf.flat_preview or self.light_backfaces))
                    self._prog["glass"].value = self.torch_glass

                    if not buf.shells:
                        # One shell: the plain two-sub-pass order is already
                        # right, and there is nothing to sort.
                        self._ctx.cull_face = "front" if far_wall else "back"
                        self._prog["beam_dim"].value = 1.0
                        self._prog["beam_spec"].value = 0.0 if far_wall else 1.0
                        buf.vao.render()
                        continue

                    # Nested shells, composited in true depth order.
                    #
                    # A shell's far side is the farthest thing in the stack
                    # when the shell is outermost, and its near side is the
                    # farthest when it is innermost -- so the two sub-passes
                    # walk the nesting in OPPOSITE directions: outward-in for
                    # far sides, inward-out for near sides.
                    #
                    # And a cavity is wound inside-out: its normals face into
                    # the void, so what GL calls a front face is its FAR
                    # side, the reverse of a solid shell. Flipping the cull
                    # for void shells normalises that, after which depth
                    # order is all that is left to get right.
                    ordered = sorted(buf.shells, key=lambda sh: sh["depth"],
                                     reverse=not far_wall)
                    deepest = max(sh["depth"] for sh in buf.shells) or 1
                    for sh in ordered:
                        solid_cull = "front" if far_wall else "back"
                        flipped = {"front": "back", "back": "front"}[solid_cull]
                        self._ctx.cull_face = flipped if sh["is_void"] else solid_cull
                        # Deeper shells render darker, so the stack reads as
                        # a stack instead of one flat wash.
                        t = sh["depth"] / deepest
                        self._prog["beam_dim"].value = (
                            1.0 + (self.torch_depth_dim - 1.0) * t)
                        self._prog["beam_spec"].value = (
                            1.0 if (not far_wall and sh["depth"] == 0) else 0.0)
                        sh["vao"].render()

            self._ctx.cull_face = "back"
            self._ctx.disable(mgl.CULL_FACE)
            self._ctx.depth_func = "<"
            self._active_fbo.depth_mask = True
            self._ctx.disable(mgl.BLEND)
            self._prog["beam_pass"].value = 0

        if self.show_edges:
            if self._edge_prog is not None:
                for buf, buf_model in zip(opaque_bufs, buf_models):
                    # Built here rather than at upload: the GL context is
                    # certainly current inside paint, which is not true of
                    # every caller that flips show_edges.
                    self._ensure_edge_buffer(buf)
                    if buf.edge_vao is not None:
                        self._edge_prog["mvp"].write(
                            (proj @ view @ buf_model).T.astype(np.float32).tobytes()
                        )
                        # The body's own colour, blended halfway to white --
                        # what the reference draws edges in, measured from
                        # it: a blue cube gets (127,127,255), a red one
                        # (255,127,127). A single dark grey for every body
                        # was fine on a large shape and destroyed a small
                        # one: BOSL2's debug_vnf() labels are extruded text
                        # a few pixels across, so the wireframe covered the
                        # glyphs completely and every number came out black
                        # instead of the blue and red it colours them.
                        base = self.buffer_color(buf)
                        self._edge_prog["edge_color"].value = (
                            0.5 + 0.5 * float(base[0]),
                            0.5 + 0.5 * float(base[1]),
                            0.5 + 0.5 * float(base[2]),
                        )
                        buf.edge_vao.render(mgl.LINES)

        # Raw line/point geometry uploaded via upload_lines/upload_points (data
        # viewers: wireframes, vertex markers), then per-viewer overlay hook
        # (blinking selection markers etc.), before axes so ghost/highlight
        # passes below still correctly composite over everything.
        self._render_simple_lines(mvp)
        self._render_simple_points(mvp, eye_pos, L_world)
        if extra_paint is not None:
            extra_paint(mvp)

        # Axes and labels render before the ghost pass so that background ghost
        # geometry correctly composites over them — axes "show through" the ghost.
        if self.show_axes and self._gizmo_prog is not None:
            self._render_axes(mvp)

        if self.show_axes and self.show_scale_markers and self._label_prog is not None:
            self._render_axis_labels(mvp)

        # --- Pass 2: background ghosts (%) — translucent, no depth write ---
        bg_bufs = [buf for buf in drawn if buf.role == "background"]
        if bg_bufs:
            self._ctx.enable(mgl.BLEND)
            self._ctx.blend_func = _BLEND_KEEP_ALPHA
            self._active_fbo.depth_mask = False
            self._ctx.enable(mgl.CULL_FACE)
            # A ghost face coplanar with a solid one (`%cube(10); cube(10);`)
            # ties it in depth, and different triangulations break the tie
            # differently pixel by pixel: Z-fighting. Pull ghosts towards the
            # camera so they always win a tie and tint the face evenly, as
            # they tint everything behind them. A shader bias, as the edges
            # use: glPolygonOffset did nothing on CI's software GL.
            self._prog["depth_bias"].value = 0.00001
            for buf in bg_bufs:
                m = drag_model(buf)
                self._prog["model"].write(m.T.tobytes())
                self._prog["mvp"].write((proj @ view @ m).T.astype(np.float32).tobytes())
                self._prog["object_color"].value = _BACKGROUND_COLOR
                self._prog["flat_preview"].value = buf.flat_preview or self.light_backfaces
                self._prog["glass"].value = 0.0
                buf.vao.render()
            self._prog["depth_bias"].value = 0.0
            self._ctx.disable(mgl.CULL_FACE)
            self._active_fbo.depth_mask = True
            self._ctx.disable(mgl.BLEND)

        # --- Pass 3: highlighted bodies (#) — drawn see-through, never solid ---
        # `#` marks something to look at, not something to look at the
        # outside of: the reference draws it in transparent red and you can
        # see what is behind it. That is the whole treatment, whether the
        # body is part of the model (`#` on a union operand) or not (`#` on
        # what a difference subtracts, which is what makes the cut visible).
        #
        # Back faces are culled so the far wall of a box does not show
        # through the near one and read as solid.
        hi_bufs = [buf for buf in drawn
                   if buf.role in ("highlight", "highlight_ghost")]
        if hi_bufs:
            self._ctx.enable(mgl.BLEND)
            self._ctx.blend_func = _BLEND_KEEP_ALPHA
            self._active_fbo.depth_mask = False
            self._ctx.enable(mgl.CULL_FACE)
            # Same depth tie as the ghost pass: `#` on a body coplanar with
            # the model's faces.
            self._prog["depth_bias"].value = 0.00001
            for buf in hi_bufs:
                m = drag_model(buf)
                self._prog["model"].write(m.T.tobytes())
                self._prog["mvp"].write((proj @ view @ m).T.astype(np.float32).tobytes())
                # Measured, not guessed: below about 0.4 the wash lands
                # within a shade of the untouched colour and reads as no
                # highlight at all.
                self._prog["object_color"].value = _HIGHLIGHT_COLOR
                self._prog["flat_preview"].value = buf.flat_preview or self.light_backfaces
                self._prog["glass"].value = 0.0
                buf.vao.render()
            self._prog["depth_bias"].value = 0.0
            self._ctx.disable(mgl.CULL_FACE)
            self._active_fbo.depth_mask = True
            self._ctx.disable(mgl.BLEND)

        if self.show_crosshairs and self._gizmo_prog is not None:
            self._render_crosshairs(mvp)

        # Draw gizmo on top (no depth test so it's always visible)
        if self.show_gizmo and self.selected_id is not None and self._gizmo_prog is not None:
            self._render_gizmo(mvp)

    def _render_gizmo(self, mvp: np.ndarray):
        bbox = self._selected_buffer_bbox()
        if bbox is None:
            return
        center, _ = bbox
        scale = self.camera.distance * GIZMO_SCALE

        if self.gizmo_type == 0:
            if np.any(self.drag_offset != 0):
                center = center + self.drag_offset
            geo = _build_gizmo_geo(center, scale, self.active_gizmo_axis)
        elif self.gizmo_type in EXTRUDE_GIZMOS:
            # One arrow, up Z: an extrusion only ever grows along Z. Its tip
            # follows the drag, as the translate arrow's does.
            geo = _build_gizmo_geo(center + self.drag_offset, scale,
                                   self.active_gizmo_axis, axes=(2,))
        elif self.gizmo_type == 1:
            geo = _build_rotate_gizmo_geo(center, scale, self.active_gizmo_axis)
        else:
            geo = _build_scale_gizmo_geo(center, scale, self.active_gizmo_axis)

        if self._gizmo_vbo is not None:
            self._gizmo_vao.release()
            self._gizmo_vbo.release()

        self._gizmo_vbo = self._ctx.buffer(geo.tobytes())
        self._gizmo_vao = self._ctx.vertex_array(
            self._gizmo_prog,
            [(self._gizmo_vbo, "3f 3f", "in_position", "in_color")],
        )

        self._ctx.disable(mgl.DEPTH_TEST)
        self._gizmo_prog["mvp"].write(mvp.T.astype(np.float32).tobytes())
        self._gizmo_vao.render()
        self._ctx.enable(mgl.DEPTH_TEST)

    # How far the grid sits from the background towards the axes. A half-way
    # mix read as a second set of axes rather than as backdrop; a quarter of
    # the way keeps it clearly subordinate to the axes drawn over it.
    GRID_AXES_MIX = 0.25

    @property
    def grid_color(self) -> tuple:
        """The XY-plane grid's colour: 75% background, 25% axes. Derived
        rather than stored so it tracks a colour-scheme change on its own --
        there is no combination of background and axes colours for which a
        fixed grid colour stays legible against one without disappearing into
        the other."""
        m = self.GRID_AXES_MIX
        return tuple(b * (1.0 - m) + a * m
                     for b, a in zip(self.bg_color[:3], self.axes_color[:3]))

    def _visible_halves(self, mvp, L: float, ai: int):
        """_axis_halves, each trimmed to what the view shows (_clip_to_view)."""
        out = []
        # In perspective clip w is the depth in front of the eye. In
        # orthographic it is 1 everywhere and nothing is behind the eye, so
        # there is no limit: 1e-3 * distance there passed 1 at distance
        # 1000 and every axis vanished on zooming out.
        w_min = 0.0 if self.camera.orthographic else 1e-3 * self.camera.distance
        for sign, start, end in _axis_halves(self.camera, L, ai):
            span = _clip_to_view(mvp, ai, sign, start, end, w_min)
            if span is not None:
                out.append((sign, *span))
        return out

    def _render_axes(self, mvp: np.ndarray):
        L       = _axis_extent(self.camera)
        label_spacing, major_spacing, minor_spacing = _drawn_spacings(L)
        red   = np.array([0.85, 0.15, 0.15], dtype=np.float32)
        green   = np.array([0.15, 0.65, 0.15], dtype=np.float32)
        blue   = np.array([0.25, 0.35, 0.9], dtype=np.float32)
        gray    = np.array(self.axes_color[:3], dtype=np.float32)
        axis_colors = [red, green, blue];

        # Tick sizes: minor ~24 px, major exactly 2×; ticks extend in the
        # positive perpendicular direction only.
        w, h = self._viewport
        px_to_world = (self.camera.distance
                       * math.tan(math.radians(self.camera.fov / 2))
                       / max(h, 1))
        minor_len = px_to_world * 24
        tick_len  = minor_len * 2

        rows: list[np.ndarray] = []

        # Each axis goes out as a chain of short segments -- positive in
        # the axis colour, negative in light gray. See _axis_spans for why
        # it is not one line.
        for i in range(3):
            for sign, start, end in self._visible_halves(mvp, L, i):
                color = axis_colors[i] if sign > 0.0 else gray
                for t0, t1 in _axis_spans(end, minor_spacing, start):
                    p0 = np.zeros(3, dtype=np.float32)
                    p1 = np.zeros(3, dtype=np.float32)
                    p0[i] = sign * t0
                    p1[i] = sign * t1
                    rows.append(np.concatenate([p0, color]))
                    rows.append(np.concatenate([p1, color]))

        # Suppress (and, before that, thin) minor ticks for axes nearing
        # end-on to the camera -- same helper _axis_tick_world_points uses
        # to do the same for labels.
        end_on_axis, tick_stride = _axis_density(self.camera)

        # Tick marks:
        #   X-axis → perpendicular in Y
        #   Y-axis → perpendicular in X
        #   Z-axis → perpendicular in Y
        perp_axis = [1, 0, 1]   # which axis the tick extends along
        minor_len_actual = tick_len * 0.5
        major_steps = max(1, round(major_spacing / minor_spacing))

        # Ticks are scale markers, like the labels: NoScales / View ▸ Show
        # Scale Markers hides both, leaving the bare axes (#777).
        for ai in range(3):
            if not (self.show_scale_markers and minor_spacing > 0):
                break
            for sign, start, end in self._visible_halves(mvp, L, ai):
                for k in range(max(1, math.ceil(start / minor_spacing - 1e-9)),
                               math.floor(end / minor_spacing * (1 + 1e-9)) + 1):
                    if not _tick_is_drawn(k, major_steps, end_on_axis[ai], tick_stride[ai]):
                        continue
                    pos = sign * k * minor_spacing
                    length = tick_len if k % major_steps == 0 else minor_len_actual
                    pi = perp_axis[ai]
                    p0 = np.zeros(3, dtype=np.float32)
                    p1 = np.zeros(3, dtype=np.float32)
                    p0[ai] = float(pos)
                    p1[ai] = float(pos)
                    p0[pi] = 0.0
                    p1[pi] = float(length)
                    color = axis_colors[ai] if sign > 0.0 else gray
                    rows.append(np.concatenate([p0, color]))
                    rows.append(np.concatenate([p1, color]))

        # XY-plane grid, one line per minor tick, into its OWN buffer --
        # it has to be a separate draw, not more rows appended to the axes.
        # Every grid line lies in the same z=0 plane as the axes and their
        # ticks, and a tick runs right along a grid line, so the two are
        # exactly coincident. Ordering within one draw does not settle that:
        # a grid line spans -L..+L while a tick spans a few pixels, and
        # interpolating depth across those very different lengths leaves the
        # shared pixels differing in the last bits either way -- classic
        # z-fighting, which showed up as ticks disappearing into the grid.
        # Drawing the grid first with depth WRITES off fixes it outright:
        # the grid never lands in the depth buffer, so the ticks drawn after
        # it always win, while the grid is still depth-TESTED and so stays
        # correctly hidden behind solid geometry.
        grid = np.array(self.grid_color, dtype=np.float32)
        grid_rows: list[np.ndarray] = []
        if self.show_grid and minor_spacing > 0:
            # Round the target, as the axes are, so the grid follows a view
            # zoomed in away from the origin (#984).
            c = [float(self.camera.target[i]) for i in range(2)]
            for ai in range(2):
                other = 1 - ai
                # One line each way: parallel to Y at x=pos, and to X at y=pos.
                for j in range(math.ceil((c[ai] - L) / minor_spacing),
                               math.floor((c[ai] + L) / minor_spacing) + 1):
                    if j == 0:
                        continue          # the axis itself
                    p0 = np.zeros(3, dtype=np.float32)
                    p1 = np.zeros(3, dtype=np.float32)
                    p0[ai] = p1[ai] = float(j * minor_spacing)
                    p0[other] = c[other] - float(L)
                    p1[other] = c[other] + float(L)
                    grid_rows.append(np.concatenate([p0, grid]))
                    grid_rows.append(np.concatenate([p1, grid]))

        geo = np.array(rows, dtype=np.float32)

        if self._axes_vbo is not None:
            self._axes_vao.release()
            self._axes_vbo.release()
            self._axes_vbo = self._axes_vao = None
        # Every axis can be out of view (zoomed in off to one side), which
        # _visible_halves reports as nothing to draw. moderngl refuses an
        # empty buffer, and raising here aborted the rest of the frame.
        if len(geo):
            self._axes_vbo = self._ctx.buffer(geo.tobytes())
            self._axes_vao = self._ctx.vertex_array(
                self._gizmo_prog,
                [(self._axes_vbo, "3f 3f", "in_position", "in_color")],
            )

        if self._grid_vbo is not None:
            self._grid_vao.release()
            self._grid_vbo.release()
            self._grid_vbo = self._grid_vao = None
        if grid_rows:
            self._grid_vbo = self._ctx.buffer(np.array(grid_rows, dtype=np.float32).tobytes())
            self._grid_vao = self._ctx.vertex_array(
                self._gizmo_prog,
                [(self._grid_vbo, "3f 3f", "in_position", "in_color")],
            )

        self._gizmo_prog["mvp"].write(mvp.T.astype(np.float32).tobytes())
        self._ctx.enable(mgl.BLEND)
        self._ctx.blend_func = _BLEND_KEEP_ALPHA
        # GL_LINE_SMOOTH is intentionally left off here: its coverage-based
        # antialiasing halves the alpha of axis-aligned lines (which fall
        # exactly between pixel columns/rows), washing out the axis colors.
        if self._grid_vao is not None:
            # depth_mask lives on the FRAMEBUFFER, not the context -- setting
            # self._ctx.depth_mask just creates a Python attribute moderngl
            # never looks at, so GL kept writing grid depth and the ticks
            # went on z-fighting exactly as before. Use the same _active_fbo
            # handle paint() resolves for the blended passes, not
            # self._ctx.fbo, so this is the framebuffer Qt actually gave us.
            self._active_fbo.depth_mask = False
            self._grid_vao.render(mgl.LINES)
            self._active_fbo.depth_mask = True
        # Depth clamp: the part of an axis nearer than the near plane is
        # drawn at the near depth rather than cut off (see _clip_to_view),
        # still in front of the model, which lies past the near plane.
        if self._axes_vao is not None:
            self._ctx.enable_direct(0x864F)   # GL_DEPTH_CLAMP
            self._axes_vao.render(mgl.LINES)
            self._ctx.disable_direct(0x864F)
        self._ctx.disable(mgl.BLEND)

    def _render_crosshairs(self, mvp: np.ndarray):
        half = self.camera.distance * 2.5 / 12.0
        s = 1.0 / math.sqrt(3.0)
        dirs = [
            np.array([ s,  s,  s], dtype=np.float32),
            np.array([-s,  s,  s], dtype=np.float32),
            np.array([-s, -s,  s], dtype=np.float32),
            np.array([ s, -s,  s], dtype=np.float32),
        ]
        c = self.camera.target
        color = np.array(self.axes_color[:3], dtype=np.float32)
        rows = []
        for d in dirs:
            p0 = c - d * half
            p1 = c + d * half
            rows.append(np.concatenate([p0, color]))
            rows.append(np.concatenate([p1, color]))

        geo = np.array(rows, dtype=np.float32)
        vbo = self._ctx.buffer(geo.tobytes())
        vao = self._ctx.vertex_array(
            self._gizmo_prog,
            [(vbo, "3f 3f", "in_position", "in_color")],
        )
        self._gizmo_prog["mvp"].write(mvp.T.astype(np.float32).tobytes())
        self._ctx.enable(mgl.BLEND)
        self._ctx.blend_func = _BLEND_KEEP_ALPHA
        self._ctx.enable_direct(0x0B20)  # GL_LINE_SMOOTH
        vao.render(mgl.LINES)
        self._ctx.disable_direct(0x0B20)
        self._ctx.disable(mgl.BLEND)
        vao.release()
        vbo.release()

    def _axis_tick_world_points(self) -> list[tuple[np.ndarray, str, int]]:
        """Return (world_position, text, axis_index) for every tick that should be labeled."""
        L = _axis_extent(self.camera)
        # Every major tick gets a label, so this walks the major spacing
        # rather than a separate (coarser) label spacing of its own.
        _label_spacing, spacing, _ = _drawn_spacings(L)
        end_on_axis, stride = _axis_density(self.camera)

        result = []
        if not spacing > 0:
            return result
        for ai in range(3):
            if end_on_axis[ai]:
                continue
            for sign, start, end in _axis_halves(self.camera, L, ai):
                for n in range(max(1, math.ceil(start / spacing - 1e-9)),
                               math.floor(end / spacing * (1 + 1e-9)) + 1):
                    if n % stride[ai] != 0:
                        continue
                    pos = sign * n * spacing
                    world = np.zeros(3, dtype=np.float64)
                    world[ai] = pos
                    result.append((world, _fmt_tick(pos, spacing), ai))
        return result

    def _edge_ruler_rect(self):
        """The window's (min, max) corners on the z=0 plane, or None unless
        the camera looks straight down at it."""
        fwd = self.camera.target - self.camera.eye_position()
        if abs(float(fwd[2])) < 0.99 * float(np.linalg.norm(fwd)):
            return None
        w, h = self._viewport
        corners = []
        for px, py in ((0, h), (w, 0)):
            o, d = self.camera_ray(px, py, w, h)
            corners.append(o[:2] - d[:2] * (float(o[2]) / float(d[2])))
        return np.minimum(*corners), np.maximum(*corners)

    def _get_label_texture(self, text: str, font_px: int) -> tuple[mgl.Texture, int, int]:
        """Return (texture, pixel_width, pixel_height) for a tick-label string, cached.

        `font_px` is the pixel size to rasterise at -- the label's on-screen
        height times _label_supersample. Drawing text at the size it will
        appear is what keeps it readable: rasterising once at a fixed large
        size and minifying to fit turns a small label into an illegible
        smudge, however good the filtering.

        Cache key includes axes_color so a color-theme change invalidates it,
        and font_px so two sizes never collide.
        """
        key = (text, self.axes_color, font_px)
        cached = self._label_tex_cache.get(key)
        if cached is not None:
            return cached

        font = QFont("Helvetica")
        font.setWeight(QFont.Weight.Light)
        font.setPixelSize(font_px)
        fm = QFontMetrics(font)
        tw = max(1, fm.horizontalAdvance(text))
        th = max(1, fm.height())

        r, g, b = (round(c * 255) for c in self.axes_color[:3])
        img = QImage(tw, th, QImage.Format.Format_RGBA8888)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setFont(font)
        painter.setPen(QColor(r, g, b))
        painter.drawText(0, fm.ascent(), text)
        painter.end()

        tex = self._ctx.texture((tw, th), 4, bytes(img.constBits()))
        # No mipmaps: the texture is already at its drawn size, and mip
        # levels would only reintroduce the transparent-black bleed.
        tex.filter = (mgl.LINEAR, mgl.LINEAR)

        result = (tex, tw, th)
        self._label_tex_cache[key] = result
        return result

    def _render_axis_labels(self, mvp: np.ndarray):
        w, h = self._viewport
        px_to_world = (self.camera.distance
                       * math.tan(math.radians(self.camera.fov / 2))
                       / max(h, 1))

        view = self.camera.view_matrix()
        right = view[0, :3].astype(np.float64)
        up = view[1, :3].astype(np.float64)
        # A label's on-screen height, worked out rather than assumed: the
        # billboard is sized in world units, so it is
        #     (th / ss / 2) * px_to_world * label_scale
        # in world units, and dividing by the world-per-screen-pixel at the
        # label's own depth gives 18 * (camera.distance / depth) pixels for
        # the sizing this has always used. Note it does NOT depend on the
        # viewport: the labels were ~21px in a 1080px window and ~21px in a
        # 240px docsgen image, which is 2% of one and 9% of the other.
        NOMINAL_PX = 18.0
        max_px = 0.04 * max(h, 1)

        tan_half = math.tan(math.radians(self.camera.fov / 2))
        eye = self.camera.eye_position().astype(np.float64)
        fwd = self.camera.target.astype(np.float64) - eye
        fwd /= float(np.linalg.norm(fwd)) or 1.0   # no 1e-9 floor: the camera can be closer (#568)
        ss = self._label_supersample

        # Labels sit on the negative perpendicular side (opposite the ticks).
        perp_axis = [1, 0, 1]  # must match _render_axes

        self._ctx.enable(mgl.BLEND)
        self._ctx.blend_func = _BLEND_KEEP_ALPHA
        # Depth TEST stays on, so a label is still hidden behind solid
        # geometry -- but it writes no depth of its own. A label is a
        # rectangular billboard with a mostly empty texture and nothing
        # behind it should ever be occluded by the empty part; the ghost (%)
        # and highlight (#) passes run after this one and were being
        # depth-rejected across the whole quad, leaving a crisp rectangle of
        # background in a see-through body wherever a number sat in front of
        # it. Discarding empty texels (see _LABEL_FRAG) is not enough on its
        # own: an antialiased edge texel is faint but not empty, so it still
        # wrote depth and still cut its own pixel out.
        self._active_fbo.depth_mask = False
        self._label_prog["mvp"].write(mvp.T.astype(np.float32).tobytes())
        self._label_prog["tex"].value = 0

        edges = self._edge_ruler_rect() if self.edge_rulers else None

        for world_pos, text, ai in self._axis_tick_world_points():
            # Perspective makes a world-sized billboard shrink with depth,
            # so each label is measured at its own: an orthographic camera
            # has no such falloff and uses the camera distance throughout.
            if self.camera.orthographic:
                depth = float(self.camera.distance)
            else:
                depth = max(float(np.dot(world_pos - eye, fwd)), float(self.camera.distance) * 1e-6)
            world_per_px = 2.0 * depth * tan_half / max(h, 1)

            # Cap only. Under 4% of the viewport a label keeps exactly the
            # size it has always had, falloff and all.
            natural_px = NOMINAL_PX * (float(self.camera.distance) / depth)
            px = min(natural_px, max_px)

            # QFontMetrics.height() runs ~20% above the requested pixel
            # size, and height() is what the billboard is sized from.
            font_px = max(6, int(round(px * ss / 1.2)))
            tex, tw, th = self._get_label_texture(text, font_px)
            # Land on px exactly rather than trusting the requested size.
            fit = px / max(th / ss, 1e-6)
            half_w = (tw / ss / 2) * world_per_px * fit
            half_h = (th / ss / 2) * world_per_px * fit

            perp_dir = np.zeros(3, dtype=np.float64)
            perp_dir[perp_axis[ai]] = -1.0
            center = world_pos + perp_dir * (half_h + (px * 0.5) * world_per_px)
            if edges is not None and ai < 2:
                # An X label moves in Y and a Y label in X, just far enough
                # to sit wholly inside the window: unmoved while its axis is
                # in view, on the edge once the axis is not.
                k = 1 - ai
                half = (half_h if ai == 0 else half_w) + 0.25 * px * world_per_px
                lo, hi = edges[0][k] + half, edges[1][k] - half
                if lo <= hi:
                    center[k] = min(max(center[k], lo), hi)

            tex.use(location=0)
            self._label_prog["center"].write(center.astype(np.float32).tobytes())
            self._label_prog["right"].write(right.astype(np.float32).tobytes())
            self._label_prog["up"].write(up.astype(np.float32).tobytes())
            self._label_prog["half_size"].write(np.array([half_w, half_h], dtype=np.float32).tobytes())
            self._label_quad_vao.render(mgl.TRIANGLE_FAN)

        self._active_fbo.depth_mask = True
        self._ctx.disable(mgl.BLEND)

    def hold_drag(self):
        """Keep drawing the selection where the current drag put it.

        Called as a translate/rotate/scale drag is released. Its edit
        starts a render, and until that lands the viewport would otherwise
        show the part back where it started -- for seconds, on a model that
        takes seconds to render (#817). The next `load_geometry` drops it.
        """
        m = np.eye(4, dtype=np.float32)
        bbox = self._selected_buffer_bbox()
        if np.any(self.drag_offset != 0):
            m[:3, 3] = self.drag_offset
        elif self.drag_rotation_axis >= 0 and bbox is not None:
            m = _rotation_model(bbox[0], self.drag_rotation_axis, self.drag_rotation_angle)
        elif self.drag_scale_axis >= 0 and bbox is not None:
            m = _scale_model(bbox[0], self.drag_scale_axis,
                             self.drag_scale_factor, self.drag_scale_uniform)
        self.held_model = m if self.held_model is None else m @ self.held_model

    def is_selected_buffer(self, buf) -> bool:
        return ((self.selected_id is not None and self.selected_id in buf.original_ids)
                or not self.selected_group.isdisjoint(buf.original_ids))

    def _selected_buffer_bbox(self) -> Optional[tuple[np.ndarray, float]]:
        if self.selected_id is None:
            return None
        # The selected triangles of every buffer: a body can span several
        # (one per colour), and a buffer can hold more than the selection.
        all_v = self._selected_vertices()
        if all_v is None or len(all_v) == 0:
            return None
        if self.held_model is not None:
            # Where the part is drawn, so the gizmo, the next drag's pivot
            # and its commit all follow a held drag (#817).
            all_v = all_v @ self.held_model[:3, :3].T + self.held_model[:3, 3]
        bb_min = all_v.min(axis=0)
        bb_max = all_v.max(axis=0)
        center = ((bb_min + bb_max) / 2).astype(np.float32)
        extent = float(np.linalg.norm(bb_max - bb_min))
        return center, extent

    def selected_z_range(self) -> Optional[tuple]:
        """(zmin, zmax) of the selection, for the extrude preview."""
        if self.selected_id is None:
            return None
        v = self._selected_vertices()
        if v is None or len(v) == 0:
            return None
        return float(v[:, 2].min()), float(v[:, 2].max())

    def selected_is_2d(self) -> bool:
        """Is the selection a 2D shape -- drawn as the flat preview slab?"""
        if self.selected_id is None:
            return False
        matches = [buf for buf in self._buffers if self.is_selected_buffer(buf)]
        return bool(matches) and all(buf.flat_preview for buf in matches)

    def pick_gizmo_axis(self, px: float, py: float, w: int, h: int) -> int:
        """Return which gizmo axis (0=X,1=Y,2=Z) is under the pixel, or -1."""
        if self.gizmo_type == 0:
            return self._pick_translate_axis(px, py, w, h)
        elif self.gizmo_type in EXTRUDE_GIZMOS:
            return 2 if self._pick_translate_axis(px, py, w, h) == 2 else -1
        elif self.gizmo_type == 1:
            return self._pick_rotate_axis(px, py, w, h)
        else:
            return self._pick_translate_axis(px, py, w, h)  # scale uses same arrow shape

    def _pick_translate_axis(self, px: float, py: float, w: int, h: int) -> int:
        bbox = self._selected_buffer_bbox()
        if bbox is None:
            return -1
        center, _ = bbox
        if np.any(self.drag_offset != 0):
            center = center + self.drag_offset
        scale = self.camera.distance * GIZMO_SCALE

        aspect = w / h if h > 0 else 1.0
        view = self.camera.view_matrix()
        proj = self.camera.projection_matrix(aspect)
        vp = proj @ view

        def to_screen(p: np.ndarray):
            p4 = np.array([p[0], p[1], p[2], 1.0], dtype=np.float64)
            clip = vp @ p4
            if abs(clip[3]) < 1e-8:
                return None
            ndc = clip[:3] / clip[3]
            return np.array([(ndc[0] + 1) * 0.5 * w, (1 - ndc[1]) * 0.5 * h])

        mouse = np.array([px, py])
        sc = to_screen(center)
        if sc is None:
            return -1

        best_dist, best_axis = 12.0, -1
        for ai, ad in enumerate([np.array([scale, 0, 0]),
                                  np.array([0, scale, 0]),
                                  np.array([0, 0, scale])]):
            st = to_screen(center + ad)
            if st is None:
                continue
            seg = st - sc
            seg_len_sq = float(np.dot(seg, seg))
            if seg_len_sq < 1e-6:
                continue
            t = float(np.clip(np.dot(mouse - sc, seg) / seg_len_sq, 0.0, 1.0))
            dist = float(np.linalg.norm(mouse - (sc + t * seg)))
            if dist < best_dist:
                best_dist, best_axis = dist, ai
        return best_axis

    def _pick_rotate_axis(self, px: float, py: float, w: int, h: int) -> int:
        bbox = self._selected_buffer_bbox()
        if bbox is None:
            return -1
        center, _ = bbox
        scale = self.camera.distance * GIZMO_SCALE

        aspect = w / h if h > 0 else 1.0
        view = self.camera.view_matrix()
        proj = self.camera.projection_matrix(aspect)
        vp = proj @ view

        def to_screen(p: np.ndarray):
            p4 = np.array([p[0], p[1], p[2], 1.0], dtype=np.float64)
            clip = vp @ p4
            if abs(clip[3]) < 1e-8:
                return None
            ndc = clip[:3] / clip[3]
            return np.array([(ndc[0] + 1) * 0.5 * w, (1 - ndc[1]) * 0.5 * h])

        mouse = np.array([px, py])
        n_sample = 32
        angles = np.linspace(0, 2 * math.pi, n_sample, endpoint=False)
        best_dist, best_axis = 12.0, -1

        for ai in range(3):
            p1 = _AXES_PERP1[ai].astype(np.float64)
            p2 = _AXES_PERP2[ai].astype(np.float64)
            pts = center + scale * (np.cos(angles)[:, None] * p1 + np.sin(angles)[:, None] * p2)
            screen = [to_screen(p) for p in pts]
            for i in range(n_sample):
                j = (i + 1) % n_sample
                s0, s1 = screen[i], screen[j]
                if s0 is None or s1 is None:
                    continue
                seg = s1 - s0
                seg_sq = float(np.dot(seg, seg))
                if seg_sq < 1e-6:
                    dist = float(np.linalg.norm(mouse - s0))
                else:
                    t = float(np.clip(np.dot(mouse - s0, seg) / seg_sq, 0.0, 1.0))
                    dist = float(np.linalg.norm(mouse - (s0 + t * seg)))
                if dist < best_dist:
                    best_dist, best_axis = dist, ai
        return best_axis

    def camera_ray(self, px: float, py: float, w: int, h: int) -> tuple[np.ndarray, np.ndarray]:
        view = self.camera.view_matrix()
        if self.camera.stereo and w >= 2:
            # Side by side: the ray through the panel the pointer is in, from
            # that panel's eye, as paint() draws them. With the whole width
            # and the centre eye, a double-click picked a point half a view
            # away from the one under the pointer.
            half = w / 2.0
            panel = 1 if px >= half else 0
            views = self.camera.stereo_view_matrices(int(half), h)
            if self.camera.wall_eyed:
                views = views[::-1]
            view, px, w = views[panel], px - panel * half, half
        aspect = w / h if h > 0 else 1.0
        proj = self.camera.projection_matrix(aspect)
        inv_vp = np.linalg.inv((proj @ view).astype(np.float64))

        ndc_x = (2.0 * px / w) - 1.0
        ndc_y = 1.0 - (2.0 * py / h)

        near_h = inv_vp @ np.array([ndc_x, ndc_y, -1.0, 1.0])
        far_h  = inv_vp @ np.array([ndc_x, ndc_y,  1.0, 1.0])
        near_h /= near_h[3]
        far_h  /= far_h[3]

        origin = near_h[:3].astype(np.float32)
        direction = (far_h[:3] - near_h[:3]).astype(np.float32)
        norm = np.linalg.norm(direction)
        if norm > 0:
            direction /= norm
        return origin, direction

    def ray_cast(self, ray_origin: np.ndarray, ray_dir: np.ndarray) -> Optional[int]:
        best_t = np.inf
        best_id = None
        for buf in self._buffers:
            if buf.role == "background" or len(buf.tri_ids) == 0:
                continue
            idx, t = _moller_trumbore_batch(ray_origin, ray_dir,
                                            buf.cpu_v0, buf.cpu_v1, buf.cpu_v2)
            if idx is not None and t < best_t:
                best_t = t
                best_id = int(buf.tri_ids[idx])
        return best_id

    def ray_cast_point(self, ray_origin: np.ndarray, ray_dir: np.ndarray):
        """Nearest surface hit, with the geometry needed to snap to it.

        ray_cast() answers "what did I click on" and throws the position
        away. Measuring needs the position, and the triangle it landed in,
        so the click can be pulled onto a corner or an edge.

        Returns (world_point, (v0, v1, v2), buffer) or None.
        """
        best_t = np.inf
        best = None
        for buf in self._buffers:
            if buf.role == "background" or len(buf.cpu_v0) == 0:
                continue
            idx, t = _moller_trumbore_batch(ray_origin, ray_dir,
                                             buf.cpu_v0, buf.cpu_v1, buf.cpu_v2)
            if idx is not None and t < best_t:
                best_t = t
                best = (buf, int(idx))
        if best is None:
            return None
        buf, idx = best
        point = np.asarray(ray_origin, dtype=np.float64) + best_t * np.asarray(ray_dir, dtype=np.float64)
        tri = (np.asarray(buf.cpu_v0[idx], dtype=np.float64),
                np.asarray(buf.cpu_v1[idx], dtype=np.float64),
                np.asarray(buf.cpu_v2[idx], dtype=np.float64))
        return point, tri, buf, idx

    # Offsets tried when the ray through the cursor misses, nearest first.
    # A corner on the silhouette is the worst case for an exact ray -- it
    # grazes the surface and misses -- and it is also precisely where
    # someone measuring wants to click.
    _SNAP_PROBES = [(0.0, 0.0)] + [
        (r * dx, r * dy)
        for r in (3.0, 6.0, 10.0)
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1),
                        (0.7, 0.7), (-0.7, 0.7), (0.7, -0.7), (-0.7, -0.7))
    ]

    @staticmethod
    def _topology(buf):
        """The buffer's MeshTopology, built on first use and dropped with the
        buffer at the next render (~0.1 s for 110K triangles, ~0.65 s for
        680K)."""
        topo = getattr(buf, "_topology", None)
        if topo is None:
            from .mesh_features import MeshTopology
            topo = buf._topology = MeshTopology(buf.cpu_v0, buf.cpu_v1, buf.cpu_v2)
        return topo

    def _probe(self, px: float, py: float, w: int, h: int):
        """What a measuring click at (px, py) lands on: (hit, hole, missed).

        `hit` is ray_cast_point's, for the cursor or the nearest probe round
        it that hits. `hole` is the mesh_features.Hole the cursor itself is
        in, if any (#1270), and `missed` whether the cursor's own ray hit
        nothing, as it does looking straight through one."""
        origin, direction = self.camera_ray(px, py, w, h)
        hit = self.ray_cast_point(origin, direction)
        missed = hit is None
        t, hole = np.inf if missed else float(np.linalg.norm(hit[0] - origin)), None
        for buf in self._buffers:
            if buf.role == "background" or len(buf.cpu_v0) == 0:
                continue
            found = self._topology(buf).hole_through(origin, direction, t)
            if found is not None:
                t, hole = found
        if missed:
            for ox, oy in self._SNAP_PROBES[1:]:
                hit = self.ray_cast_point(*self.camera_ray(px + ox, py + oy, w, h))
                if hit is not None:
                    break
        return hit, hole, missed

    def snap_at(self, px: float, py: float, w: int, h: int):
        """Snap a click at (px, py) to the model. Returns (point, kind) or
        None if nothing is under or near the cursor."""
        hit, hole, missed = self._probe(px, py, w, h)
        if hit is None:
            return None if hole is None else (hole.centre.copy(), SNAP_HOLE)
        point, tri, buf, idx = hit
        aspect = w / h if h > 0 else 1.0
        mvp = self.camera.projection_matrix(aspect) @ self.camera.view_matrix()
        edges = feature_edges_of_triangle(buf.cpu_v0, buf.cpu_v1, buf.cpu_v2, idx)
        # The probe ray found the triangle; the snap is chosen against the
        # real cursor position, so an offset probe cannot drag the result
        # towards whichever neighbour it happened to land on.
        cursor_o, cursor_d = self.camera_ray(px, py, w, h)
        snap = choose_snap(point, tri, edges, cursor_o, cursor_d, mvp, px, py, w, h)
        rival = None if snap[1] == SNAP_FACE else snap[0]
        if hole is not None and hole_centre_wins(hole.centre, missed, rival, mvp, px, py, w, h):
            return hole.centre.copy(), SNAP_HOLE
        return snap

    def feature_at(self, px: float, py: float, w: int, h: int,
                   vertex_px: float = 14.0, edge_px: float = 10.0):
        """What the Measure Features tool would select at (px, py) (#1131).

        Returns (Feature, highlight segments) or None. Priority is vertex,
        edge midpoint, face centroid, edge, then face: the points first, as
        in choose_snap, because near any of them the edge or face under it
        is always at least as close. The centre of a hole the cursor is in
        (#1270) comes in where hole_centre_wins() says.
        """
        from .mesh_features import Feature
        hit, hole, missed = self._probe(px, py, w, h)
        aspect = w / h if h > 0 else 1.0
        mvp = self.camera.projection_matrix(aspect) @ self.camera.view_matrix()
        cursor_o, cursor_d = self.camera_ray(px, py, w, h)
        picked = rival = None
        if hit is not None:
            picked = self._feature_on(hit, cursor_o, cursor_d, mvp, px, py, w, h,
                                      vertex_px, edge_px)
            f = picked[0]
            if f.tag == "face cp":      # a blind hole's floor: under its rim's centre
                return picked
            if f.kind == "point":
                rival = f.point
            elif f.kind == "edge":
                rival = _closest_point_on_segment_to_ray(f.a, f.b, cursor_o, cursor_d)
        if hole is not None and hole_centre_wins(hole.centre, missed, rival, mvp, px, py,
                                                 w, h, vertex_px):
            return (Feature("point", hole.centre.copy(), "hole cp", diameter=hole.diameter),
                    hole.segments())
        return picked

    def _feature_on(self, hit, cursor_o, cursor_d, mvp, px, py, w, h, vertex_px, edge_px):
        """feature_at's choice among what the hit triangle offers."""
        from .mesh_features import Feature
        _point, tri, buf, idx = hit
        topo = self._topology(buf)
        verts = np.asarray(tri, dtype=np.float64)
        k = nearest_point_index(verts, mvp, px, py, w, h, vertex_px)
        if k >= 0:
            edges = topo.edges_at_vertex(topo.corner_vertex(idx, k))
            return Feature("point", verts[k], "vertex"), edges

        chains = [topo.edge_chain(e) for e in topo.feature_edges_of(idx)]
        if chains:
            mids = np.array([(a + b) / 2 for a, b in chains])
            j = nearest_point_index(mids, mvp, px, py, w, h, vertex_px)
            if j >= 0:
                return Feature("point", mids[j], "edge cp"), [chains[j]]
        face = topo.face_of(idx)
        if nearest_point_index(face.centroid[None, :], mvp, px, py, w, h, vertex_px) == 0:
            return Feature("point", face.centroid.copy(), "face cp", face=face), list(face.outline)
        if chains:
            pts = np.array([p for c in chains for p in c])
            found = nearest_segment_index(pts, [(2 * i, 2 * i + 1) for i in range(len(chains))],
                                          cursor_o, cursor_d, mvp, px, py, w, h, edge_px)
            if found is not None:
                a, b = chains[found[0]]
                return Feature("edge", (a + b) / 2, a=a, b=b), [(a, b)]
        return Feature("face", face.centroid.copy(), face=face), list(face.outline)

    def release(self):
        self._clear_buffers()
        self._release_anaglyph_targets()
        if self._gizmo_vbo is not None:
            self._gizmo_vao.release()
            self._gizmo_vbo.release()
            self._gizmo_vao = None
            self._gizmo_vbo = None
        if self._axes_vbo is not None:
            self._axes_vao.release()
            self._axes_vbo.release()
            self._axes_vao = None
            self._axes_vbo = None
        if self._grid_vbo is not None:
            self._grid_vao.release()
            self._grid_vbo.release()
            self._grid_vao = None
            self._grid_vbo = None
        if self._label_quad_vbo is not None:
            self._label_quad_vao.release()
            self._label_quad_vbo.release()
            self._label_quad_vao = None
            self._label_quad_vbo = None
        for tex, _, _ in self._label_tex_cache.values():
            tex.release()
        self._label_tex_cache.clear()


# ------------------------------------------------------------------
# Gizmo geometry
# ------------------------------------------------------------------

_AXES_DIRS  = np.array([[1,0,0],[0,1,0],[0,0,1]], dtype=np.float32)
_AXES_PERP1 = np.array([[0,1,0],[1,0,0],[1,0,0]], dtype=np.float32)
_AXES_PERP2 = np.array([[0,0,1],[0,0,1],[0,1,0]], dtype=np.float32)
_AXES_COLORS = np.array([[1.0,0.18,0.18],[0.18,1.0,0.18],[0.18,0.18,1.0]], dtype=np.float32)
_HIGHLIGHT   = np.array([1.0, 1.0, 0.2], dtype=np.float32)


def _build_gizmo_geo(center: np.ndarray, length: float, active_axis: int,
                    axes=(0, 1, 2)) -> np.ndarray:
    """Return interleaved (pos3, color3) vertex data for axis arrows (GL_TRIANGLES)."""
    n_seg = 8
    shaft_r  = length * 0.04
    cone_r   = length * 0.09
    shaft_t  = 0.72

    rows: list[np.ndarray] = []

    for ai in axes:
        d  = _AXES_DIRS[ai]
        p1 = _AXES_PERP1[ai]
        p2 = _AXES_PERP2[ai]
        col = _HIGHLIGHT if ai == active_axis else _AXES_COLORS[ai]

        shaft_end = center + d * (length * shaft_t)
        cone_tip  = center + d * length

        angles  = np.linspace(0, 2 * math.pi, n_seg, endpoint=False, dtype=np.float32)
        offsets = np.cos(angles)[:, None] * p1 + np.sin(angles)[:, None] * p2  # (n,3)

        ring0 = center    + shaft_r * offsets   # (n,3)
        ring1 = shaft_end + shaft_r * offsets   # (n,3)
        cring = shaft_end + cone_r  * offsets   # (n,3)

        for i in range(n_seg):
            j = (i + 1) % n_seg

            # Shaft quad (2 triangles)
            for tri in ((ring0[i], ring0[j], ring1[i]),
                        (ring0[j], ring1[j], ring1[i])):
                for v in tri:
                    rows.append(np.concatenate([v, col]))

            # Cone side
            for v in (cring[i], cring[j], cone_tip):
                rows.append(np.concatenate([v, col]))

            # Cone base cap (back-facing to close the tip)
            for v in (shaft_end, cring[j], cring[i]):
                rows.append(np.concatenate([v, col]))

    return np.array(rows, dtype=np.float32)   # (N, 6)


def _build_rotate_gizmo_geo(center: np.ndarray, radius: float, active_axis: int) -> np.ndarray:
    """Return interleaved (pos3, color3) vertex data for 3 axis rings (GL_TRIANGLES)."""
    n_seg = 64
    half_w = radius * 0.055

    rows: list[np.ndarray] = []

    for ai in range(3):
        p1 = _AXES_PERP1[ai].astype(np.float32)
        p2 = _AXES_PERP2[ai].astype(np.float32)
        col = _HIGHLIGHT if ai == active_axis else _AXES_COLORS[ai]

        angles = np.linspace(0, 2 * math.pi, n_seg, endpoint=False, dtype=np.float32)
        dirs = np.cos(angles)[:, None] * p1 + np.sin(angles)[:, None] * p2  # (n,3)

        inner = center + (radius - half_w) * dirs
        outer = center + (radius + half_w) * dirs

        for i in range(n_seg):
            j = (i + 1) % n_seg
            for v in (inner[i], outer[i], outer[j]):
                rows.append(np.concatenate([v, col]))
            for v in (inner[i], outer[j], inner[j]):
                rows.append(np.concatenate([v, col]))

    return np.array(rows, dtype=np.float32)


def _build_scale_gizmo_geo(center: np.ndarray, length: float, active_axis: int) -> np.ndarray:
    """Return interleaved (pos3, color3) vertex data for 3 axis scale handles (GL_TRIANGLES).
    Like translate arrows but with a cube tip instead of a cone."""
    n_seg = 8
    shaft_r = length * 0.04
    box_h   = length * 0.10   # half-size of cube tip
    shaft_t = 0.72

    rows: list[np.ndarray] = []

    for ai in range(3):
        d  = _AXES_DIRS[ai]
        p1 = _AXES_PERP1[ai]
        p2 = _AXES_PERP2[ai]
        col = _HIGHLIGHT if ai == active_axis else _AXES_COLORS[ai]

        shaft_end = center + d * (length * shaft_t)
        box_ctr   = center + d * length

        # Shaft cylinder
        angles  = np.linspace(0, 2 * math.pi, n_seg, endpoint=False, dtype=np.float32)
        offsets = np.cos(angles)[:, None] * p1 + np.sin(angles)[:, None] * p2
        ring0 = center    + shaft_r * offsets
        ring1 = shaft_end + shaft_r * offsets

        for i in range(n_seg):
            j = (i + 1) % n_seg
            for tri in ((ring0[i], ring0[j], ring1[i]),
                        (ring0[j], ring1[j], ring1[i])):
                for v in tri:
                    rows.append(np.concatenate([v, col]))

        # Cube tip — 6 faces as quads
        bc   = box_ctr.astype(np.float32)
        bh_d = box_h * d.astype(np.float32)
        bh_1 = box_h * p1.astype(np.float32)
        bh_2 = box_h * p2.astype(np.float32)

        def quad(offset, a1, a2):
            fc = bc + offset
            v = [fc - a1 - a2, fc + a1 - a2, fc + a1 + a2, fc - a1 + a2]
            for tri_v in ((v[0], v[1], v[2]), (v[0], v[2], v[3])):
                for vv in tri_v:
                    rows.append(np.concatenate([vv, col]))

        quad(+bh_d, bh_1, bh_2)
        quad(-bh_d, bh_1, bh_2)
        quad(+bh_1, bh_d, bh_2)
        quad(-bh_1, bh_d, bh_2)
        quad(+bh_2, bh_d, bh_1)
        quad(-bh_2, bh_d, bh_1)

    return np.array(rows, dtype=np.float32)


def _scale_model(center: np.ndarray, axis_idx: int, factor: float, uniform: bool) -> np.ndarray:
    """4×4 scale matrix: scale around center, along one axis (or all three if uniform)."""
    if uniform:
        sx = sy = sz = factor
    else:
        sx = factor if axis_idx == 0 else 1.0
        sy = factor if axis_idx == 1 else 1.0
        sz = factor if axis_idx == 2 else 1.0
    T_c  = np.eye(4, dtype=np.float32); T_c[:3, 3]  =  center
    T_nc = np.eye(4, dtype=np.float32); T_nc[:3, 3] = -center
    S = np.diag([sx, sy, sz, 1.0]).astype(np.float32)
    return T_c @ S @ T_nc


def _rotation_model(center: np.ndarray, axis_idx: int, angle_deg: float) -> np.ndarray:
    """4×4 rotation matrix: rotate around world axis by angle_deg, pivoting at center."""
    angle_rad = math.radians(angle_deg)
    c = math.cos(angle_rad)
    s = math.sin(angle_rad)
    t = 1 - c
    ax, ay, az = (float(_AXES_DIRS[axis_idx, k]) for k in range(3))
    R = np.array([
        [t*ax*ax+c,    t*ax*ay-s*az, t*ax*az+s*ay, 0],
        [t*ax*ay+s*az, t*ay*ay+c,   t*ay*az-s*ax, 0],
        [t*ax*az-s*ay, t*ay*az+s*ax, t*az*az+c,   0],
        [0,            0,            0,             1],
    ], dtype=np.float32)
    T_c  = np.eye(4, dtype=np.float32); T_c[:3, 3]  =  center
    T_nc = np.eye(4, dtype=np.float32); T_nc[:3, 3] = -center
    return T_c @ R @ T_nc


# ------------------------------------------------------------------
# Picking helpers
# ------------------------------------------------------------------

def _moller_trumbore_batch(ray_origin: np.ndarray, ray_dir: np.ndarray,
                            v0: np.ndarray, v1: np.ndarray,
                            v2: np.ndarray) -> tuple[Optional[int], float]:
    eps = 1e-8
    edge1 = v1 - v0
    edge2 = v2 - v0

    h = np.cross(ray_dir[np.newaxis, :], edge2)
    a = np.sum(edge1 * h, axis=1)

    valid = np.abs(a) > eps
    inv_a = np.where(valid, 1.0 / np.where(valid, a, 1.0), 0.0)

    s = ray_origin[np.newaxis, :] - v0
    u = inv_a * np.sum(s * h, axis=1)
    valid &= (u >= 0.0) & (u <= 1.0)

    q = np.cross(s, edge1)
    v = inv_a * (q @ ray_dir)
    valid &= (v >= 0.0) & (u + v <= 1.0)

    t = inv_a * np.sum(edge2 * q, axis=1)
    valid &= t > eps

    t_vals = np.where(valid, t, np.inf)
    hit_idx = int(np.argmin(t_vals))
    if not np.isfinite(t_vals[hit_idx]):
        return None, np.inf
    return hit_idx, float(t_vals[hit_idx])


def _unit_normals(v0, v1, v2) -> np.ndarray:
    """Unit face normals, float32, computed in float64: for a face with
    ~1e-12 edges the cross product is ~1e-24, and squaring that for its
    length underflows float32 to 0 -- every normal came out zero and the
    model drew unlit (#568). Degenerate faces keep a zero normal."""
    n = np.cross(np.asarray(v1, np.float64) - v0, np.asarray(v2, np.float64) - v0)
    lengths = np.linalg.norm(n, axis=1, keepdims=True)
    return (n / np.where(lengths == 0, 1, lengths)).astype(np.float32)


def _nice_spacings(L: float) -> tuple[float, float, float]:
    """Return (label_spacing, major_spacing, minor_spacing).

    major_spacing is the largest round subdivision below the label interval,
    so e.g. when labels are every 2 there is a major tick at every 1.
    """
    # No 1e-9 floor: it put the first tick past the end of an axis shorter
    # than that, so a zoomed-in view had no ticks at all (#568).
    raw = (L if L > 0 else 1.0) / 15
    mag = 10 ** math.floor(math.log10(raw))
    for f in (1, 2, 5, 10):
        if f * mag >= raw:
            spacing = float(f * mag)
            minor   = spacing / 10
            if f == 1:
                major = spacing        # labelled ticks are already the majors
            elif f == 2:
                major = spacing / 2    # 1 between labels  (e.g. 1 when labels at 2)
            elif f == 5:
                major = spacing / 5    # 4 between labels  (e.g. 1–4 when labels at 5)
            else:                      # f == 10
                major = spacing / 2    # 1 between labels  (e.g. 5 when labels at 10)
            return spacing, major, minor
    spacing = mag * 10.0
    return spacing, spacing / 2, spacing / 10


def _drawn_spacings(L: float) -> tuple[float, float, float]:
    """(label_spacing, major_spacing, minor_spacing) as actually DRAWN.

    _nice_spacings picks the ideal three, but when its minors come out
    nearly as coarse as its majors the whole ladder gets promoted one level
    (minors take over the majors' spacing, majors the labels'). That
    promotion used to live inside _render_axes, where the label code could
    not see it -- which was fine while labels had their own spacing, and is
    not now that a label goes on every major tick. Both callers read the
    final numbers from here so a label cannot land anywhere a major tick
    isn't.
    """
    label, major, minor = _nice_spacings(L)
    if max(1, round(major / minor)) <= 2:
        minor, major = major, label
    return label, major, minor


def _fmt_tick(val: float, spacing: float) -> str:
    if spacing >= 1.0:
        return str(int(round(val)))
    decimals = max(0, -math.floor(math.log10(spacing)))
    if decimals <= 4:
        return f"{val:.{decimals}f}"
    # Below 1e-4, "0.000000000003" is unreadable: exponent form, with the
    # digits the spacing warrants and float noise rounded off (#568).
    if val == 0:
        return "0"
    digits = max(1, math.floor(math.log10(abs(val))) + decimals + 1)
    return f"{round(val, decimals):.{digits}g}"


def _highlight_color(color: tuple) -> tuple:
    r, g, b, a = color
    return (min(1.0, r * 0.35),
            min(1.0, g * 0.35 + 0.65),
            min(1.0, b * 0.35),
            a)


def nearest_point_index(points: np.ndarray, mvp: np.ndarray, px: float, py: float,
                         w: int, h: int, threshold_px: float = 12.0) -> int:
    """Screen-project `points` (N, 3) through `mvp` and return the index of
    the one nearest to `(px, py)` in screen space, or -1 if none is within
    `threshold_px` (or `points`/`w`/`h` are degenerate). Points behind the
    camera (`w_clip <= 0`) are excluded. Pure math, no GL/Qt dependency —
    shared by `SceneRenderer.pick_nearest_point` and directly unit-testable."""
    if len(points) == 0 or w <= 0 or h <= 0:
        return -1
    ones = np.ones((len(points), 1), dtype=np.float64)
    homog = np.concatenate([points, ones], axis=1)
    clip = (mvp.astype(np.float64) @ homog.T).T  # (N, 4)
    w_clip = clip[:, 3]
    valid = w_clip > 1e-12
    ndc = np.divide(clip[:, :2], w_clip[:, None],
                     out=np.full((len(points), 2), np.inf), where=valid[:, None])
    sx = (ndc[:, 0] * 0.5 + 0.5) * w
    sy = (1.0 - (ndc[:, 1] * 0.5 + 0.5)) * h
    d2 = (sx - px) ** 2 + (sy - py) ** 2
    d2 = np.where(valid, d2, np.inf)
    best = int(np.argmin(d2))
    return best if d2[best] < threshold_px * threshold_px else -1


def _closest_point_on_segment_to_ray(a: np.ndarray, b: np.ndarray,
                                      ray_origin: np.ndarray, ray_dir: np.ndarray) -> np.ndarray:
    """Closest point on segment `[a, b]` to the infinite line through
    `ray_origin` in direction `ray_dir` -- the standard closest-points-
    between-two-lines solution, with the segment's own parameter clamped
    to `[0, 1]` (the ray's parameter is left unclamped, since points
    "behind" the click are still meaningful for a line viewed edge-on)."""
    d1 = b - a
    d2 = ray_dir
    r = a - ray_origin
    aa = np.dot(d1, d1)
    ee = np.dot(d2, d2)
    ff = np.dot(d2, r)
    cc = np.dot(d1, r)
    bb = np.dot(d1, d2)
    denom = aa * ee - bb * bb
    s = (bb * ff - cc * ee) / denom if abs(denom) > 1e-9 else 0.0
    s = max(0.0, min(1.0, s))
    return a + d1 * s


def _project_to_screen(point: np.ndarray, mvp: np.ndarray, w: int, h: int) -> tuple[float, float] | None:
    """Project a single world-space point to screen space via `mvp`, or
    `None` if it's behind the camera (`w_clip <= 0`)."""
    clip = mvp.astype(np.float64) @ np.array([point[0], point[1], point[2], 1.0], dtype=np.float64)
    if clip[3] <= 1e-12:
        return None
    ndc = clip[:2] / clip[3]
    sx = (ndc[0] * 0.5 + 0.5) * w
    sy = (1.0 - (ndc[1] * 0.5 + 0.5)) * h
    return sx, sy


SNAP_VERTEX = "vertex"
SNAP_EDGE = "edge"
SNAP_FACE = "face"
SNAP_HOLE = "hole center"


def hole_centre_wins(centre, missed: bool, rival, mvp: np.ndarray, px: float, py: float,
                     w: int, h: int, near_px: float = 14.0) -> bool:
    """Whether a click inside a hole means the hole's centre (#1270).

    `rival` is the vertex or edge point the click would snap to otherwise,
    or None for bare surface. Looking straight through (`missed`), anywhere
    in the hole will do unless a vertex or edge is near. Where something
    shows through it, a wall or whatever is behind, the click must be near
    the centre, as for any other point. Either way the centre beats a rival
    only by being the nearer on screen, which is what lets a hole a few
    pixels wide be picked at all.
    """
    if missed and rival is None:
        return True

    def away(p):
        s = _project_to_screen(p, mvp, w, h)
        return math.inf if s is None else math.hypot(s[0] - px, s[1] - py)
    d = away(centre)
    return d < near_px and (rival is None or d < away(rival))


def triangle_normal(v0: np.ndarray, v1: np.ndarray, v2: np.ndarray) -> np.ndarray:
    """Unit normal of one triangle; a zero vector for a degenerate one."""
    n = np.cross(np.asarray(v1, dtype=np.float64) - v0,
                  np.asarray(v2, dtype=np.float64) - v0)
    length = float(np.linalg.norm(n))
    return n / length if length > 1e-12 else np.zeros(3)


def feature_edges_of_triangle(v0all: np.ndarray, v1all: np.ndarray, v2all: np.ndarray,
                               tri_index: int, angle_deg: float = 20.0,
                               tol: float = 1e-5) -> list:
    """Which of triangle `tri_index`'s three edges are real model features.

    The viewport shows a triangulated mesh, not a B-rep, so most edges are
    not features at all: a flat cube face is two triangles with a diagonal
    across it, and that diagonal moves when $fn changes. Snapping to it
    would give a measurement that looks precise and means nothing.

    An edge counts as a feature when the faces meeting along it turn by
    more than `angle_deg` -- or when nothing else shares it, which makes it
    a boundary. Returns a list of (a, b) endpoint pairs.

    Matching is by position rather than index: the same corner can carry
    several indices, and an edge shared by two differently-indexed copies
    of one position is still one edge.
    """
    tri = (np.asarray(v0all[tri_index], dtype=np.float64),
            np.asarray(v1all[tri_index], dtype=np.float64),
            np.asarray(v2all[tri_index], dtype=np.float64))
    own_normal = triangle_normal(*tri)
    cos_limit = np.cos(np.radians(angle_deg))
    out = []
    for a, b in ((tri[0], tri[1]), (tri[1], tri[2]), (tri[2], tri[0])):
        has_a = (np.all(np.abs(v0all - a) < tol, axis=1)
                  | np.all(np.abs(v1all - a) < tol, axis=1)
                  | np.all(np.abs(v2all - a) < tol, axis=1))
        has_b = (np.all(np.abs(v0all - b) < tol, axis=1)
                  | np.all(np.abs(v1all - b) < tol, axis=1)
                  | np.all(np.abs(v2all - b) < tol, axis=1))
        shared = np.nonzero(has_a & has_b)[0]
        others = [int(i) for i in shared if int(i) != tri_index]
        if not others:
            out.append((a, b))         # boundary edge: always a feature
            continue
        for other in others:
            n = triangle_normal(v0all[other], v1all[other], v2all[other])
            if abs(float(np.dot(own_normal, n))) < cos_limit:
                out.append((a, b))
                break
    return out


def choose_snap(hit_point: np.ndarray, tri, feature_edges, ray_origin: np.ndarray,
                 ray_dir: np.ndarray, mvp: np.ndarray, px: float, py: float,
                 w: int, h: int, vertex_px: float = 14.0, edge_px: float = 10.0):
    """Where a click on `hit_point` should actually measure from.

    Vertices win over edges even when an edge is nearer on screen: a corner
    is what someone clicking near a corner meant, and near a corner an edge
    is always closer to the cursor than the vertex is. Falling through to
    the raw surface point keeps a click on a flat face useful.

    Returns (world_point, kind).
    """
    verts = np.asarray(tri, dtype=np.float64)
    idx = nearest_point_index(verts, mvp, px, py, w, h, vertex_px)
    if idx >= 0:
        return verts[idx], SNAP_VERTEX

    if feature_edges:
        points = np.array([p for edge in feature_edges for p in edge], dtype=np.float64)
        segments = [(2 * i, 2 * i + 1) for i in range(len(feature_edges))]
        found = nearest_segment_index(points, segments, ray_origin, ray_dir,
                                       mvp, px, py, w, h, edge_px)
        if found is not None:
            return np.asarray(found[1], dtype=np.float64), SNAP_EDGE

    return np.asarray(hit_point, dtype=np.float64), SNAP_FACE


def nearest_segment_index(points: np.ndarray, segments: list, ray_origin: np.ndarray, ray_dir: np.ndarray,
                           mvp: np.ndarray, px: float, py: float, w: int, h: int,
                           threshold_px: float = 8.0):
    """For each `(i, j)` in `segments` (indices into `points`, shape
    (N, 3)), find the closest point on that segment to the pick ray
    (`_closest_point_on_segment_to_ray`), project it to screen space via
    `mvp`, and return `(segment_index, world_point)` for whichever
    segment's projected closest point is nearest `(px, py)` -- or `None`
    if none is within `threshold_px` (or `segments`/`w`/`h` are
    degenerate). Pure math, no GL/Qt dependency -- shared by
    `SceneRenderer.pick_nearest_segment` and directly unit-testable."""
    if not segments or w <= 0 or h <= 0:
        return None
    best_idx = -1
    best_d2 = threshold_px * threshold_px
    best_point = None
    for seg_i, (i, j) in enumerate(segments):
        point = _closest_point_on_segment_to_ray(points[i], points[j], ray_origin, ray_dir)
        screen = _project_to_screen(point, mvp, w, h)
        if screen is None:
            continue
        sx, sy = screen
        d2 = (sx - px) ** 2 + (sy - py) ** 2
        if d2 < best_d2:
            best_d2 = d2
            best_idx = seg_i
            best_point = point
    if best_idx < 0:
        return None
    return best_idx, best_point


# ------------------------------------------------------------------
# Math helpers
# ------------------------------------------------------------------

def _rotate_around_axis(v: np.ndarray, axis: np.ndarray, theta: float) -> np.ndarray:
    """Rodrigues' rotation formula: rotates vector v by theta radians
    around axis (must already be a unit vector)."""
    cos_t, sin_t = math.cos(theta), math.sin(theta)
    return (v * cos_t + np.cross(axis, v) * sin_t +
            axis * np.dot(axis, v) * (1 - cos_t)).astype(np.float32)


def _look_at(eye: np.ndarray, target: np.ndarray, up: np.ndarray) -> np.ndarray:
    f = target - eye
    f /= np.linalg.norm(f)
    r = np.cross(f, up)
    r_len = np.linalg.norm(r)
    if r_len < 1e-8:
        r = np.array([1, 0, 0], dtype=np.float32)
    else:
        r /= r_len
    u = np.cross(r, f)
    m = np.eye(4, dtype=np.float32)
    m[0, :3] = r
    m[1, :3] = u
    m[2, :3] = -f
    m[0, 3] = -np.dot(r, eye)
    m[1, 3] = -np.dot(u, eye)
    m[2, 3] = np.dot(f, eye)
    return m


def _perspective(fov_rad: float, aspect: float, near: float, far: float) -> np.ndarray:
    f = 1.0 / math.tan(fov_rad / 2)
    m = np.zeros((4, 4), dtype=np.float32)
    m[0, 0] = f / aspect
    m[1, 1] = f
    m[2, 2] = (far + near) / (near - far)
    m[2, 3] = (2 * far * near) / (near - far)
    m[3, 2] = -1
    return m


def _ortho(half_w: float, half_h: float, near: float, far: float) -> np.ndarray:
    m = np.zeros((4, 4), dtype=np.float32)
    m[0, 0] =  1.0 / half_w
    m[1, 1] =  1.0 / half_h
    m[2, 2] = -2.0 / (far - near)
    m[2, 3] = -(far + near) / (far - near)
    m[3, 3] =  1.0
    return m
