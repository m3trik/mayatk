# !/usr/bin/python
# coding=utf-8
"""LIVE round-trip check: a scene must survive being converted, and converted AGAIN.

MANUAL, GATED: needs a local Blender install AND a Maya license, and takes minutes.
Deliberately NOT named ``test_*`` so ``run_tests.py`` never picks it up -- the
ungated coverage lives in ``test_scene_import.py`` / ``test_skinning.py``; this
exercises the whole two-DCC pipeline end to end.

Run::

    python mayatk/tests/scene_roundtrip_live_e2e.py                 # generated fixture
    python mayatk/tests/scene_roundtrip_live_e2e.py --scene X.ma    # a real module
    python mayatk/tests/scene_roundtrip_live_e2e.py --hops 4 --keep

ONE home, not two. A round trip is a single object -- ``.ma -> .blend -> .ma ->
.blend`` exercises both engines in one run -- so there is no blendertk twin to keep
in step, and none is owed by the parity sweep (the per-DIRECTION checks, which do
mirror, are the two ``scene_import_live_e2e.py`` files).

WHAT IT ASSERTS, and why it is not "lossless"
---------------------------------------------
The first hop is lossy BY DESIGN: rig apparatus is classified and dropped
(``_classify_rig_machinery``), constraints are baked to curves, control curves go.
On the production module that is 469 nurbsCurves and 217 parentConstraints, so
``hop1 != source`` and always will be. Asserting losslessness would be asserting a
falsehood, and a check that cannot pass gets disabled.

The property that DOES hold is a **fixed point**: whatever the first pass decides,
the second pass must decide the same. So the contract is

    census(hop1) == census(hop3)      # .blend -> .blend
    census(hop2) == census(hop4)      # .ma    -> .ma
    clock(hop_n) == clock(source)     # for every n, in whole frames
    images(hop_n) within images(source)   # the files named, for every n
    images(hop_n) holds images(worn in the source)   # those not on disk too
    places(hop_n) == places(source)   # each object both hold, at three frames
    the source's folders: nothing written, after every hop
    hop1 is not empty                 # a fixed point of nothing proves nothing

That single invariant is what four of the five 2026-09-20 defects violated while
211 unit tests passed, because those tests assert that each STEP RAN, never that
the RESULT SETTLED. Measured then, before the fixes -- per round trip the module
gained 7 joints, 7 transforms, a shadingEngine and ~620 ``FBXASC`` name tokens,
shifted its clock +1 frame, and lost 3 of its 7 skinClusters.

Each hop runs INSIDE the DCC that owns it (a fresh ``blender --background`` /
``mayapy``), which is the session-safety rule and the production shape. It is no
longer load-bearing: the bake renderers used to hand the child the parent's whole
``sys.path``, so driving the Blender half from a plain venv shadowed Blender's
stdlib with the host's and the bake died on ``ModuleNotFoundError: _sha512``.
They now compose ``ptk.HandoffBridge.import_roots`` with ``child_sys_path``, and
a venv-driven bake of the production module completes (verified 2026-09-20).
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
MONO = os.path.dirname(REPO)

lines = []


def check(name, cond, detail=""):
    lines.append(
        f"{'OK  ' if cond else 'FAIL'} {name}{(' | ' + detail) if detail else ''}"
    )
    return bool(cond)


# ---------------------------------------------------------------------------
# Child scripts. Dependency-free at module scope (the target interpreter only
# has its own DCC's modules); the toolkit roots ride in as __ROOTS__.
# ---------------------------------------------------------------------------

_ROOTS = [os.path.join(MONO, p) for p in ("pythontk", "mayatk", "blendertk", "uitk")]
# At module scope, like the sibling live check: this file lives inside the repo it
# tests, so the roots are always resolvable and a discovery helper should not carry
# an import side effect.
for _root in _ROOTS:
    if _root not in sys.path:
        sys.path.insert(0, _root)

import pythontk as ptk  # noqa: E402 -- after the roots above, by construction

# ``__ROOTS__`` substitution, not ``str.format``: these scripts are full of dict
# literals, and the bridges' own templates spell their one substitution the same
# way (``__EXTRA_SYS_PATH__``).
_PREAMBLE = """
import json, os, sys
for _p in __ROOTS__:
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _plain(name):  # as either app holds it
    return "".join(c if c.isalnum() or c == "_" else "_" for c in name)
"""

#: ``.ma``/``.mb`` -> ``.blend``, in a headless Blender (blendertk owns this leg).
_HOP_TO_BLEND = (
    _PREAMBLE
    + """
import shutil, traceback
SRC, DST = sys.argv[sys.argv.index("--") + 1:][:2]
from blendertk import MayaSceneImport
try:
    got = MayaSceneImport(log_level="INFO").bake_scene(
        SRC, via=__VIA__, use_cache=False, project=__PROJECT__
    )
    shutil.copy2(got, DST)
    print("===HOP OK===", flush=True)
except Exception:
    traceback.print_exc()
    print("===HOP FAILED===", flush=True)
"""
)

#: ``.blend`` -> ``.ma``, in a headless mayapy (mayatk owns this leg).
_HOP_TO_MA = (
    _PREAMBLE
    + """
import shutil, traceback
import maya.standalone
maya.standalone.initialize(name="python")
SRC, DST = sys.argv[1], sys.argv[2]
from mayatk.env_utils.blender_bridge._scene_import import BlenderSceneImport
# A pull writes its media into the open project, and mayapy opens the user's own: a throwaway one,
# beside this run's hops.
import maya.cmds as cmds
import pythontk as ptk
_project = os.path.join(os.path.dirname(os.path.abspath(DST)), "project")
ptk.Workspace.create(_project)
cmds.workspace(_project, openWorkspace=True)
try:
    got = BlenderSceneImport(log_level="INFO").bake_scene(
        SRC, via=__VIA__, use_cache=False, project=__PROJECT__
    )
    shutil.copy2(got, DST)
    print("===HOP OK===", flush=True)
except Exception:
    traceback.print_exc()
    print("===HOP FAILED===", flush=True)
# Not os._exit: on Windows it still runs every DLL's process-detach, where Maya
# faults in its own destructors -- each green hop then filed a crash dump and an
# untitled[Recovered-...].ma in %TEMP% (37 of them over two days of runs).
import pythontk as ptk
ptk.ProcessExit.hard_exit(0)
"""
)

#: The census both formats answer in the SAME shape, so hop1 compares to hop3.
#: Counts and totals only -- names drift legitimately (Maya uniquifies, Blender
#: suffixes) and a name diff would swamp the signal the check is after.
_CENSUS_BLEND = (
    _PREAMBLE
    + """
import bpy
SRC, OUT = sys.argv[sys.argv.index("--") + 1:][:2]
bpy.ops.wm.open_mainfile(filepath=SRC)
bpy.context.view_layer.update()
d, sc = bpy.data, bpy.context.scene
from blendertk import AnimUtils

# Each object's OWN curves, through the engine's slot-aware reader. An assigned
# action is not animation: a 2026-09-21 USD run kept 83 objects' actions while
# emptying them, and a count of assigned actions read 109 == 109 across a pass
# that lost every show/hide.
curves = {o.name: AnimUtils.get_fcurves([o]) for o in d.objects}
by = {}
for o in d.objects:
    by[o.type] = by.get(o.type, 0) + 1
out = {
    "objects": len(d.objects),
    "mesh_data": len(d.meshes),
    "materials": len(d.materials),
    "images": len(d.images),
    "image_files": sorted(
        {os.path.basename(i.filepath).lower() for i in d.images if i.source in ("FILE", "TILED") and i.filepath}
    ),
    "armatures": len(d.armatures),
    "bones": sum(len(a.bones) for a in d.armatures),
    "by_type": by,
    "deformed_meshes": sum(
        1 for o in d.objects if any(m.type == "ARMATURE" for m in o.modifiers)
    ),
    "animated_objects": sum(1 for fcs in curves.values() if fcs),
    # Show/hide on its own line: it is the channel every carrier drops.
    "visibility_animated": sum(
        1
        for fcs in curves.values()
        if any(fc.data_path in ("hide_viewport", "hide_render") for fc in fcs)
    ),
    "verts": sum(len(o.data.vertices) for o in d.objects if o.type == "MESH"),
    "faces": sum(len(o.data.polygons) for o in d.objects if o.type == "MESH"),
    "clock": [sc.frame_start, sc.frame_end, sc.render.fps],
    "mangled_names": sum(1 for o in d.objects if "FBXASC" in o.name),
}

frames = sorted({sc.frame_start, round((sc.frame_start + sc.frame_end) / 2), sc.frame_end})
# Which meshes the screen shows at each of them.
shown = {}
for frame in frames:
    sc.frame_set(frame)
    for o in sc.objects:
        if o.type == "MESH" and o.data.vertices:
            shown.setdefault(_plain(o.name), {}).setdefault(o.name, []).append(bool(o.visible_get()))
out["shown"] = {name: list(by.values())[0] for name, by in shown.items() if len(by) == 1}

# Where each object stands, in Maya's world (Y up, cm) as the .ma census gives it: a
# mesh by the box of its points, any other object by its origin, at the first, middle
# and last frame. Revealed first: Blender evaluates no hidden object.
import numpy as np

for o in d.objects:
    for fc in curves[o.name]:
        fc.mute = fc.mute or fc.data_path.startswith("hide_")
    o.hide_viewport = False
    try:
        o.hide_set(False)
    except RuntimeError:
        pass
for c in d.collections:
    c.hide_viewport = False
stands = {}
for frame in frames:
    sc.frame_set(frame)
    graph = bpy.context.evaluated_depsgraph_get()
    for o in sc.objects:
        if o.type == "MESH" and o.data.vertices:
            seen = o.evaluated_get(graph)
            mesh = seen.to_mesh()
            points = np.empty(len(mesh.vertices) * 3)
            mesh.vertices.foreach_get("co", points)
            seen.to_mesh_clear()
            world = np.array(seen.matrix_world)
            points = points.reshape(-1, 3) @ world[:3, :3].T + world[:3, 3]
            points = points[:, (0, 2, 1)] * (100.0, 100.0, -100.0)
            at = [*points.min(axis=0), *points.max(axis=0)]
        else:
            x, y, z = o.evaluated_get(graph).matrix_world.translation
            at = [x * 100.0, z * 100.0, -y * 100.0]
        stands.setdefault(_plain(o.name), {}).setdefault(o.name, []).append([float(v) for v in at])
out["stands"] = {name: list(by.values())[0] for name, by in stands.items() if len(by) == 1}
json.dump(out, open(OUT, "w"), indent=1)
print("===CENSUS OK===", flush=True)
"""
)

_CENSUS_MA = (
    _PREAMBLE
    + """
import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds
from mayatk.env_utils.blender_bridge._scene_import import (
    BlenderSceneImport as _BSI,
    _IMPORT_UTILITY_NODE_TYPES as _UTILITY_TYPES,
)
_is_wired = _BSI._is_wired
SRC, OUT = sys.argv[1], sys.argv[2]
cmds.file(SRC, open=True, force=True, ignoreVersion=True, prompt=False)
meshes = cmds.ls(type="mesh", long=True, noIntermediate=True) or []
verts = faces = 0
for m in meshes:
    try:
        verts += cmds.polyEvaluate(m, vertex=True) or 0
        faces += cmds.polyEvaluate(m, face=True) or 0
    except Exception:
        pass
# The file nodes a person's materials read: a ShaderFX shader's own lookups (Maya's
# presets) come with every such shader.
paths = {f: cmds.getAttr(f + ".fileTextureName") or "" for f in cmds.ls(type="file") or []}
files = [f for f, p in paths.items() if "/presets/shaderfx/" not in p.replace(os.sep, "/").lower()]
paths = {f: paths[f] for f in files}
# Those of a material something wears: what a transfer has to name, on disk or not.
worn = [sg for sg in cmds.ls(type="shadingEngine") or [] if cmds.sets(sg, query=True)]
worn = set(cmds.ls(cmds.listHistory(worn, pruneDagObjects=True) or [], type="file")) if worn else set()
by = {}
for t in ("transform", "joint", "locator", "camera", "mesh"):
    by[t] = len(cmds.ls(type=t, long=True) or [])
out = {
    "objects": by["transform"],
    "mesh_data": len(meshes),
    "materials": len(cmds.ls(type="shadingEngine") or []),
    "images": len(files),
    "worn_files": sorted({os.path.basename(p).lower() for f, p in paths.items() if p and f in worn}),
    "image_files": sorted({os.path.basename(p).lower() for p in paths.values() if p}),
    "image_folders": sorted({os.path.dirname(os.path.abspath(p)) for p in paths.values() if os.path.isabs(p)}),
    "bones": by["joint"],
    "by_type": by,
    # A skin that deforms a MESH: one on the rig's own spline curve is apparatus the
    # bake drops by design, and counting it read a real tube rig as a lost skin.
    "deformed_meshes": sum(
        1
        for sc in cmds.ls(type="skinCluster") or []
        if any(
            cmds.nodeType(g) == "mesh"
            for g in cmds.skinCluster(sc, query=True, geometry=True) or []
        )
    ),
    "anim_curves": len(cmds.ls(type="animCurve") or []),
    # The generated scene's parts that stand still under one that turns.
    "still_keyed": sorted(
        n for n in cmds.ls("rt_*_part*", type="transform") or [] if cmds.listConnections(n, type="animCurve")
    ),
    "visibility_curves": len(
        [
            c
            for c in (cmds.ls(type="animCurve") or [])
            if any(
                p.endswith((".visibility", ".v"))
                for p in cmds.listConnections(c, source=False, plugs=True) or []
            )
        ]
    ),
    "verts": verts,
    "faces": faces,
    "clock": [
        cmds.playbackOptions(q=True, ast=True),
        cmds.playbackOptions(q=True, aet=True),
        cmds.currentUnit(q=True, time=True),
    ],
    # By LEAF: a mangled PARENT would otherwise make every descendant's long path
    # count too, and the detail line has to name a real number.
    "mangled_names": len(
        [n for n in (cmds.ls(long=True) or []) if "FBXASC" in n.rsplit("|", 1)[-1]]
    ),
    # Through the ENGINE's own predicate, not a second copy of it: the harness must
    # not be able to disagree with production about what "drives nothing" means.
    "orphan_utility_nodes": len(
        [n for n in (cmds.ls(type=_UTILITY_TYPES) or []) + files if not _is_wired(n)]
    ),
}
# Where each object stands (see the .blend census, which answers in the same terms).
import maya.api.OpenMaya as om

to_cm = om.MDistance(1.0, om.MDistance.uiUnit()).asCentimeters()
first, last = (int(round(v)) for v in out["clock"][:2])
shapes = {}
for m in meshes:
    for path in cmds.ls(m, allPaths=True, long=True):
            shapes.setdefault(path.rsplit("|", 1)[0], []).append(path)


def _box(paths):  # of the points themselves: Maya's box of a turned mesh is a box of its box
    points = []
    for path in paths:
        held = om.MSelectionList()
        held.add(path)
        array = om.MFnMesh(held.getDagPath(0)).getPoints(om.MSpace.kWorld)  # held: its points are views of it
        points += [(p.x, p.y, p.z) for p in array]
    return [pick(p[axis] for p in points) for pick in (min, max) for axis in range(3)] if points else [0.0] * 6


def _drawn(path, known):  # it, all above it, and the layer each is on
    if path not in known:
        above = path.rsplit("|", 1)[0]
        known[path] = (
            (not above or _drawn(above, known))
            and bool(cmds.getAttr(path + ".visibility"))
            and (not cmds.getAttr(path + ".overrideEnabled") or bool(cmds.getAttr(path + ".overrideVisibility")))
        )
    return known[path]


# Left out: Maya's own cameras, in every scene, and a locator drawn off its origin
# (frozen in place), whose place either app may have at the one or the other.
apart = {c.rsplit("|", 1)[0] for c in cmds.ls(type="camera", long=True) if cmds.camera(c, q=True, startupCamera=True)}
apart |= {n.rsplit("|", 1)[0] for n in cmds.ls(type="locator", long=True) if any(cmds.getAttr(n + ".localPosition")[0])}
shown = {}
stands = {}
for frame in sorted({first, round((first + last) / 2), last}):
    cmds.currentTime(frame)
    known = {}
    for node, under in shapes.items():
        leaf = node.rsplit("|", 1)[-1]
        shown.setdefault(_plain(leaf), {}).setdefault(node, []).append(any(_drawn(p, known) for p in under))
    for node in cmds.ls(type="transform", long=True):
        if node in apart:
            continue
        if node in shapes:
            at = _box(shapes[node])
        else:
            at = [v * to_cm for v in cmds.xform(node, query=True, worldSpace=True, matrix=True)[12:15]]
        leaf = node.rsplit("|", 1)[-1]
        stands.setdefault(_plain(leaf), {}).setdefault(node, []).append(at)
out["shown"] = {name: list(by.values())[0] for name, by in shown.items() if len(by) == 1}
out["stands"] = {name: list(by.values())[0] for name, by in stands.items() if len(by) == 1}
json.dump(out, open(OUT, "w"), indent=1)
print("===CENSUS OK===", flush=True)
# Not os._exit: on Windows it still runs every DLL's process-detach, where Maya
# faults in its own destructors -- each green hop then filed a crash dump and an
# untitled[Recovered-...].ma in %TEMP% (37 of them over two days of runs).
import pythontk as ptk
ptk.ProcessExit.hard_exit(0)
"""
)

#: A .ma carrying the traps a round trip actually trips over. One skinned mesh
#: per side, and the two meshes SHARE A SHORT NAME under different parents --
#: legal in Maya, and the shape that seeded the 2026-09-20 cascade (the flatten
#: names its wrapper after the short name, ``cmds.group`` uniquified the clash,
#: and the twin lost its skin two hops later). Beside them, two materials that read
#: packed maps whose separate source maps lie in the same folder, and one whose
#: images are not on disk.
_FIXTURE = (
    _PREAMBLE
    + """
import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds
OUT = sys.argv[1]
cmds.file(new=True, force=True)
cmds.currentUnit(linear="centimeter", time="ntsc")
cmds.playbackOptions(animationStartTime=0, animationEndTime=40, minTime=1, maxTime=30)
shader = cmds.shadingNode("lambert", asShader=True, name="rt_mat")
sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="rt_matSG")
cmds.connectAttr(shader + ".outColor", sg + ".surfaceShader", force=True)
for side in ("L", "R"):
    grp = cmds.group(empty=True, name="rt_" + side + "_GRP")
    cmds.setKeyframe(grp, attribute="translateX", t=1, v=0)
    cmds.setKeyframe(grp, attribute="translateX", t=30, v=25)
    tube = cmds.polyCylinder(name="rt_mesh", height=10, sx=10, sy=6, r=1,
                             axis=(1, 0, 0))[0]
    cmds.makeIdentity(tube, apply=True, t=True, r=True, s=True)
    tube = cmds.ls(cmds.parent(tube, grp, relative=True)[0], long=True)[0]
    cmds.sets(tube, edit=True, forceElement=sg)
    cmds.select(clear=True)
    chain = [cmds.joint(p=p, name="rt_" + side + "_jnt%d" % (i + 1))
             for i, p in enumerate([(-5, 0, 0), (0, 0, 0), (5, 0, 0)])]
    cmds.parent(chain[0], grp, relative=True)
    cmds.setKeyframe(chain[1], attribute="rotateZ", t=1, v=0)
    cmds.setKeyframe(chain[1], attribute="rotateZ", t=30, v=35)
    # A SECOND joint root, so the skin spans two -- what the flatten exists for.
    plug = cmds.group(empty=True, name="rt_" + side + "_PLUG")
    cmds.select(clear=True)
    anchor = cmds.joint(p=(9, 0, 0), name="rt_" + side + "_anchor")
    cmds.parent(anchor, plug)
    cmds.skinCluster(cmds.ls(chain, long=True) + [anchor], tube,
                     toSelectedBones=True, maximumInfluences=2)
    # A part that rides the skin's middle joint, holding another.
    clip = cmds.parent(cmds.polyCube(name="rt_" + side + "_clip", width=3)[0], chain[1], relative=True)[0]
    cmds.setAttr(clip + ".translate", 1, 4, 0)
    tab = cmds.parent(cmds.polyCube(name="rt_" + side + "_tab")[0], clip, relative=True)[0]
    cmds.setAttr(tab + ".translate", 0, 2, 1)
    for node in (clip, tab):
        cmds.sets(node, edit=True, forceElement=sg)

# A rigid prop: joints that skin nothing, each with the part that turns with it.
cmds.select(cmds.group(empty=True, name="rt_LAMP"))
cmds.setAttr("rt_LAMP.translate", 60, 0, -20)
hinges = [cmds.joint(name="rt_hinge%d" % i, relative=True, position=p)
          for i, p in enumerate([(0, 0, 0), (0, 12, 0), (0, 9, 3)])]
cmds.setAttr(hinges[1] + ".jointOrient", 15, 25, 35)
for hinge, angle in zip(hinges, (40, 55, -30)):
    cmds.setKeyframe(hinge, attribute="rotateZ", t=1, v=0)
    cmds.setKeyframe(hinge, attribute="rotateZ", t=30, v=angle)
    part = cmds.parent(cmds.polyCube(name=hinge.replace("hinge", "strut"), height=6)[0], hinge, relative=True)[0]
    cmds.setAttr(part + ".translate", 0, 4, 0)
    cmds.sets(part, edit=True, forceElement=sg)

# A part that turns on driven keys, holding parts that do not move, near the origin and
# far from it: a bake samples the still ones through float32 matrices, whose steps grow
# with the distance, and what is left of that is no motion of theirs.
for where, far in (("near", 30.0), ("far", 1500.0)):
    dial = cmds.spaceLocator(name="rt_" + where + "_dial")[0]
    cmds.setKeyframe(dial, attribute="translateY", t=1, v=0)
    cmds.setKeyframe(dial, attribute="translateY", t=30, v=10)
    arm = cmds.polyCube(name="rt_" + where + "_arm", width=20)[0]
    cmds.setAttr(arm + ".translate", far, 40.0, far * 0.7)
    for value, angle in ((0, 0), (10, 137)):
        cmds.setDrivenKeyframe(arm + ".rotateY", currentDriver=dial + ".translateY", driverValue=value, value=angle)
        cmds.setDrivenKeyframe(arm + ".rotateX", currentDriver=dial + ".translateY", driverValue=value, value=angle / 3.0)
    parent = arm
    for n, offset in enumerate(((30.1, 2.3, 7.7), (12.9, 31.3, 3.1))):
        child = cmds.polyCube(name="rt_" + where + "_part" + str(n))[0]
        child = cmds.parent(child, parent, relative=True)[0]
        cmds.setAttr(child + ".translate", *offset)
        cmds.setAttr(child + ".rotate", 11.3 * (n + 1), 47.9, 5.7)
        parent = child

# A sliding carriage: two parts on one shared mesh, a hidden part nothing hangs from,
# and a hose that stays put in the world though it hangs under the carriage.
slide = cmds.group(empty=True, name="rt_slide")
cmds.setAttr(slide + ".translate", -40, 5, 60)
cmds.setKeyframe(slide, attribute="translateY", t=1, v=5)
cmds.setKeyframe(slide, attribute="translateY", t=30, v=45)
one = cmds.parent(cmds.polyCube(name="rt_pad_a")[0], slide, relative=True)[0]
two = cmds.instance(one, name="rt_pad_b")[0]
cmds.setAttr(one + ".translate", 3, 0, 0)
cmds.setAttr(two + ".translate", -3, 1, 2)
cmds.setAttr(two + ".rotate", 10, 20, 30)
spare = cmds.parent(cmds.polyCube(name="rt_spare")[0], slide, relative=True)[0]
cmds.setAttr(spare + ".translate", 0, 2, 7)
cmds.setAttr(spare + ".visibility", 0)
mark = cmds.parent(cmds.spaceLocator(name="rt_mark")[0], slide, relative=True)[0]
cmds.setAttr(mark + ".translate", 4, 4, 4)
cmds.setAttr(mark + ".visibility", 0)
store = cmds.group(empty=True, name="rt_store", parent=slide)
kept = cmds.parent(cmds.polyCube(name="rt_kept")[0], store, relative=True)[0]
cmds.setAttr(store + ".visibility", 0)
filed = cmds.parent(cmds.polyCube(name="rt_filed")[0], slide, relative=True)[0]
cmds.setAttr(filed + ".translate", -6, 2, 0)
layer = cmds.createDisplayLayer(name="rt_layer", empty=True)
cmds.editDisplayLayerMembers(layer, filed, noRecurse=True)
cmds.setAttr(layer + ".visibility", 0)
hose = cmds.parent(cmds.polyCylinder(name="rt_hose")[0], slide, relative=True)[0]
cmds.setAttr(hose + ".inheritsTransform", 0)
cmds.setAttr(hose + ".translate", 12, 3, -9)
for node in (one, spare, hose, kept, filed):
    cmds.sets(node, edit=True, forceElement=sg)
cmds.sets(two, edit=True, forceElement=sg)

# A part that turns with its locator, the locator's place frozen into it: it is drawn,
# and turns, away from its own origin, and what hangs under it stands where it stood.
seat = cmds.group(empty=True, name="rt_seat")
cmds.setAttr(seat + ".rotate", 0, 90, 0)
peg = cmds.parent(cmds.spaceLocator(name="rt_peg")[0], seat, relative=True)[0]
pin = cmds.parent(cmds.polyCube(name="rt_pin", width=4)[0], peg, relative=True)[0]
cmds.setAttr(peg + ".translate", 10, 20, 30)
cmds.makeIdentity(peg, apply=True, translate=True, rotate=True, scale=True)
tip = cmds.parent(cmds.polyCube(name="rt_tip")[0], pin, relative=True)[0]
cmds.setAttr(tip + ".translate", 14, 20, 30)
cmds.setKeyframe(peg, attribute="rotateZ", t=1, v=0)
cmds.setKeyframe(peg, attribute="rotateZ", t=30, v=70)
for node in (pin, tip):
    cmds.sets(node, edit=True, forceElement=sg)

# A part whose construction history comes before the mesh it draws, and one that holds
# the format's own rotation order as an attribute, as an older import left them.
knob = cmds.polyCube(name="rt_knob", constructionHistory=False)[0]
cmds.polyExtrudeFacet(knob + ".f[0]", localTranslateZ=3)
cmds.reorder(knob + "|" + cmds.listRelatives(knob, shapes=True, noIntermediate=True)[0], back=True)
cmds.setAttr(knob + ".translate", 6, 7, -30)
tag = cmds.polyCube(name="rt_tag", width=9)[0]
cmds.setAttr(tag + ".rotateOrder", 2)
cmds.addAttr(tag, longName="RotationOrder", attributeType="enum", enumName="eEulerXYZ:eEulerXZY:eEulerYZX")
cmds.addAttr(tag, longName="RotationActive", attributeType="bool")
cmds.addAttr(tag, longName="InheritType", attributeType="enum", enumName="a:b:c")
cmds.setAttr(tag + ".translate", 16, 7, -30)
cmds.setAttr(tag + ".rotate", 35, 50, 80)
for node in (knob, tag):
    cmds.sets(node, edit=True, forceElement=sg)

# Two materials reading packed maps, their separate source maps in the same folder:
# a transfer names the files a material names, never others it finds or writes.
import maya.api.OpenMaya as om
from mayatk.mat_utils.game_shader import GameShader

maps = os.path.join(os.path.dirname(OUT), "maps").replace(os.sep, "/")
os.makedirs(maps, exist_ok=True)
for name in ("crate", "lid"):
    for kind in (
        "BaseMap", "AlbedoTransparency", "MSAO", "MetallicSmoothness", "Normal",
        "Base_Color", "Metallic", "Roughness", "Ambient_Occlusion",
    ):
        rgba = {"Normal": (128, 128, 255, 255), "Roughness": (90, 90, 90, 255)}.get(kind, (200, 120, 60, 170))
        image = om.MImage()
        image.create(8, 8, 4, om.MImage.kByte)
        image.setPixels(bytearray(bytes(rgba) * 64), 8, 8)
        image.writeToFile(maps + "/" + name + "_" + kind + ".png", "png")
for x, (name, kinds, packed) in enumerate((
    ("crate", ("BaseMap", "MSAO", "Normal"), {"mask_map": True}),
    ("lid", ("AlbedoTransparency", "MetallicSmoothness", "Normal"),
     {"metallic_smoothness": True, "albedo_transparency": True}),
)):
    node = str(GameShader(log_level="WARNING").create_network(
        [maps + "/" + name + "_" + kind + ".png" for kind in kinds],
        name=name + "_mat", shader_type="standard_surface", **packed))
    if cmds.nodeType(node) != "shadingEngine":
        node = cmds.listConnections(node, type="shadingEngine")[0]
    cube = cmds.polyCube(name="rt_" + name)[0]
    cmds.setAttr(cube + ".translate", 20 + 3 * x, 0, 0)
    cmds.sets(cube, edit=True, forceElement=node)

# And one whose images are not on disk, by a whole path and by one the project finds.
lost = cmds.shadingNode("standardSurface", asShader=True, name="lost_mat")
lost_sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="lost_matSG")
cmds.connectAttr(lost + ".outColor", lost_sg + ".surfaceShader")
for plug, path in (
    ("baseColor", maps + "/gone/sign.png"),
    ("specularRoughness", "sourceimages/gone/sign_Roughness.png"),
):
    node = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
    cmds.setAttr(node + ".fileTextureName", path, type="string")
    out = ".outColor" if plug == "baseColor" else ".outAlpha"
    cmds.connectAttr(node + out, lost + "." + plug)
cube = cmds.polyCube(name="rt_sign")[0]
cmds.setAttr(cube + ".translate", 26, 0, 0)
cmds.sets(cube, edit=True, forceElement=lost_sg)
# A mesh under a group of its own short name, as production scenes hold them: Blender
# holds one object per name, so the bridge sends the twin as ``<name>_1``.
shell = cmds.group(empty=True, name="rt_shell")
cmds.setAttr(shell + ".translate", 32, 0, 0)
inner = cmds.group(empty=True, name="rt_shell_inner", parent=shell)
twin = cmds.parent(cmds.polyCube(name="rt_shell_part")[0], inner, relative=True)[0]
cmds.setKeyframe(twin, attribute="visibility", time=1, value=1)
cmds.setKeyframe(twin, attribute="visibility", time=24, value=0)
cmds.rename(twin, "rt_shell")
cmds.file(rename=OUT)
cmds.file(save=True, type="mayaAscii", force=True)
print("===FIXTURE OK===", flush=True)
# Not os._exit: on Windows it still runs every DLL's process-detach, where Maya
# faults in its own destructors -- each green hop then filed a crash dump and an
# untitled[Recovered-...].ma in %TEMP% (37 of them over two days of runs).
import pythontk as ptk
ptk.ProcessExit.hard_exit(0)
"""
)


def _whole(clock):
    """A census clock's start and end as whole frames."""
    return [int(round(float(v))) for v in clock[:2]]


#: How far (cm) an object may stand from the source's: the bakes sample whole frames
#: and reduce their keys within a hundredth of a centimeter per joint of a chain.
_PLACE_TOLERANCE = 0.5


def _arrived(source, got):
    """``({a source mesh: the name it arrived under}, [those that did not arrive])``.

    A mesh arrives under its own name, or -- where another transform of the source
    shares its short name (the name is no key of the source's ``stands``) -- under
    ``<name>_<n>``: Blender holds one object per name, so the bridge sends each twin
    of a short name renamed apart (``uniquify_short_names``), and it keeps that name."""
    shown, there = source.get("shown", {}), got.get("shown", {})
    under, lost, taken = {}, [], set()
    for name in sorted(shown):
        if name in there:
            under[name] = name
            continue
        twins = [] if name in source.get("stands", {}) else sorted(
            other
            for other in there
            if other not in shown and other not in taken and re.fullmatch(re.escape(name) + r"_\d+", other)
        )
        if twins:
            under[name] = twins[0]
            taken.add(twins[0])
        else:
            lost.append(name)
    return under, lost


def _shown_otherwise(source, got, under=None):
    """``[(name, as the source's screen has it, as this one does)]`` of every mesh
    both censuses know that shows where the other is hidden, at any of the frames;
    *under* names a mesh that arrived renamed (:func:`_arrived`)."""
    under = under or {}
    return sorted(
        (name, "".join("10"[not v] for v in was), "".join("10"[not v] for v in got[under.get(name, name)]))
        for name, was in source.items()
        if under.get(name, name) in got and got[under.get(name, name)] != was
    )


def _misplaced(source, got):
    """``[(cm off, name, what it is)]`` of every object both censuses know, the
    farthest from the source's place first; only those beyond the tolerance."""
    off = []
    for name, was in source.items():
        now = got.get(name)
        # A box against an origin: a mesh with no points left, or a group that holds one.
        if not now or [len(a) for a in was] != [len(a) for a in now]:
            continue
        far = max(abs(a - b) for then, here in zip(was, now) for a, b in zip(then, here))
        if far > _PLACE_TOLERANCE:
            off.append((round(far, 2), name, "mesh" if len(was[0]) == 6 else "origin"))
    return sorted(off, reverse=True)


def _write(text, work, name, via="fbx"):
    """Render a child script into *work*, substituting the tokens it declares.

    ``__ROOTS__``, ``__VIA__`` and ``__PROJECT__``, by textual replacement rather
    than ``format``: these scripts are full of ``{}`` dict literals (see the module
    note above). A bake is a project file, never a temp one, so each run is its own
    project: ``<work>/project``, which holds every hop's bake and goes with the run.
    """
    project = os.path.join(work, "project")
    os.makedirs(project, exist_ok=True)
    path = os.path.join(work, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            text.replace("__ROOTS__", repr(_ROOTS))
            .replace("__VIA__", repr(via))
            .replace("__PROJECT__", repr(project))
        )
    return path


#: Executable discovery, through the primitive the bridges themselves use
#: (``$ENV -> find_app -> install-dir scan``, newest install wins) rather than a
#: fourth hand-rolled copy of it. ``MAYATK_MAYAPY`` is honored first so this
#: agrees with ``run_tests.py`` about which Maya the suite means.
_APPS = {
    "blender": dict(
        env_vars=("BLENDER_EXE",),
        app_names=("blender",),
        scan_globs=(r"{program_files}\Blender Foundation\Blender*\blender.exe",),
    ),
    "mayapy": dict(
        env_vars=("MAYATK_MAYAPY", "MAYAPY_EXE"),
        location_env_vars=(("MAYA_LOCATION", ("bin", "mayapy.exe")),),
        app_names=("mayapy",),
        scan_globs=(r"{program_files}\Autodesk\Maya*\bin\mayapy.exe",),
    ),
}


def _find(app):
    """The Blender / mayapy executable, env override first."""
    return ptk.AppLauncher.resolve_app_path(**_APPS[app])


def _run(app, script, args, marker, log, timeout):
    """Run *script* under *app*; True when *marker* reached its stdout."""
    exe = _find(app)
    if not exe:
        return False, f"{app} not found"
    argv = (
        [exe, "--background", "--factory-startup", "--python", script, "--"] + args
        if app == "blender"
        else [exe, script] + args
    )
    t0 = time.time()
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    out = (proc.stdout or "") + (proc.stderr or "")
    with open(log, "w", encoding="utf-8", errors="replace") as fh:
        fh.write(out)
    return marker in out, f"{time.time() - t0:.0f}s, log {os.path.basename(log)}"


def _listing(folders):
    """``{path: (size, write time)}`` of every file directly in *folders*."""
    found = {}
    for folder in {os.path.normcase(os.path.abspath(f)) for f in folders}:
        for entry in os.scandir(folder) if os.path.isdir(folder) else ():
            if entry.is_file():
                found[os.path.join(folder, entry.name)] = (entry.stat().st_size, entry.stat().st_mtime_ns)
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scene", help="A .ma/.mb to round-trip (default: generated)")
    parser.add_argument("--hops", type=int, default=4)
    parser.add_argument(
        "--via",
        choices=("fbx", "usd"),
        default="fbx",
        help="The carrier BOTH legs use. The routes are independent engines with "
        "their own manifest sections, so a fixed point on one says nothing about "
        "the other.",
    )
    parser.add_argument("--keep", action="store_true", help="Keep the artifacts")
    parser.add_argument("--timeout", type=float, default=3600.0, help="Per hop")
    opts = parser.parse_args(argv)

    # Through the primitive, not mkdtemp: a --keep run, or one whose DCC dies
    # mid-hop, leaves its folder behind, and only a prefix namespace gets swept.
    scratch = ptk.TempArtifacts("mtk_roundtrip", policy="detached")
    work = scratch.dir_path()
    ok, src_census, censuses = True, {}, {}
    try:
        scripts = {
            "to_blend": _write(_HOP_TO_BLEND, work, "_hop_to_blend.py", opts.via),
            "to_ma": _write(_HOP_TO_MA, work, "_hop_to_ma.py", opts.via),
            "census_blend": _write(_CENSUS_BLEND, work, "_census_blend.py"),
            "census_ma": _write(_CENSUS_MA, work, "_census_ma.py"),
            "fixture": _write(_FIXTURE, work, "_fixture.py"),
        }

        source = opts.scene
        if not source:
            source = os.path.join(work, "rt_fixture.ma")
            good, detail = _run(
                "mayapy",
                scripts["fixture"],
                [source],
                "===FIXTURE OK===",
                os.path.join(work, "fixture.log"),
                opts.timeout,
            )
            ok &= check("fixture scene built", good and os.path.isfile(source), detail)
            if not ok:
                return ok
        source = os.path.abspath(source)

        def census(path, tag):
            out = os.path.join(work, tag + ".json")
            blend = path.lower().endswith(".blend")
            good, detail = _run(
                "blender" if blend else "mayapy",
                scripts["census_blend"] if blend else scripts["census_ma"],
                [path, out],
                "===CENSUS OK===",
                os.path.join(work, tag + ".census.log"),
                opts.timeout,
            )
            if not (good and os.path.isfile(out)):
                check(f"census of {tag}", False, detail)
                return None
            with open(out, encoding="utf-8") as fh:
                return json.load(fh)

        src_census = census(source, "source")
        # Every folder the source reads is only read: a hop wrote converted maps into
        # the shared folder a real scene's textures live in. Checked after each hop,
        # and the run ends there, so it never goes on writing.
        read_only = [os.path.dirname(source)] if opts.scene else []
        read_only += (src_census or {}).get("image_folders", ())
        held = _listing(read_only)
        current = source
        for hop in range(1, opts.hops + 1):
            to_blend = current.lower().endswith((".ma", ".mb"))
            dst = os.path.join(work, f"hop{hop}" + (".blend" if to_blend else ".ma"))
            good, detail = _run(
                "blender" if to_blend else "mayapy",
                scripts["to_blend"] if to_blend else scripts["to_ma"],
                [current, dst],
                "===HOP OK===",
                os.path.join(work, f"hop{hop}.log"),
                opts.timeout,
            )
            if not check(f"hop {hop}: {os.path.basename(dst)} produced", good, detail):
                return False
            now = _listing(read_only)
            changed = sorted(p for p in {*held, *now} if held.get(p) != now.get(p))
            if not check(f"hop {hop}: the source's folders are as they were", not changed, ", ".join(changed[:8])):
                return False
            censuses[hop] = census(dst, f"hop{hop}")
            ok &= check(f"hop {hop}: census read", censuses[hop] is not None)
            current = dst

        # --- the contract ----------------------------------------------------
        for hop, got in censuses.items():
            if not got:
                continue
            ok &= check(
                f"hop {hop}: no FBXASC-escaped names",
                got.get("mangled_names", 0) == 0,
                f"{got.get('mangled_names')} mangled",
            )
            if "orphan_utility_nodes" in got:  # a .ma census only -- never a free OK
                ok &= check(
                    f"hop {hop}: no orphaned utility nodes",
                    got["orphan_utility_nodes"] == 0,
                    f"{got['orphan_utility_nodes']} orphaned",
                )
            if "still_keyed" in got:
                ok &= check(
                    f"hop {hop}: a part that stands still has no curve",
                    not got["still_keyed"],
                    ", ".join(got["still_keyed"]),
                )
            if src_census:
                # The receiving scene's materials name the sending scene's own files.
                others = sorted(set(got.get("image_files", ())) - set(src_census.get("image_files", ())))
                ok &= check(
                    f"hop {hop}: every image is one the source's materials name",
                    not others,
                    f"{len(others)} other(s): {', '.join(others[:8])}",
                )
                gone = sorted(set(src_census.get("worn_files", ())) - set(got.get("image_files", ())))
                ok &= check(
                    f"hop {hop}: and every image a material worn there reads is named, on disk or not",
                    not gone,
                    f"{len(gone)} of {len(src_census.get('worn_files', ()))} not named: {', '.join(gone[:8])}",
                )
                # What is missing is compared with nothing below: a joint's parts were.
                under, lost = _arrived(src_census, got)
                ok &= check(
                    f"hop {hop}: every mesh of the source is there",
                    not lost,
                    f"{len(lost)} of {len(src_census.get('shown', {}))} missing: {', '.join(lost[:8])}",
                )
                # Counts cannot see a part sent to the world's origin: each trip
                # moved one more, and only a curve count said so.
                off = _misplaced(src_census.get("stands", {}), got.get("stands", {}))
                ok &= check(
                    f"hop {hop}: every object stands where the source's does",
                    not off,
                    f"{len(off)} elsewhere: {off[:6]}" if off else f"{len(got.get('stands', {}))} compared",
                )
                other = _shown_otherwise(src_census.get("shown", {}), got.get("shown", {}), under)
                ok &= check(
                    f"hop {hop}: the screen shows what the source's does",
                    not other,
                    f"{len(other)} otherwise: {other[:6]}" if other else f"{len(got.get('shown', {}))} compared",
                )
                # In whole frames: Blender's ranges hold no fraction, so a source
                # range starting at 1.25 is 1 from the first hop on (measured on a
                # real scene, where the exact comparison could never pass).
                ok &= check(
                    f"hop {hop}: the scene clock is the source's, in whole frames",
                    _whole(got["clock"]) == _whole(src_census["clock"]),
                    f"{got['clock'][:2]} vs source {src_census['clock'][:2]}",
                )
        # The first hop is lossy by design, but never of a mesh's skin: both carriers
        # hold a skeleton and its weights whatever the rig mode drops around them.
        if src_census and censuses.get(2):
            ok &= check(
                "hop 2: every skinned mesh of the source is still skinned",
                censuses[2].get("deformed_meshes", 0)
                >= src_census.get("deformed_meshes", 0),
                f"{censuses[2].get('deformed_meshes')} vs source "
                f"{src_census.get('deformed_meshes')}",
            )
            # A bake that keys what does not move hands back a keyed scene: an
            # unkeyed skinned rig returned with 90 curves on its 10 joints.
            if not src_census.get("anim_curves"):
                ok &= check(
                    "hop 2: a source with no animation returns with none",
                    not censuses[2].get("anim_curves"),
                    f"{censuses[2].get('anim_curves')} curve(s)",
                )
        # A hop that carried nothing settles at once: an unassigned material and no
        # mesh (a real scene's whole content) made every check below pass on nothing.
        if censuses.get(1):
            ok &= check(
                "hop 1 carried content",
                bool(censuses[1].get("objects") or censuses[1].get("materials")),
                "an empty first hop makes the fixed point a pass about nothing",
            )
        # THE invariant: the second pass decides what the first decided.
        # Every pair a run holds: with --hops 6 the later pairs say whether a scene
        # that carries live rig logic on its first trip (and its baked result from
        # the second on) settles one trip later.
        for a, b in ((n, n + 2) for n in range(1, max(opts.hops - 1, 3))):
            if a in censuses and b in censuses and censuses[a] and censuses[b]:
                drift = {
                    k: (censuses[a][k], censuses[b][k])
                    for k in censuses[a]
                    if k not in ("clock", "image_folders", "stands", "shown") and censuses[a][k] != censuses[b].get(k)
                }
                ok &= check(
                    f"FIXED POINT: hop {b} matches hop {a} exactly",
                    not drift,
                    json.dumps(drift),
                )
    except Exception as e:  # noqa: BLE001 -- the report is the deliverable
        import traceback

        lines.append(f"FAIL setup: {e!r}")
        lines.append(traceback.format_exc())
        ok = False
    finally:
        # The carrier is half of what a result means: the routes are independent
        # engines with their own manifest sections, so a report that does not name
        # the one it measured is a report about nothing in particular.
        lines.append(f"     carrier: {opts.via}, {opts.hops} hop(s)")
        counts = [f"hop {n}: {censuses[n].get('anim_curves')}" for n in sorted(censuses) if n % 2 == 0 and censuses[n]]
        lines.append(f"     curves: source {(src_census or {}).get('anim_curves')}, {', '.join(counts)}")
        if opts.keep:
            lines.append(f"     artifacts kept in {work}")
        else:
            scratch.cleanup(force=True)
    return ok


if __name__ == "__main__":
    result = main()
    for line in lines:
        print(line)
    print(f"===RESULT: {'PASS' if result else 'FAIL'}===")
    sys.stdout.flush()
    sys.exit(0 if result else 1)
