# !/usr/bin/python
# coding=utf-8
"""Defects in Maya's file plug-ins (mayaUsd, fbxmaya) that mayatk corrects, each with
the probe that retires it.

ONE home per package (the rule in pythontk's AGENTS.md): every entry is a
:class:`pythontk.UpstreamPatch`, and ``tests/test_upstream_patches.py`` sweeps them,
so the release that fixes one upstream fails that test and names the entry to delete.

Each defect is in compiled code, so no entry replaces anything
(:meth:`~pythontk.UpstreamPatch.applied` is a no-op): its reason names the code of
ours that works around the defect, and its probe runs the STOCK plugin. Nothing here
runs at import.
"""

import json
import os
import subprocess
import sys

import pythontk as ptk

__all__ = ["DQ_SKIN_READ", "INSTANCE_MATERIALS", "JOINT_PARTS"]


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
        "this entry when a stock export writes what hangs on a joint."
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
        "apply_skinning_methods stays unless the reader sets it too. The probe "
        "answers for the Maya it runs in: one that passes it retires nothing "
        "while an older Maya mayatk supports still fails it."
    ),
    tracker="https://github.com/Autodesk/maya-usd/issues",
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


#: What the probe's own mayapy runs: a skinned cylinder set to dual quaternion,
#: written by a plain mayaUSDExport and read back by a plain mayaUSDImport, in a
#: throwaway project. Each step it reaches is a JSON line in the file it is handed,
#: so a crash during the import reads as the last step before it.
_DQ_CHILD = r'''
import json, os, sys

said, folder = sys.argv[1], sys.argv[2]


def say(**state):
    with open(said, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(state) + "\n")


import maya.standalone

maya.standalone.initialize(name="python")
import maya.cmds as cmds

cmds.workspace(folder, openWorkspace=True)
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
try:
    import pythontk

    pythontk.ProcessExit.hard_exit(0)
except Exception:
    os._exit(0)
'''


@DQ_SKIN_READ.detects
def _dq_skin_still_unreadable() -> bool:
    """Whether a STOCK import still crashes on a dual-quaternion skin with authored
    normals, or brings it in without its method or without those normals.

    The crash takes its process with it, so the read runs in a mayapy of its own
    (the one beside this Maya), never this session: launched here, headless, in a
    throwaway project, with no crash dialog and no recovery save.

    Raises:
        FileNotFoundError: No mayapy is found beside this Maya.
        RuntimeError: The mayapy ended before the import, or did not end in time,
            so the probe can say nothing.
    """
    mayapy = ptk.AppLauncher.companion_python()
    if not mayapy or not os.path.isfile(mayapy):
        raise FileNotFoundError(f"{DQ_SKIN_READ.name}: no mayapy beside {sys.executable}")
    env = dict(
        os.environ,
        MAYA_DISABLE_CER="1",
        MAYA_DEBUG_NO_SAVE_ON_CRASH="1",
        MAYA_SKIP_USERSETUP_PY="1",
    )
    if sys.platform == "win32":
        env.pop("QT_QPA_PLATFORM", None)  # Autodesk's licensing helpers read it
    with ptk.TempArtifacts.scoped("mtk_usd_dq_probe") as store:
        folder = store.dir_path()
        script = os.path.join(folder, "dq_skin_read.py")
        said = os.path.join(folder, "steps.jsonl")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write(_DQ_CHILD)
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
            raise RuntimeError(f"{DQ_SKIN_READ.name}: the probe's mayapy did not end in 600 s") from error
        steps = {}
        if os.path.isfile(said):
            with open(said, encoding="utf-8") as handle:
                for line in handle:
                    state = json.loads(line)
                    steps[state.pop("step")] = state
    if "imported" in steps:
        read = steps["imported"]
        return read.get("method") != 1 or not read.get("normals")
    if "import" in steps:
        return True  # it died reading the file
    raise RuntimeError(
        f"{DQ_SKIN_READ.name}: the probe's mayapy ended before the import "
        f"(exit {run.returncode}): {(run.stderr or run.stdout).strip()[-600:]}"
    )
