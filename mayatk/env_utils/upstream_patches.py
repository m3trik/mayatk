# !/usr/bin/python
# coding=utf-8
"""Defects in Maya and its file plug-ins (mayaUsd, fbxmaya) that mayatk corrects, each
with the probe that retires it.

ONE home per package (the rule in pythontk's AGENTS.md): every entry is a
:class:`pythontk.UpstreamPatch`, and ``tests/test_upstream_patches.py`` sweeps them,
so the release that fixes one upstream fails that test and names the entry to delete.

Each defect is in compiled code, so no entry replaces anything
(:meth:`~pythontk.UpstreamPatch.applied` is a no-op): its reason names the code of
ours that works around the defect, and its probe runs the STOCK plugin. Nothing here
runs at import.

One Maya loads plug-ins of several versions (Maya 2025.3 has mayaUsd 0.30, its update
2025.3.1 has 0.32), and mayatk supports them together: an entry one of them has fixed
states ``fixed_in``, against the mapping of its upstream below.
"""

import json
import os
import subprocess
import sys

import pythontk as ptk

__all__ = ["DQ_SKIN_READ", "EXPORT_NAME", "INSTANCE_MATERIALS", "JOINT_PARTS", "LAYER_FRAME", "RADIAN_FRAME", "TWIN_PRIMS"]


def _maya_usd_version() -> str:
    """The version of the mayaUsd this Maya loads (``"0.30.0"``)."""
    import maya.cmds as cmds

    from mayatk.core_utils.plugins._plugins import Plugins

    Plugins.load("mayaUsdPlugin")
    return cmds.pluginInfo("mayaUsdPlugin", query=True, version=True)


def _maya_version() -> str:
    """This Maya's own version (``"2025.3.1"``)."""
    import maya.cmds as cmds

    return ".".join(
        str(cmds.about(**{part: True}))
        for part in ("majorVersion", "minorVersion", "patchVersion")
    )


#: mayaUsd: what this Maya loads, and the oldest mayatk's tests are run on. Raise
#: ``oldest`` when that one is dropped, and the sweep names what goes with it.
MAYA_USD = {"version": _maya_usd_version, "oldest": "0.30.0"}
#: Maya itself, for a defect whose fix is in the application.
MAYA = {"version": _maya_version, "oldest": "2025.0"}


LAYER_FRAME = ptk.UpstreamPatch(
    name="mayaUsd: a layer is read in its own unit and up axis, not the scene's",
    target="maya.cmds:mayaUSDImport",
    reason=(
        "mayaUsd 0.30 reads a layer's numbers as they are, so a meter, Z-up layer "
        "(Blender's default USD export) lands 100 times small and on its side; its "
        "reader has no option for either. From 0.31 it converts (upAxis, unit, "
        "axisAndUnitMethod: the options are in that version's source, the result "
        "measured on 0.32). UsdUtils.stage_conform and conform_roots do it here, under "
        "every version, with the reader's own turned off where it has one "
        "(UsdUtils.READER_CONFORM_OFF): a scene stores how it references a layer, and "
        "one saved under either version must open right under the other. When the "
        "oldest version has it, delete those, their uses in UsdUtils.import_scene and "
        "the Reference Manager, and this entry, and ask the reader for "
        "axisAndUnitMethod=addTransform: its default, rotateScale, is lost on a root "
        "with keys. What matches nodes by prim path in import_scene then meets the "
        "group it adds, and a scene in radians still needs ours (RADIAN_FRAME)."
    ),
    tracker="https://github.com/Autodesk/maya-usd",
    fixed_in="0.31.0",
    **MAYA_USD,
)


RADIAN_FRAME = ptk.UpstreamPatch(
    name="mayaUsd: a layer's up axis is turned 90 radians in a scene set to radians",
    target="maya.cmds:mayaUSDImport",
    reason=(
        "Where mayaUsd turns a layer onto the scene's up axis (LAYER_FRAME: from 0.31) "
        "it hands Maya 90 whatever angle the scene works in, so in one set to radians "
        "the layer lands tilted, with either axisAndUnitMethod (measured on 0.32); 0.30 "
        "turns nothing. UsdUtils.conform_roots states the turn in the scene's own "
        "angle. Delete this entry when a stock import stands upright there."
    ),
    tracker="https://github.com/Autodesk/maya-usd/issues",
)


def _stands_as_stated(angle: str) -> bool:
    """Whether a STOCK import, into a scene working in *angle* (``"deg"``,
    ``"rad"``), brings a meter layer of the other up axis in at its size and
    upright. The scene, its angle and its selection are left as they were found."""
    import maya.cmds as cmds
    from pxr import Usd, UsdGeom

    axes = "XYZ"
    scene_up = cmds.upAxis(query=True, axis=True).upper()
    layer_up = "Y" if scene_up == "Z" else "Z"
    selected = cmds.ls(selection=True, long=True) or []
    working = cmds.currentUnit(query=True, angle=True)
    before = set(cmds.ls(assemblies=True, long=True))
    with ptk.TempArtifacts.scoped("mtk_usd_frame_probe") as store:
        path = store.path(extension=".usda")
        stage = Usd.Stage.CreateNew(path)
        UsdGeom.SetStageMetersPerUnit(stage, 1.0)
        UsdGeom.SetStageUpAxis(stage, layer_up)
        stage.SetDefaultPrim(UsdGeom.Xform.Define(stage, "/upstream_probe_frame").GetPrim())
        stage.GetRootLayer().Save()
        del stage
        try:
            cmds.currentUnit(angle=angle)
            cmds.mayaUSDImport(file=path)
            made = cmds.ls("upstream_probe_frame", long=True)
            if len(made) != 1:
                raise RuntimeError(f"the probe's import made {made or 'nothing'}")
            row = 4 * axes.index(layer_up)
            up = cmds.getAttr(f"{made[0]}.worldMatrix[0]")[row : row + 3]
        finally:
            cmds.currentUnit(angle=working)
            cmds.delete([n for n in cmds.ls(assemblies=True, long=True) if n not in before] or [])
            if selected:
                cmds.select(selected, replace=True, noExpand=True)
            else:
                cmds.select(clear=True)
    # One meter up in the layer is 100 of Maya's internal centimeters up in the scene.
    return all(
        abs(value - (100.0 if axis == scene_up else 0.0)) < 1e-3
        for axis, value in zip(axes, up)
    )


@LAYER_FRAME.detects
def _layer_still_read_in_its_own_frame() -> bool:
    """Whether a STOCK import into a scene in degrees still leaves a meter layer of
    the other up axis unconverted."""
    return not _stands_as_stated("deg")


@RADIAN_FRAME.detects
def _layer_still_tilted_in_radians() -> bool:
    """Whether the same import into a scene in radians still lands wrong."""
    return not _stands_as_stated("rad")


JOINT_PARTS = ptk.UpstreamPatch(
    name="mayaUsd: what hangs on a joint is left out of an export",
    target="maya.cmds:mayaUSDExport",
    reason=(
        "mayaUSDExport writes a joint tree as one Skeleton prim, or as nothing with "
        "skeletons off, and goes no further (0.30, skinned or not): the parts of a "
        "lamp arm, a light on a hinge and a locator at a socket were all missing from "
        "a file it called written. The writer is compiled, so nothing is replaced: "
        "UsdJointTrees registers a prim writer at mayaUsd's own extension point for "
        "the write (as_transforms: a tree that skins nothing is written as transforms "
        "with its parts) and grafts what hangs on a skin's joint beside its skeleton "
        "(add_riders). Delete UsdJointTrees, its uses in UsdUtils._export_layer and "
        "this entry when a stock export writes what hangs on a joint; what it does for "
        "TWIN_PRIMS goes with that entry."
    ),
    tracker="https://github.com/Autodesk/maya-usd/issues",
)


@JOINT_PARTS.detects
def _joint_parts_still_left_out() -> bool:
    """Whether a STOCK export of a group holding a joint, skeletons on or off, still
    leaves out the cube that hangs on the joint. (The group is there because mayaUsd
    refuses a root joint outright with skeletons on: it wants a prim above it to make
    its SkelRoot.) The scene and its selection are left as they were found."""
    import maya.cmds as cmds
    from pxr import Usd, UsdGeom

    selected = cmds.ls(selection=True, long=True) or []
    prop = cmds.group(empty=True, name="upstream_probe_prop")
    cmds.select(prop, replace=True)
    joint = cmds.joint(name="upstream_probe_joint")
    cmds.parent(cmds.polyCube(name="upstream_probe_part", constructionHistory=False)[0], joint)
    left_out = []
    try:
        if not cmds.listRelatives(prop, allDescendents=True, type="mesh"):
            raise RuntimeError(f"{JOINT_PARTS.name}: the probe's part is not under its group")
        with ptk.TempArtifacts.scoped("mtk_usd_joint_probe") as store:
            for skeletons in ("none", "auto"):
                path = store.path(extension=".usda")
                cmds.select(prop, replace=True)
                cmds.mayaUSDExport(file=path, selection=True, exportSkels=skeletons)
                stage = Usd.Stage.Open(path)
                left_out.append(not any(prim.IsA(UsdGeom.Mesh) for prim in stage.Traverse()))
                del stage
    finally:
        cmds.delete([node for node in (prop, joint) if cmds.objExists(node)])
        if selected:
            cmds.select(selected, replace=True, noExpand=True)
        else:
            cmds.select(clear=True)
    return any(left_out)


TWIN_PRIMS = ptk.UpstreamPatch(
    name="mayaUsd: two nodes whose names a USD spells alike are written as one prim",
    target="maya.cmds:mayaUSDExport",
    reason=(
        "A USD name holds no colon, and mayaUSDExport writes ns:fan as ns_fan without "
        "looking beside it, so where a node of that name is there the two are one prim, "
        "with what was written last (measured on 0.30). The writer is compiled, so "
        "nothing is replaced: UsdJointTrees writes the second on its own and grafts it "
        "beside the first under a number (twins, add_riders). Delete the twins, their "
        "use in UsdUtils._export_layer and this entry when a stock export writes a prim "
        "for each."
    ),
    tracker="https://github.com/Autodesk/maya-usd/issues",
)


@TWIN_PRIMS.detects
def _twins_still_one_prim() -> bool:
    """Whether a STOCK export of two such nodes under one group still writes one prim
    for both. The scene and its selection are left as they were found."""
    import maya.cmds as cmds
    from pxr import Usd

    selected = cmds.ls(selection=True, long=True) or []
    space = cmds.namespace(add="upstream_probe", parent=":")
    group = cmds.group(empty=True, name="upstream_probe_twins")
    try:
        for name in ("upstream_probe:fan", "upstream_probe_fan"):
            cmds.group(empty=True, name=name, parent=group)
        with ptk.TempArtifacts.scoped("mtk_usd_twin_probe") as store:
            path = store.path(extension=".usda")
            cmds.select(group, replace=True)
            cmds.mayaUSDExport(file=path, selection=True)
            stage = Usd.Stage.Open(path)
            written = len(stage.GetPrimAtPath(f"/{group}").GetChildren())
            del stage
    finally:
        cmds.delete(group)
        cmds.namespace(removeNamespace=space)
        if selected:
            cmds.select(selected, replace=True, noExpand=True)
        else:
            cmds.select(clear=True)
    if not written:
        raise RuntimeError(f"{TWIN_PRIMS.name}: the probe's export holds neither")
    return written < 2


DQ_SKIN_READ = ptk.UpstreamPatch(
    name="mayaUsd: a dual-quaternion skin with authored normals crashes the import",
    target="maya.cmds:mayaUSDImport",
    reason=(
        "Maya's USD import dies (an access violation: nothing raises, so nothing can "
        "catch it) when it wires a dualQuaternion skin onto a mesh whose normals it has "
        "just set from the file, a normal per face corner, which mayaUSDExport writes "
        "for every polygon mesh (defaultMeshScheme='none'). Measured on Maya 2025.3 / "
        "mayaUsd 0.30 with a skinned cylinder a plain mayaUSDExport wrote. The fault is "
        "Maya's, and the plugin's source says so: Maya 2027.3 fixes it, and mayaUsd "
        "0.38 avoids it on an older Maya by dropping those meshes' normals, which the "
        "probe still counts as the defect (the correction keeps both). The reader is "
        "compiled, so nothing is replaced: UsdUtils.import_scene reads such a stage "
        "through an overlay stating classicLinear (dq_safe_source) and puts the method "
        "back afterwards (apply_skinning_methods), and a live read of one is refused "
        "(crashing_skins, live_read_options, UsdReadRefused). Delete those, the method "
        "restore included, and this entry when a stock import brings the skin in with "
        "its method and its normals; the dqsSupportNonRigid line in "
        "apply_skinning_methods stays unless the reader sets it too."
    ),
    tracker="https://github.com/Autodesk/maya-usd/issues",
    fixed_in="2027.3",
    **MAYA,
)

INSTANCE_MATERIALS = ptk.UpstreamPatch(
    name="fbxmaya: an instance is written in the materials of one whose name starts with its own",
    target="maya.cmds:FBXExport",
    reason=(
        "Maya's FBX plug-in finds the materials of an instance by the start of its "
        "path, so of two instances of one mesh, bolt_10 and then bolt_1, each in its "
        "own shader, the second is written in the first's, and its own material, if "
        "nothing else wears it, is not in the file at all (measured on Maya 2025 / "
        "FBX 2020.3.6, with Instances on or off, its faces' materials too). In the "
        "other order both are right. The writer is compiled, so nothing is replaced: "
        "FbxUtils holds the shorter name before the longer one for the write and puts "
        "it back (_instances_mistaken, _instances_told_apart). Delete those two, their "
        "use in FbxUtils.offsets_folded and this entry when a stock write gives each "
        "its own."
    ),
)


@INSTANCE_MATERIALS.detects
def _instance_still_mistaken() -> bool:
    """Whether a STOCK export of two such instances still gives both the first's
    material. The scene and its selection are left as they were found."""
    import maya.cmds as cmds
    import maya.mel as mel

    selected = cmds.ls(selection=True, long=True) or []
    made = []
    try:
        first = cmds.polyCube(name="upstream_probe_10", constructionHistory=False)[0]
        pair = [first, cmds.instance(first, name="upstream_probe_1")[0]]
        made += pair
        for node in pair:
            shader = cmds.shadingNode("lambert", asShader=True, name=f"{node}_mat")
            group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f"{node}_matSG")
            made += [shader, group]
            cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
            cmds.sets(node, edit=True, forceElement=group)
        with ptk.TempArtifacts.scoped("mtk_fbx_instance_probe") as store:
            path = store.path(extension=".fbx").replace("\\", "/")
            cmds.select(pair, replace=True)
            mel.eval(f'FBXExport -f "{path}" -s')
            fbx = ptk.FbxFile.load(path)
            written = [fbx.object_name(r) for r in fbx.iter_objects() if r["name"] == "Material"]
    finally:
        cmds.delete([node for node in made if cmds.objExists(node)])
        if selected:
            cmds.select(selected, replace=True, noExpand=True)
        else:
            cmds.select(clear=True)
    return len(written) < 2


#: What every probe's own mayapy runs around its lines (:func:`_steps_in_its_own_maya`):
#: Maya in a throwaway project, and ``say``, a JSON line for each step reached.
_CHILD = r'''
import json, os, sys

said, folder = sys.argv[1], sys.argv[2]


def say(**state):
    with open(said, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(state) + "\n")


import maya.standalone

maya.standalone.initialize(name="python")
import maya.cmds as cmds

cmds.workspace(folder, openWorkspace=True)
%s
try:
    import pythontk

    pythontk.ProcessExit.hard_exit(0)
except Exception:
    os._exit(0)
'''


def _steps_in_its_own_maya(name: str, lines: str, first: str) -> dict:
    """The steps *lines* said (``say(step=...)``, each with what it stated) in a mayapy
    of its own, up to its end or its crash.

    A defect that takes its process with it is probed there (the mayapy beside this
    Maya), never in this session: headless, in a throwaway project, with no crash
    dialog and no recovery save.

    Parameters:
        name: The entry's, for what is raised.
        lines: What the mayapy runs once Maya is up, with ``cmds`` and ``folder``.
        first: The step before the defect; one that ended short of it says nothing.

    Raises:
        FileNotFoundError: No mayapy is found beside this Maya.
        RuntimeError: The mayapy did not reach *first*, or did not end in time.
    """
    mayapy = ptk.AppLauncher.companion_python()
    if not mayapy or not os.path.isfile(mayapy):
        raise FileNotFoundError(f"{name}: no mayapy beside {sys.executable}")
    env = dict(
        os.environ,
        MAYA_DISABLE_CER="1",
        MAYA_DEBUG_NO_SAVE_ON_CRASH="1",
        MAYA_SKIP_USERSETUP_PY="1",
    )
    if sys.platform == "win32":
        env.pop("QT_QPA_PLATFORM", None)  # Autodesk's licensing helpers read it
    with ptk.TempArtifacts.scoped("mtk_upstream_probe") as store:
        folder = store.dir_path()
        script = os.path.join(folder, "probe.py")
        said = os.path.join(folder, "steps.jsonl")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write(_CHILD % lines)
        try:
            run = subprocess.run(
                [mayapy, script, said, folder],
                cwd=folder,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=600,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"{name}: the probe's mayapy did not end in 600 s") from error
        steps = {}
        if os.path.isfile(said):
            with open(said, encoding="utf-8") as handle:
                for line in handle:
                    state = json.loads(line)
                    steps[state.pop("step")] = state
    if first not in steps:
        raise RuntimeError(
            f"{name}: the probe's mayapy ended before its step {first!r} "
            f"(exit {run.returncode}): {(run.stderr or run.stdout).strip()[-600:]}"
        )
    return steps


#: A skinned cylinder set to dual quaternion, written by a plain mayaUSDExport and
#: read back by a plain mayaUSDImport.
_DQ_LINES = r'''
cmds.loadPlugin("mayaUsdPlugin", quiet=True)
limb = cmds.polyCylinder(height=4, subdivisionsHeight=6, name="limb")[0]
cmds.select(clear=True)
joints = [cmds.joint(position=(0, y, 0)) for y in (-2, 0, 2)]
cluster = cmds.skinCluster(joints, limb, toSelectedBones=True)[0]
cmds.setAttr(cluster + ".skinningMethod", 1)
cmds.select(cmds.group(limb, joints[0], name="rig"), replace=True)
path = os.path.join(folder, "skin.usda")
cmds.mayaUSDExport(
    file=path, selection=True, exportSkels="auto", exportSkin="auto", defaultMeshScheme="none"
)
cmds.file(new=True, force=True)
say(step="import")
cmds.mayaUSDImport(file=path)
clusters = cmds.ls(type="skinCluster") or []
shapes = cmds.ls(type="mesh", noIntermediate=True, long=True) or []
say(
    step="imported",
    method=cmds.getAttr(clusters[0] + ".skinningMethod") if clusters else None,
    normals=bool(shapes)
    and cmds.polyNormalPerVertex(shapes[0] + ".vtxFace[0][0]", query=True, freezeNormal=True) == [True],
)
'''


@DQ_SKIN_READ.detects
def _dq_skin_still_unreadable() -> bool:
    """Whether a STOCK import still crashes on a dual-quaternion skin with authored
    normals, or brings it in without its method or without those normals."""
    steps = _steps_in_its_own_maya(DQ_SKIN_READ.name, _DQ_LINES, "import")
    read = steps.get("imported")
    return read is None or read.get("method") != 1 or not read.get("normals")


EXPORT_NAME = ptk.UpstreamPatch(
    name="Maya: asked for an export's file once a callback has exported another, it crashes",
    target="maya.OpenMaya:MFileIO.beforeExportFilename",
    reason=(
        "MFileIO's before-export questions (beforeExportFilename, "
        "beforeExportUserFileTranslator) take Maya down once a kBeforeExport callback has "
        "exported a file of its own (measured on 2025.3, 16 sessions of 16; an import or a "
        "save in between does no harm). Which callback comes after which differs from session to session. "
        "Maya hands the file to the check before (kBeforeExportCheck), so "
        "DataNodes._note_file and FbxUtils._on_export_check note it there. Maya asks too, "
        "at every export (maya/app/startup/masterLayerOnExport.py): where another tool "
        "exports in the middle of one, Maya can crash with nothing of ours in it, and "
        "nothing here mends that. When Maya answers, ask it in the callback itself: delete "
        "DataNodes._note_file, _noted_file and the check callbacks they need, the note in "
        "FbxUtils._on_export_check, and this entry; test_data_nodes no longer needs Maya's "
        "own callback out."
    ),
    tracker="https://www.autodesk.com/support/technical/product/maya",
)


#: An export with nothing in between (the control), then one in whose middle the callback
#: exports another file before it asks which one is written. One callback does both: Maya
#: calls two in an order that differs from session to session.
_EXPORT_LINES = r'''
import maya.api.OpenMaya as om
import maya.OpenMaya as om1

nested, inside, told = [], [], []


def another_tools(_):
    if inside:
        return
    if nested:
        inside.append(True)
        cmds.file(os.path.join(folder, "side.ma"), exportAll=True, type="mayaAscii", force=True)
        inside.clear()
    told.append(os.path.basename(om1.MFileIO.beforeExportFilename()))


def export(name):
    cmds.file(os.path.join(folder, name), exportAll=True, type="mayaAscii", force=True)
    return told[-1] == name


om.MSceneMessage.addCallback(om.MSceneMessage.kBeforeExport, another_tools)
cmds.polyCube()
say(step="alone", right=export("alone.ma"))
nested.append(True)
say(step="around", right=export("around.ma"))
'''


@EXPORT_NAME.detects
def _export_still_loses_its_name() -> bool:
    """Whether a STOCK Maya still dies, or names another file, when it is asked which
    file is written after a callback has exported one."""
    steps = _steps_in_its_own_maya(EXPORT_NAME.name, _EXPORT_LINES, "alone")
    if not steps["alone"]["right"]:
        raise RuntimeError(f"{EXPORT_NAME.name}: an export alone is misnamed too, so the probe cannot tell")
    return not steps.get("around", {}).get("right")
