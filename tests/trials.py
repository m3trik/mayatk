# !/usr/bin/python
# coding=utf-8
"""The standing list: scene tools tried over awkward scenes (``mayatk.Trial``) by ``test_trial.py``.

A tool gets a line when it is built or mended: its call, the options worth pairing with the scenes, and
what it must keep. ``known`` states a fault that stays, with its reason; it goes when the fault does.
What lays a mirrored half on the box, deletes faces or decimates is not asked for ``uvs``: two faces
stand in one place then, or none does.
"""

import maya.cmds as cmds

import mayatk as mtk
import pythontk as ptk

X, C, E = mtk.XformUtils, mtk.Components, mtk.EditUtils

#: Where the pivot of the box is off its center, or the tool puts it there.
MOVES = (
    {"own": "pivot off"},
    {"child": "mesh"},
    {"child": "locator"},
    {"data": "two shapes", "own": "pivot off"},
    {"data": "two shapes", "own": "frozen"},
    {"mode": "world"},
    {"mode": "world", "child": "mesh"},
    {"mode": "world", "data": "two shapes"},
)
#: What acts about the pivot acts about the new one, as with Maya's own centerPivots and in Blender.
HELD = ("shape", {"held": "constrained"}, "a constraint places the pivot, wherever it is")
TURNED = ("motion", {"held": "turning"}, "a keyed turn is about the pivot, wherever it is")
ABOUT = [
    (question, {**held, **moves}, reason)
    for (question, held, reason), more in (
        (HELD, [{"own": "frozen"}, {"mode": "world", "child": "mesh", "mesh": "ngon and hole"}]),
        (TURNED, [{"history": "blend shape"}]),
    )
    for moves in (*MOVES, *more)
]
#: A keyed turn holds its poses at the keys.
BETWEEN = "between two keys a turn goes the way of its order"
#: What a box keeps of its surface in 60 percent of its triangles: its shading, the colors of each place and its
#: hard edges. Maya's reducer cuts the corners of a border between materials.
FEWER = ptk.SurfaceLimits(remade_lines=1.0, materials=None, new=None)
#: Why a plain box of 12 triangles, beside the one the scene is about, is shaded otherwise in 7.
CORNER = "7 triangles cannot make a box: a corner goes, and the edges about it are others"
#: Maya works a soft normal out from the faces round it, so where those are others it leans elsewhere.
SOFT = "Maya works the soft normals out anew beside "
CUT = [("surface", {"mesh": "locked normals", "axis": "x"}, "Maya's own polyCut turns locked normals beside the cut")]
APART = [
    ("surface", {"mesh": "ngon and hole", "shading": "per face", "by_material": True}, SOFT + "a cut between two"),
]


@mtk.CoreUtils.undoable
def _normals_of_a_twin(objects, space):
    """Each object given the normals of a copy in its place: it looks the same."""
    for obj in cmds.ls(objects, objectsOnly=True, long=True):
        twin = cmds.ls(cmds.duplicate(obj, name="source")[0], long=True)[0]
        try:
            C.transfer_normals([twin, obj], space)
        finally:
            cmds.delete(twin)


TRIALS = [
    mtk.Trial(X.freeze_transforms, keeps=["shape", "motion", "uvs", "surface", "deform"]),
    mtk.Trial(
        X.center_pivot,
        {"mode": ["object", "component", "world"]},
        keeps=["shape", "motion", "uvs", "surface", "deform"],
        known=ABOUT,
    ),
    mtk.Trial(
        X.reset_pivot,
        keeps=["shape", "motion", "uvs", "surface", "deform"],
        known=[fault for fault in ABOUT if "mode" not in fault[1]],
    ),
    mtk.Trial(
        X.bake_pivot,
        {"position": [True, False], "orientation": [False, True]},
        keeps=["shape", "motion", "uvs", "surface", "deform"],
    ),
    mtk.Trial(
        X.drop_to_grid,
        {"align": ["Mid", "Min", "Max"], "origin": [False, True], "freeze_transforms": [False, True]},
        keeps=["uvs", "surface"],
        depends=["up"],
    ),
    mtk.Trial(X.reset_translation, keeps=["shape", "uvs", "surface"]),
    mtk.Trial(
        X.set_rotate_order,
        {"order": "zyx"},
        keeps=["shape", "motion", "uvs", "surface", "deform"],
        known=[
            ("motion", {"held": "turning"}, BETWEEN),
            ("surface", {"held": "turning", "time": "7"}, BETWEEN),
            ("shape", {"held": "turning", "time": "7"}, BETWEEN),
        ],
    ),
    mtk.Trial(
        E.mirror,
        {"axis": ["x", "-z"], "pivot": ["object", "world", "center"], "mergeMode": [-1, 0, 1, 2]},
        keeps=["motion"],
    ),
    mtk.Trial(
        E.mirror_instance,
        {"axis": ["x", "-z"], "pivot": ["object", "world"]},
        keeps=["motion", "uvs", "surface", "deform"],
    ),
    mtk.Trial(
        E.cut_along_axis,
        {"axis": ["x", "-z"], "amount": 3},
        # The faces beside the cut may be shaded otherwise: SOFT.
        keeps={**dict.fromkeys(["shape", "motion", "uvs", "deform"]), "surface": ptk.SurfaceLimits(share=3)},
        known=CUT,
    ),
    mtk.Trial(
        E.cut_along_axis,
        {"pivot": ["center", "object"], "delete": True, "mirror": [False, True]},
        keeps=["motion"],
        name="cut_and_delete",
    ),
    mtk.Trial(
        E.delete_along_axis,
        {"axis": ["-x", "z"], "pivot": ["center", "object"], "mirror": [False, True]},
    ),
    mtk.Trial(
        E.separate_objects,
        {"by_material": [False, True]},
        keeps=["uvs", "surface", "deform"],
        depends=["shading"],
        known=APART,
    ),
    mtk.Trial(
        E.combine_objects,
        keeps=["uvs", "surface", "deform"],
        known=[
            *(
                ("surface", {"parent": "uneven group", "count": "two", **bent}, SOFT + "a scale baked in, by 1 to 3")
                for bent in ({"history": "blend shape"}, {"mesh": "ngon and hole"})
            ),
            ("deform", {"history": "skin", "count": "two"}, "the second mesh has no skin: a warning names the lost one"),
        ],
    ),
    # A border between materials is held, so what they are on changes what is left.
    mtk.Trial(
        E.decimate,
        {"target": 60.0, "preserve_quads": [True, False]},
        # Of so few triangles a vertex may stand off the box, where nothing says how it should go.
        keeps={"motion": None, "surface": FEWER, "deform": ptk.DeformLimits(new=None)},
        known=[
            *(("surface", plain, CORNER) for plain in ({"count": "two"}, {"data": "two shapes"}, {"child": "mesh"})),
            (
                "surface",
                {"mesh": "degenerate", "preserve_quads": True},
                "Maya's own reducer cuts a corner off beside a face of no width",
            ),
            ("surface", {"mesh": "locked normals"}, "hard all over: the edges inside its flat sides go, others are hard"),
            ("surface", {"given": "faces"}, "Maya's own reducer cuts a corner off within the faces given"),
            (
                "surface",
                {"mesh": "ngon and hole", "preserve_quads": False},
                "the ngon is bent round an edge of the box, which its triangles have",
            ),
            (
                "surface",
                {"history": "blend shape", "preserve_quads": False},
                "Maya's bake reduces the mesh under the shape anew, where other vertices go (BACKLOG, 2026-12-24)",
            ),
        ],
        depends=["shading"],
    ),
    mtk.Trial(mtk.NodeUtils.uninstance, keeps=["shape", "motion", "uvs", "surface", "deform"]),
    mtk.Trial(mtk.NodeUtils.delete_history, keeps=["shape", "motion", "uvs", "surface", "deform"]),
    mtk.Trial(
        mtk.AnimUtils.optimize_keys,
        {"simplify_keys": [False, True], "quiet": True},
        keeps=["shape", "motion", "uvs", "surface", "deform"],
    ),
    mtk.Trial(
        mtk.DuplicateLinear.duplicate_linear,
        {"num_copies": 2, "translate": (4, 0, 0), "instance": [True, False]},
        keeps=["uvs", "surface"],
        depends=["unit"],
    ),
    mtk.Trial(mtk.DuplicateRadial.duplicate_radial, {"num_copies": 3}, keeps=["uvs", "surface"]),
    mtk.Trial(mtk.DuplicateGrid.duplicate_grid, {"dimensions": (2, 1, 2)}, keeps=["uvs", "surface"]),
    mtk.Trial(C.reverse_normals, keeps=["motion", "uvs", "deform"]),
    mtk.Trial(C.average_normals, {"by_uv_shell": [False, True]}, keeps=["shape", "motion", "uvs", "deform"]),
    mtk.Trial(C.set_edge_softness, {"soft": [True, False]}, keeps=["shape", "motion", "uvs", "deform"]),
    mtk.Trial(
        C.toggle_normal_lock,
        keeps=["shape", "motion", "uvs", "surface", "deform"],
    ),
    mtk.Trial(
        _normals_of_a_twin,
        {"space": ["world", "local", "component"]},
        keeps=["shape", "motion", "uvs", "surface", "deform"],
        name="transfer_normals",
    ),
]
