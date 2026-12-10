# !/usr/bin/python
# coding=utf-8
"""Skinning utilities: binding, batch weight I/O, transfer, procedural weights.

Influence-index contract
------------------------
All weight arrays in this module are ordered by **physical influence index** —
the position in ``MFnSkinCluster.influenceObjects()`` — which is also what the
API 2.0 ``getWeights``/``setWeights`` consume. Never use
``indexForInfluenceObject()`` (that returns the *logical* ``matrix[]`` plug
index, which diverges from physical order once an influence has been removed)
and never assume ``cmds.skinCluster -q -influence`` order.
``SkinUtils.get_influences()`` is the single source of truth for ordering.

Weight data shapes
------------------
- Dense: ``(weights, influences)`` — flat component-major floats,
  ``weights[v * len(influences) + i]``.
- Sparse: ``{component_index: {influence_name: weight}}``.

A *component* is a mesh vertex or a NURBS curve CV: this module skins both
(the tube rig binds its mesh AND the IK curve that drives it), and
``SkinUtils._component_spec`` resolves the matching ``.vtx[]`` / ``.cv[]``
selector. The ``vertices=`` parameter names component indices either way —
it predates curve support and keeps its name for compatibility.
"""

import os
import bisect
from contextlib import contextmanager
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
    import maya.api.OpenMayaAnim as oma
except ImportError:
    pass

import pythontk as ptk

# From this package:
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.nurbs_utils._nurbs_utils import NurbsUtils

# DCC-agnostic (name/callable -> f(t) falloff curve); lives upstream so the
# blendertk mirror of this module shares one implementation.
resolve_falloff_profile = ptk.MathUtils.resolve_falloff_profile


class CurveWeights(ptk.HelpMixin):
    """Analytic, ring-uniform skin weights for a joint chain along a curve.

    Stations every weighted component along the curve's arc length, then
    evaluates a clamped B-spline basis over the joints' own arc-length
    stations (cubic by default — C2-continuous weights spanning up to
    ``degree + 1`` joints, so bends and twists spread smoothly across
    neighboring joints instead of hinging at each station). Components
    sharing an arc-length station receive identical weights, so twist
    pinching (candy-wrapper) cannot arise within a cross-section.
    Components before/after the end joint stations (tube caps) weight fully
    to the end joints.

    **Ring uniformity is only exact when the caller says what a ring is.**
    Left to per-component projection it holds on a straight run and skews on
    a bend — the inside of a cross-section projects short of the outside,
    measured at 9-18% weight spread within one ring on tight bends — because
    projection answers "nearest point on the axis", not "which cross-section
    is this". Pass ``rings=`` (the tube rig passes
    ``TubePath.get_vertex_rings``) to station each cross-section once, from
    its centroid, and the guarantee becomes structural.

    Works on any deformable geometry the tube rig binds: a MESH weights its
    vertices, a NURBS CURVE its CVs — and when that curve is the axis curve
    itself, its CVs station exactly by Greville abscissa. The IK logic curve
    is skinned through this same path, so the curve driving the rig and the
    mesh riding it share one weight model.
    """

    @staticmethod
    def _temp_curve_from_centerline(centerline: Sequence) -> str:
        """Build a temp curve through *centerline* edit points (deg 3, or 1 if < 4 pts)."""
        points = [(float(p[0]), float(p[1]), float(p[2])) for p in centerline]
        degree = 3 if len(points) >= 4 else 1
        return cmds.curve(ep=points, d=degree)

    @staticmethod
    def _geometry_dag(geometry) -> "om.MDagPath":
        """DAG path of *geometry*'s deformable shape (mesh or NURBS curve):
        the shape itself, or a transform's first VISIBLE one.

        Never the transform's own path: ``MDagPath.hasFn(kMesh)`` answers True
        for a mesh's transform, and a function set on that path can resolve to
        its intermediate orig shape instead of the deformed one.
        """
        sel = om.MSelectionList()
        sel.add(str(geometry))
        dag = sel.getDagPath(0)
        if dag.node().hasFn(om.MFn.kShape):
            return dag
        for i in range(dag.childCount()):
            child = dag.child(i)
            if (
                child.hasFn(om.MFn.kMesh) or child.hasFn(om.MFn.kNurbsCurve)
            ) and not om.MFnDagNode(child).isIntermediateObject:
                shape = om.MDagPath(dag)
                shape.push(child)
                return shape
        dag.extendToShape()  # raises: no deformable shape
        return dag

    @classmethod
    def _mesh_points(cls, mesh) -> "om.MPointArray":
        """World-space vertex positions via one MFnMesh.getPoints call."""
        return om.MFnMesh(cls._geometry_dag(mesh)).getPoints(om.MSpace.kWorld)

    @classmethod
    def _component_arc_lengths(
        cls, geometry, curve, rings: Optional[Sequence[Sequence[int]]] = None
    ) -> List[float]:
        """Arc length along *curve* for every weightable component of *geometry*.

        Meshes weight their vertices, NURBS curves their CVs. When *geometry*
        IS the axis curve (the tube rig skinning its own IK curve to driver
        joints), stations come from the Greville abscissae — exact, and free
        of the projection ambiguity a curve that doubles back would create.
        """
        dag = cls._geometry_dag(geometry)
        if dag.hasFn(om.MFn.kNurbsCurve):
            if dag.fullPathName() == cls._geometry_dag(curve).fullPathName():
                return NurbsUtils.get_greville_arc_lengths(curve)
            points = om.MFnNurbsCurve(dag).cvPositions(om.MSpace.kWorld)
        else:
            points = om.MFnMesh(dag).getPoints(om.MSpace.kWorld)
        if not rings:
            return NurbsUtils.get_arc_lengths(curve, points)
        return cls._ring_arc_lengths(curve, points, rings)

    @staticmethod
    def _ring_arc_lengths(curve, points, rings: Sequence[Sequence[int]]) -> List[float]:
        """Per-point arc lengths with each ring's members sharing ONE station.

        A ring's station is projected from its CENTROID, which sits ON the
        tube axis. Projecting the ring's own surface points instead skews
        them along the axis wherever the tube bends: the inside of the bend
        lands short of the outside, so one cross-section spreads across
        several stations and shears under pose (measured 9-18% weight spread
        within a ring at bend radius 2.4x to 1.1x the tube radius). The
        centroid has no inside or outside, so it cannot skew. Points
        belonging to no ring keep their own projection, so partial ring
        coverage degrades gracefully.

        Note:
            The skew is NOT a nearest-leg mix-up on tubes that double back:
            a vertex sits ``r`` from its own axis and ``D - r`` from the
            other, so an opposing leg can only win when ``D < 2r`` — by
            which point the walls already interpenetrate. Measured on a
            U-bend built to that edge: 0 of 41 rings split.
        """
        lengths: List[Optional[float]] = [None] * len(points)
        centroids, members = [], []
        for ring in rings:
            ids = [v for v in ring if 0 <= v < len(points)]
            if not ids:
                continue
            accum = om.MVector(0.0, 0.0, 0.0)
            for v in ids:
                accum += om.MVector(points[v])
            centroids.append(om.MPoint(accum / len(ids)))
            members.append(ids)
        if centroids:
            for ids, s in zip(members, NurbsUtils.get_arc_lengths(curve, centroids)):
                for v in ids:
                    lengths[v] = s
        loose = [v for v, s in enumerate(lengths) if s is None]
        if loose:
            loose_s = NurbsUtils.get_arc_lengths(curve, [points[v] for v in loose])
            for v, s in zip(loose, loose_s):
                lengths[v] = s
        return lengths

    @classmethod
    def _weights_for_arclengths(
        cls,
        component_s: Sequence[float],
        stations: Sequence[float],
        degree: int,
        profile_fn: Callable[[float], float],
    ) -> List[float]:
        """Flat component-major weights for components at arc lengths
        *component_s*, over the joint *stations*.

        Geometry-agnostic — the single weight evaluator behind both the mesh
        bind and the IK-curve bind.
        """
        n_inf = len(stations)
        s_first, s_last = stations[0], stations[-1]
        knots = (
            ptk.MathUtils.bspline_clamped_knots(stations, degree)
            if degree > 1
            else None
        )
        weights = [0.0] * (len(component_s) * n_inf)
        for v, s in enumerate(component_s):
            base = v * n_inf
            if s <= s_first:  # start cap
                weights[base] = 1.0
            elif s >= s_last:  # end cap
                weights[base + n_inf - 1] = 1.0
            elif knots is None:  # degree 1: pairwise blend, shaped by *profile*
                i = min(bisect.bisect_right(stations, s) - 1, n_inf - 2)
                t = (s - stations[i]) / (stations[i + 1] - stations[i])
                w = min(max(float(profile_fn(t)), 0.0), 1.0)
                # Both terms derive from the same float: rows sum to exactly 1.
                weights[base + i] = 1.0 - w
                weights[base + i + 1] = w
            else:
                span = min(max(bisect.bisect_right(knots, s) - 1, degree), n_inf - 1)
                basis = ptk.MathUtils.bspline_basis(knots, span, degree, s)
                total = sum(basis)  # 1.0 to machine precision; pin it exactly
                for r, w in enumerate(basis):
                    weights[base + span - degree + r] = w / total
        return weights

    @staticmethod
    def effective_degree(degree: int, num_joints: int) -> int:
        """The basis degree actually solvable: *degree* clamped to [1, num_joints - 1]."""
        return max(1, min(int(degree), num_joints - 1))

    @classmethod
    def joint_stations(cls, joints: List[str], curve) -> List[float]:
        """Arc length of each joint's closest curve point, in input order.

        Raises:
            ValueError: If the stations are not strictly increasing along the
                curve (joints out of order, or two joints projecting to the
                same point).
        """
        positions = [cmds.xform(str(j), q=True, ws=True, t=True) for j in joints]
        stations = NurbsUtils.get_arc_lengths(curve, positions)
        for a, b, ja, jb in zip(stations, stations[1:], joints, joints[1:]):
            if b - a <= 1e-6:
                raise ValueError(
                    f"Joint stations are not strictly increasing along the curve: "
                    f"{ja} ({a:.6f}) -> {jb} ({b:.6f}). Joints must be ordered "
                    "start-to-end along the curve and may not overlap."
                )
        return stations

    @classmethod
    def solve(
        cls,
        geometry,
        joints: List[str],
        curve: Optional[str] = None,
        centerline: Optional[Sequence] = None,
        profile: Union[str, Callable] = "smoothstep",
        degree: int = 3,
        rings: Optional[Sequence[Sequence[int]]] = None,
    ) -> Tuple[List[float], List[str]]:
        """Compute per-component weights from arc-length stations along a curve.

        Parameters:
            geometry (str/obj): The mesh or NURBS curve (transform or shape)
                to weight. Meshes weight their vertices, curves their CVs;
                passing the axis *curve* itself stations the CVs exactly (see
                ``_component_arc_lengths``).
            joints (List[str]): Joint chain ordered start-to-end along the tube.
            curve (str): A NURBS curve following the tube centerline. Mutually
                exclusive with *centerline*.
            centerline (List): Ordered centerline points (MPoint or xyz). A temp
                curve is built through them and deleted afterwards.
            profile (str/callable): Blend profile between bracketing joints
                (see resolve_falloff_profile). Only applies at degree 1;
                higher degrees define the blend by the basis itself.
            degree (int): Smoothness of the weight field, clamped to
                ``len(joints) - 1``. 1 = pairwise blend between the two
                bracketing joints (each ring at a joint station rigidly
                follows that joint — visible hinge creases on tight bends).
                2/3 = clamped B-spline basis over the stations (C1/C2
                continuous, up to ``degree + 1`` influences) — deformation
                spreads smoothly across neighboring joints, matching how a
                spline curve deforms. Default 3 (cubic).
            rings (list): Optional groups of component indices sharing a
                cross-section. Each group takes ONE station, projected from
                the group's centroid, which makes ring uniformity exact
                instead of dependent on every vertex projecting to its own
                span (see ``_ring_arc_lengths``). Ungrouped components keep
                their own projection.

        Returns:
            (tuple) (weights, influences): flat component-major weights over
                the *joints* input order — ready for SkinUtils.set_weights.
                Guarantees: each row sums to 1.0; at most ``degree + 1``
                non-zero influences per component; cap components clamp to
                the end joints.
        """
        if (curve is None) == (centerline is None):
            raise ValueError("Provide exactly one of 'curve' or 'centerline'.")
        joints = [str(j) for j in joints]
        if len(joints) < 2:
            raise ValueError("At least 2 joints are required.")
        profile_fn = resolve_falloff_profile(profile)
        degree = cls.effective_degree(degree, len(joints))

        temp_curve = None
        try:
            if centerline is not None:
                curve = temp_curve = cls._temp_curve_from_centerline(centerline)
            curve = str(curve)
            stations = cls.joint_stations(joints, curve)
            component_s = cls._component_arc_lengths(geometry, curve, rings)
        finally:
            if temp_curve and cmds.objExists(temp_curve):
                cmds.delete(temp_curve)

        weights = cls._weights_for_arclengths(component_s, stations, degree, profile_fn)
        return weights, joints


class _BindPoses:
    """dagPose bookkeeping around ``cmds.skinCluster``: package-internal,
    shared by ``SkinUtils.bind`` and ``RigUtils.rebind_skin_clusters``.

    A skinCluster deforms from its ``bindPreMatrix``; its dagPose
    (``bindPose`` plug) records the same bind for Go to Bind Pose and the FBX
    exporter, which writes one BindPose per cluster from it. The two must
    agree, cluster by cluster.
    """

    @staticmethod
    def of(skin_cluster) -> Optional[str]:
        """The dagPose *skin_cluster* records its bind in, or None."""
        poses = cmds.listConnections(
            f"{skin_cluster}.bindPose", source=True, destination=False
        )
        return poses[0] if poses else None

    @staticmethod
    @contextmanager
    def kept(joints, also: Sequence[str] = ()):
        """Around a ``cmds.skinCluster`` on *joints*: keep every bind pose
        another skin uses on them (and the poses in *also*) exactly as it
        is, and let the new cluster record its own at the pose it binds at.

        Left alone, Maya decides from the joints' LOCAL transforms whether
        they still stand at an existing bind pose; when they do, it deletes
        that pose and hands every cluster on it one new pose. At rest that
        loses only the old pose's node and name (a named bind then renames
        the OTHER skin's pose), but once an ANCESTOR has moved the skeleton
        (a rig riding its module) the shared pose keeps the old joint world
        matrices beside the ancestor's new one: the new cluster's pose
        disagrees with its bindPreMatrix (58.7 units on a production plug
        rig) and Go to Bind Pose no longer returns the old skin to its bind.

        The kept poses are hidden from the bind (``dagPose.bindPose`` off),
        so Maya records a fresh pose, as it already does for joints posed
        away from the old one. It also rewrites each joint's ``bindPose``
        matrix, which feeds the kept poses' ``worldMatrix`` entries live:
        the new pose's entries are frozen at what it recorded, then the
        joints' values are put back -- the layout Maya builds itself for a
        second bind pose on a skeleton.

        Parameters:
            joints (list): The influences the bind is about to use.
            also (list): Poses to keep although no skin reads them now (a
                rebind's own pose, between deleting its cluster and making
                the new one).
        """

        def _plug(plug):
            node, attr = plug.split(".", 1)
            return f"{(cmds.ls(node, long=True) or [node])[0]}.{attr}"

        def _feeds(pose):
            links = (
                cmds.listConnections(
                    f"{pose}.worldMatrix",
                    connections=True,
                    plugs=True,
                    source=True,
                    destination=False,
                )
                or []
            )
            return list(zip(links[::2], links[1::2]))

        kept = {pose for pose in also if pose and cmds.objExists(pose)}
        for joint in joints:
            for pose in cmds.dagPose(joint, query=True, bindPose=True) or []:
                if cmds.listConnections(
                    f"{pose}.message", type="skinCluster", source=False
                ):
                    kept.add(pose)
        if not kept:
            yield
            return
        bind_matrices = {
            _plug(src): cmds.getAttr(src) for pose in kept for _, src in _feeds(pose)
        }
        before = set(cmds.ls(type="dagPose"))
        for pose in kept:
            cmds.setAttr(f"{pose}.bindPose", False)
        try:
            yield
        finally:
            for pose in kept:
                if cmds.objExists(pose):
                    cmds.setAttr(f"{pose}.bindPose", True)
            for pose in set(cmds.ls(type="dagPose")) - before:
                for dst, src in _feeds(pose):
                    if _plug(src) in bind_matrices:
                        recorded = cmds.getAttr(dst)
                        cmds.disconnectAttr(src, dst)
                        cmds.setAttr(dst, recorded, type="matrix")
            for plug, matrix in bind_matrices.items():
                cmds.setAttr(plug, matrix, type="matrix")

    @classmethod
    def reattach(cls, skin_cluster, pose: Optional[str]) -> None:
        """Make *pose* the dagPose *skin_cluster* records its bind in (None:
        none); the pose it holds now is deleted unless another cluster reads
        it.

        For a cluster whose ``bindPreMatrix`` was written back from an older
        bind (a rebind): ``cmds.skinCluster`` recorded the CURRENT pose, the
        older bind's own pose is the one that agrees.
        """
        fresh = cls.of(skin_cluster)
        if fresh == pose:
            return
        if fresh:
            cmds.disconnectAttr(f"{fresh}.message", f"{skin_cluster}.bindPose")
            if not cmds.listConnections(
                f"{fresh}.message", type="skinCluster", source=False
            ):
                cmds.delete(fresh)
        if pose and cmds.objExists(pose):
            cmds.connectAttr(f"{pose}.message", f"{skin_cluster}.bindPose")


class SkinUtils(ptk.HelpMixin):
    """Skinning: binding, batch weight I/O, transfer, falloffs, delta mush."""

    BIND_METHODS = {"closest": 0, "hierarchy": 1, "heatmap": 2, "geodesic": 3}
    SKINNING_METHODS = {
        "classic": 0,
        "linear": 0,
        "dqs": 1,
        "dual_quaternion": 1,
        "blended": 2,
    }
    #: The deformation settings a cluster rebuilt on the same influences
    #: carries over (``_bind_like``, ``RigUtils.rebind_skin_clusters``).
    _CLUSTER_SETTINGS = (
        "skinningMethod",
        "maxInfluences",
        "maintainMaxInfluences",
        "normalizeWeights",
        "dqsSupportNonRigid",
    )

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------

    @staticmethod
    def get_skin_cluster(mesh) -> Optional[str]:
        """Return the first skinCluster in the mesh's history, or None."""
        mesh = str(mesh)
        if not cmds.objExists(mesh):
            return None
        history = cmds.listHistory(mesh, pruneDagObjects=True) or []
        clusters = cmds.ls(history, type="skinCluster") or []
        return clusters[0] if clusters else None

    @classmethod
    def get_influences(cls, skin_cluster, long_names: bool = False) -> List[str]:
        """Influence names in PHYSICAL order (``MFnSkinCluster.influenceObjects()``).

        This order indexes every weight array in this module.
        """
        fn = cls._skin_fn(skin_cluster)
        paths = fn.influenceObjects()
        return [p.fullPathName() if long_names else p.partialPathName() for p in paths]

    @staticmethod
    def _skin_fn(skin_cluster) -> "oma.MFnSkinCluster":
        sel = om.MSelectionList()
        sel.add(str(skin_cluster))
        return oma.MFnSkinCluster(sel.getDependNode(0))

    @staticmethod
    def _resolve_geometry(skin_cluster) -> str:
        """The output geometry (shape) driven by *skin_cluster*."""
        geo = (cmds.skinCluster(str(skin_cluster), q=True, geometry=True) or [None])[0]
        if not geo:
            raise RuntimeError(f"No geometry on skinCluster: {skin_cluster}")
        return geo

    @staticmethod
    def _component_spec(dag: "om.MDagPath") -> Tuple[int, int, str]:
        """(component type, component count, cmds selector) for a skinned shape.

        Meshes deform per vertex, NURBS curves per CV — the tube rig skins
        both (its mesh AND the IK curve that drives it), and skinPercent
        needs the matching ``.vtx[]`` / ``.cv[]`` selector.
        """
        if dag.hasFn(om.MFn.kNurbsCurve):
            return om.MFn.kCurveCVComponent, om.MFnNurbsCurve(dag).numCVs, "cv"
        return om.MFn.kMeshVertComponent, om.MFnMesh(dag).numVertices, "vtx"

    @classmethod
    def _get_skin_fn(
        cls, skin_cluster, vertices: Optional[Sequence[int]] = None
    ) -> Tuple["oma.MFnSkinCluster", "om.MDagPath", "om.MObject"]:
        """Resolve (MFnSkinCluster, geo dagPath, component) for weight I/O."""
        fn = cls._skin_fn(skin_cluster)
        dag = CurveWeights._geometry_dag(cls._resolve_geometry(skin_cluster))
        comp_type, count, _ = cls._component_spec(dag)
        comp_fn = om.MFnSingleIndexedComponent()
        comp = comp_fn.create(comp_type)
        if vertices is None:
            comp_fn.setCompleteData(count)
        else:
            comp_fn.addElements(list(vertices))
        return fn, dag, comp

    @classmethod
    def _component_selector(cls, geometry) -> str:
        """``'cv'`` for a NURBS curve, ``'vtx'`` for a mesh."""
        return cls._component_spec(CurveWeights._geometry_dag(geometry))[2]

    @classmethod
    def _influence_index_map(cls, skin_cluster) -> Dict[str, int]:
        """Map full, partial, and leaf influence names -> physical index."""
        index_map: Dict[str, int] = {}
        for i, path in enumerate(cls._skin_fn(skin_cluster).influenceObjects()):
            index_map[path.fullPathName()] = i
            index_map[path.partialPathName()] = i
            index_map.setdefault(path.fullPathName().split("|")[-1], i)
        return index_map

    # ------------------------------------------------------------------
    # Binding
    # ------------------------------------------------------------------

    @classmethod
    @CoreUtils.undoable
    def bind(
        cls,
        mesh,
        joints,
        bind_method: str = "closest",
        skinning_method: str = "classic",
        max_influences: int = 4,
        dropoff_rate: float = 4.0,
        weight_distribution: float = 0.5,
        remove_unused_influences: bool = False,
        heatmap_falloff: float = 0.68,
        bind_fallback: bool = True,
        support_non_rigid: bool = True,
        name: Optional[str] = None,
    ) -> str:
        """Smooth-bind *mesh* to *joints* with the full skinCluster arg surface.

        The bind is recorded at the joints' CURRENT pose, in a dagPose of the
        cluster's own; a bind pose another skin already uses on *joints* is
        left exactly as it is (see ``_BindPoses.kept``).

        Parameters:
            mesh (str/obj): Mesh transform or shape to bind.
            joints (str/list): Influence joints.
            bind_method (str): "closest" | "hierarchy" | "heatmap" | "geodesic"
                (bindMethod 0/1/2/3). Geodesic voxel gives the best generic
                results on tube-like/overlapping geometry.
            skinning_method (str): "classic" (linear) | "dqs" (dual quaternion)
                | "blended". DQS preserves volume on bend/twist.
            max_influences (int): Maximum influences per vertex (obeyed).
            dropoff_rate (float): Weight falloff rate (closest-distance bind).
            weight_distribution (float): skinCluster weightDistribution.
            remove_unused_influences (bool): Strip zero-weight influences.
            heatmap_falloff (float): Heatmap falloff (heatmap bind only).
            bind_fallback (bool): Heatmap/geodesic can fail without a GPU/GL
                context (e.g. headless). When True, fall back to a
                closest-distance bind with a warning instead of raising.
            support_non_rigid (bool): Set ``dqsSupportNonRigid`` (default
                True). Required for any rig that scales its joints — see
                ``set_dqs_support_non_rigid``. No-op under classic skinning.
            name (str): Optional skinCluster node name.

        Returns:
            (str) The skinCluster name.

        Raises:
            ValueError: On unknown method names, invalid joints, or when the
                mesh is already bound (unbind first — see ``unbind``).
        """
        mesh = str(mesh)
        if not isinstance(joints, (list, tuple)):
            joints = [joints]
        joints = [str(j) for j in joints]
        if bind_method not in cls.BIND_METHODS:
            raise ValueError(
                f"Invalid bind_method: {bind_method!r}. Expected one of {sorted(cls.BIND_METHODS)}."
            )
        if skinning_method not in cls.SKINNING_METHODS:
            raise ValueError(
                f"Invalid skinning_method: {skinning_method!r}. Expected one of {sorted(cls.SKINNING_METHODS)}."
            )
        missing = [j for j in joints if not cmds.objExists(j)]
        if not joints or missing:
            raise ValueError(f"Invalid joints: {missing or joints}")
        existing = cls.get_skin_cluster(mesh)
        if existing:
            raise ValueError(f"{mesh} is already bound to {existing}; unbind first.")

        kwargs = dict(
            toSelectedBones=True,
            bindMethod=cls.BIND_METHODS[bind_method],
            skinMethod=cls.SKINNING_METHODS[skinning_method],
            maximumInfluences=max_influences,
            obeyMaxInfluences=True,
            dropoffRate=dropoff_rate,
            weightDistribution=weight_distribution,
            removeUnusedInfluence=remove_unused_influences,
            normalizeWeights=1,
        )
        if name:
            kwargs["name"] = name
        if bind_method == "heatmap":
            kwargs["heatmapFalloff"] = heatmap_falloff

        with _BindPoses.kept(joints):
            try:
                result = cmds.skinCluster(joints, mesh, **kwargs)
            except RuntimeError as e:
                if not (bind_fallback and bind_method in ("heatmap", "geodesic")):
                    raise
                om.MGlobal.displayWarning(
                    f"{bind_method} bind failed ({e}); falling back to closest-distance."
                )
                # A failed bind attempt may leave a partial cluster behind.
                partial = cls.get_skin_cluster(mesh)
                if partial:
                    cmds.delete(partial)
                kwargs["bindMethod"] = cls.BIND_METHODS["closest"]
                kwargs.pop("heatmapFalloff", None)
                result = cmds.skinCluster(joints, mesh, **kwargs)
        skin_cluster = result[0] if isinstance(result, (list, tuple)) else result
        if support_non_rigid:
            cls.set_dqs_support_non_rigid(skin_cluster, True)
        if name:
            cls.name_bind_pose(skin_cluster, f"{name}_pose")
        return skin_cluster

    @staticmethod
    def name_bind_pose(skin_cluster, name: str) -> Optional[str]:
        """Rename *skin_cluster*'s dagPose to *name*.

        ``cmds.skinCluster`` honors ``name`` for the cluster but always
        leaves the dagPose it creates default-named ('bindPose1') — debris
        that name-based cleanup sweeps can't attribute in multi-rig scenes.

        Returns:
            (str) The new pose name, or None when the cluster has no pose.
        """
        pose = _BindPoses.of(skin_cluster)
        return cmds.rename(pose, name) if pose else None

    @classmethod
    @CoreUtils.undoable
    def unbind(cls, mesh) -> bool:
        """Remove the mesh's skinCluster (restores the pre-bind shape).

        Returns:
            (bool) True if a skinCluster was removed.
        """
        skin_cluster = cls.get_skin_cluster(mesh)
        if not skin_cluster:
            return False
        cmds.skinCluster(skin_cluster, edit=True, unbind=True)
        return True

    # ------------------------------------------------------------------
    # Batch weight I/O
    # ------------------------------------------------------------------

    @classmethod
    def get_weights(
        cls, skin_cluster, vertices: Optional[Sequence[int]] = None
    ) -> Tuple[List[float], List[str]]:
        """Read weights in one batched API call.

        Returns:
            (tuple) (weights, influences): flat vertex-major weights and the
                influence names in physical order. With a *vertices* subset,
                rows follow the order of that sequence.
        """
        fn, dag, comp = cls._get_skin_fn(skin_cluster, vertices)
        weights, _ = fn.getWeights(dag, comp)
        return list(weights), [p.partialPathName() for p in fn.influenceObjects()]

    @classmethod
    def set_weights(
        cls,
        skin_cluster,
        weights: Sequence[float],
        influences: Optional[List[str]] = None,
        vertices: Optional[Sequence[int]] = None,
        normalize: bool = True,
        undoable: bool = False,
    ) -> List[float]:
        """Write weights in one batched call. Returns the previous weights.

        Parameters:
            skin_cluster (str): The skinCluster.
            weights (list): Flat vertex-major weights; length must equal
                n_vertices * n_influences (over *influences* order when given,
                else all influences in physical order).
            influences (List[str]): Optional influence-name subset; columns of
                *weights* follow this order. Default: all, physical order.
            vertices (List[int]): Optional vertex-index subset; rows of
                *weights* follow the order of this sequence.
            normalize (bool): Normalize after setting.
            undoable (bool): False (default) writes via a single
                MFnSkinCluster.setWeights -- fast and exact, and recorded on
                the undo queue (``UndoRecorder``), so one undo restores the
                previous weights. True routes through cmds.skinPercent per
                vertex inside an undo chunk: slower, for a caller that wants
                skinPercent's own semantics.

        Returns:
            (list) The previous weights of the affected vertices across ALL
                influences in physical order (regardless of any *influences*
                subset) — pass back through set_weights to restore.
        """
        skin_cluster = str(skin_cluster)
        all_influences = cls.get_influences(skin_cluster)
        if influences is None:
            influence_indices = list(range(len(all_influences)))
            influence_names = list(all_influences)
        else:
            index_map = cls._influence_index_map(skin_cluster)
            influence_indices, influence_names = [], []
            for inf in influences:
                key = str(inf)
                if key not in index_map:
                    key = key.split("|")[-1]
                if key not in index_map:
                    raise ValueError(f"Influence not in skinCluster: {inf}")
                influence_indices.append(index_map[key])
                influence_names.append(key)

        n_inf = len(influence_indices)
        fn, dag, comp = cls._get_skin_fn(skin_cluster, vertices)
        n_verts = om.MFnSingleIndexedComponent(comp).elementCount
        if len(weights) != n_verts * n_inf:
            raise ValueError(
                f"Weight count mismatch: got {len(weights)}, expected "
                f"{n_verts} vertices x {n_inf} influences = {n_verts * n_inf}."
            )

        if not undoable:
            from mayatk.core_utils.undo_recorder import UndoRecorder

            indices = om.MIntArray(influence_indices)
            new = om.MDoubleArray([float(w) for w in weights])
            with UndoRecorder.record() as recorder:
                if influences is None:
                    old = list(fn.setWeights(dag, comp, indices, new, normalize, True))
                else:
                    # Influence subset: setWeights' returnOldWeights covers only
                    # the subset columns, which would violate the documented
                    # all-influence restore contract. Snapshot every influence
                    # before writing.
                    old, _ = cls.get_weights(skin_cluster, vertices)
                    fn.setWeights(dag, comp, indices, new, normalize, False)
                every = om.MIntArray(list(range(len(all_influences))))
                recorder.snapshot(
                    undo=lambda: fn.setWeights(
                        dag, comp, every, om.MDoubleArray(old), False, False
                    ),
                    redo=lambda: fn.setWeights(
                        dag, comp, indices, new, normalize, False
                    ),
                )
            return old

        # Undo-safe route: per-component skinPercent inside one undo chunk.
        old_weights, _ = cls.get_weights(skin_cluster, vertices)
        geo = cls._resolve_geometry(skin_cluster)
        sel = cls._component_selector(geo)
        vertex_ids = list(vertices) if vertices is not None else list(range(n_verts))
        with CoreUtils.undo_chunk():
            for k, v in enumerate(vertex_ids):
                row = weights[k * n_inf : (k + 1) * n_inf]
                cmds.skinPercent(
                    skin_cluster,
                    f"{geo}.{sel}[{v}]",
                    transformValue=list(zip(influence_names, map(float, row))),
                    normalize=normalize,
                )
        return old_weights

    @classmethod
    def set_vertex_weights(
        cls,
        skin_cluster,
        vertex_weights: Dict[int, Dict[str, float]],
        undoable: bool = True,
    ) -> None:
        """Sparse per-vertex write with skinPercent semantics.

        Named influences receive their exact values; the remainder
        (1 - sum(specified)) redistributes across the unspecified influences
        proportionally to their current weights. Specified values summing past
        1 are renormalized to 1 (unspecified influences drop to 0), matching
        skinPercent.

        Parameters:
            vertex_weights (dict): ``{vertex_index: {influence_name: weight}}``.
            undoable (bool): True (default) applies via cmds.skinPercent
                (native semantics, undo-safe). False computes the
                redistribution in Python and writes one batched setWeights.
        """
        skin_cluster = str(skin_cluster)
        if not vertex_weights:
            return
        if undoable:
            geo = cls._resolve_geometry(skin_cluster)
            sel = cls._component_selector(geo)
            with CoreUtils.undo_chunk():
                for v, row in vertex_weights.items():
                    cmds.skinPercent(
                        skin_cluster,
                        f"{geo}.{sel}[{v}]",
                        transformValue=[(str(i), float(w)) for i, w in row.items()],
                    )
            return

        index_map = cls._influence_index_map(skin_cluster)
        vertex_ids = sorted(vertex_weights)
        flat, all_influences = cls.get_weights(skin_cluster, vertices=vertex_ids)
        n_inf = len(all_influences)
        for k, v in enumerate(vertex_ids):
            specified: Dict[int, float] = {}
            for inf, w in vertex_weights[v].items():
                key = str(inf)
                if key not in index_map:
                    key = key.split("|")[-1]
                if key not in index_map:
                    raise ValueError(f"Influence not in skinCluster: {inf}")
                specified[index_map[key]] = float(w)
            row = flat[k * n_inf : (k + 1) * n_inf]
            specified_sum = sum(specified.values())
            remaining = max(0.0, 1.0 - specified_sum)
            unspecified_sum = sum(row[i] for i in range(n_inf) if i not in specified)
            for i in range(n_inf):
                if i in specified:
                    row[i] = specified[i]
                elif unspecified_sum > 1e-9:
                    row[i] = row[i] / unspecified_sum * remaining
                else:
                    row[i] = 0.0
            # No unspecified weight to absorb the remainder, or the specified
            # values overshoot 1: rescale the specified weights to sum 1
            # (matching skinPercent's normalization).
            if specified_sum > 0 and (unspecified_sum <= 1e-9 or specified_sum > 1.0):
                scale = 1.0 / specified_sum
                for i in specified:
                    row[i] *= scale
            flat[k * n_inf : (k + 1) * n_inf] = row
        cls.set_weights(
            skin_cluster, flat, vertices=vertex_ids, normalize=False, undoable=False
        )

    # ------------------------------------------------------------------
    # Weight operations
    # ------------------------------------------------------------------

    @classmethod
    @CoreUtils.undoable
    def prune_weights(cls, skin_cluster, below: float = 0.001) -> None:
        """Zero weights below the threshold and renormalize."""
        geo = cls._resolve_geometry(skin_cluster)
        sel = cls._component_selector(geo)
        cmds.skinPercent(str(skin_cluster), f"{geo}.{sel}[*]", pruneWeights=below)

    @classmethod
    @CoreUtils.undoable
    def normalize_weights(cls, skin_cluster) -> None:
        """Normalize all weights to sum 1 per component."""
        geo = cls._resolve_geometry(skin_cluster)
        sel = cls._component_selector(geo)
        cmds.skinPercent(str(skin_cluster), f"{geo}.{sel}[*]", normalize=True)

    @classmethod
    @CoreUtils.undoable
    def set_max_influences(
        cls, skin_cluster, max_influences: int, enforce: bool = True
    ) -> None:
        """Set the influence cap; optionally re-weight existing vertices to obey it.

        Maya does not re-weight when ``.maxInfluences`` changes — with
        *enforce* True, each vertex keeps its top-N weights (renormalized) via
        one batched write.
        """
        skin_cluster = str(skin_cluster)
        cmds.setAttr(f"{skin_cluster}.maxInfluences", max_influences)
        cmds.setAttr(f"{skin_cluster}.maintainMaxInfluences", True)
        if not enforce:
            return
        flat, influences = cls.get_weights(skin_cluster)
        n_inf = len(influences)
        changed = False
        for base in range(0, len(flat), n_inf):
            row = flat[base : base + n_inf]
            ranked = sorted(range(n_inf), key=lambda i: row[i], reverse=True)
            keep = set(ranked[:max_influences])
            kept_sum = sum(row[i] for i in keep)
            if len([w for w in row if w > 1e-9]) <= max_influences or kept_sum <= 0:
                continue
            changed = True
            for i in range(n_inf):
                flat[base + i] = row[i] / kept_sum if i in keep else 0.0
        if changed:
            cls.set_weights(skin_cluster, flat, normalize=False, undoable=False)

    @classmethod
    @CoreUtils.undoable
    def set_skinning_method(
        cls, skin_cluster, method: str = "dqs", support_non_rigid: bool = True
    ) -> None:
        """Set the blend method: "classic" | "dqs" | "blended".

        *support_non_rigid* sets ``dqsSupportNonRigid`` alongside it — see
        ``set_dqs_support_non_rigid`` for why that pairing matters.
        """
        if method not in cls.SKINNING_METHODS:
            raise ValueError(
                f"Invalid skinning method: {method!r}. Expected one of {sorted(cls.SKINNING_METHODS)}."
            )
        cmds.setAttr(
            f"{str(skin_cluster)}.skinningMethod", cls.SKINNING_METHODS[method]
        )
        if support_non_rigid:
            cls.set_dqs_support_non_rigid(skin_cluster, True)

    @staticmethod
    def set_dqs_support_non_rigid(skin_cluster, enabled: bool = True) -> bool:
        """Enable ``dqsSupportNonRigid`` — required whenever DQS meets SCALE.

        A dual quaternion encodes rotation and translation only, so a scaled
        influence has no exact representation. Maya's default handling does
        not merely approximate it: measured on a stretch-enabled spline tube
        rig (joint scale 1.023 / 0.989), the mesh left its own rig axis by
        **1.5 tube radii** while the joints stayed exactly on the curve.
        With this flag the same rig reads **0.034** — on par with classic
        linear skinning (0.035), while keeping the ring-radius preservation
        under twist that DQS is chosen for (0.977 of rest vs classic's
        0.946).

        Any rig that drives joint ``scale`` — stretch, squash, volume
        preservation — needs this on. It is a no-op for classic skinning.

        Returns:
            (bool) True if the attribute existed and was set.
        """
        skin_cluster = str(skin_cluster)
        if not cmds.attributeQuery(
            "dqsSupportNonRigid", node=skin_cluster, exists=True
        ):
            return False
        cmds.setAttr(f"{skin_cluster}.dqsSupportNonRigid", bool(enabled))
        return True

    # ------------------------------------------------------------------
    # Transfer
    # ------------------------------------------------------------------

    @classmethod
    @CoreUtils.undoable
    def copy_weights(
        cls,
        source_mesh,
        target_mesh,
        surface_association: str = "closestPoint",
        influence_association: Sequence[str] = ("label", "oneToOne", "closestJoint"),
        bind_target_if_needed: bool = True,
    ) -> str:
        """Copy skin weights between meshes; binds the target first if needed.

        Returns:
            (str) The target skinCluster.
        """
        source_sc = cls.get_skin_cluster(source_mesh)
        if not source_sc:
            raise ValueError(f"No skinCluster on source mesh: {source_mesh}")
        target_sc = cls.get_skin_cluster(target_mesh)
        if not target_sc:
            if not bind_target_if_needed:
                raise ValueError(f"No skinCluster on target mesh: {target_mesh}")
            method_idx = cmds.getAttr(f"{source_sc}.skinningMethod")
            method = {0: "classic", 1: "dqs", 2: "blended"}.get(method_idx, "classic")
            target_sc = cls.bind(
                target_mesh,
                cls.get_influences(source_sc),
                skinning_method=method,
                max_influences=cmds.getAttr(f"{source_sc}.maxInfluences"),
            )
        cmds.copySkinWeights(
            sourceSkin=source_sc,
            destinationSkin=target_sc,
            noMirror=True,
            surfaceAssociation=surface_association,
            influenceAssociation=list(influence_association),
        )
        return target_sc

    @classmethod
    @CoreUtils.undoable
    def mirror_weights(
        cls,
        mesh,
        axis: str = "YZ",
        positive_to_negative: bool = True,
        surface_association: str = "closestPoint",
        influence_association: Sequence[str] = ("label", "closestJoint", "oneToOne"),
    ) -> None:
        """Mirror weights across a plane ("YZ" | "XY" | "XZ") on the same mesh."""
        skin_cluster = cls.get_skin_cluster(mesh)
        if not skin_cluster:
            raise ValueError(f"No skinCluster on mesh: {mesh}")
        cmds.copySkinWeights(
            sourceSkin=skin_cluster,
            destinationSkin=skin_cluster,
            mirrorMode=axis,
            mirrorInverse=not positive_to_negative,
            surfaceAssociation=surface_association,
            influenceAssociation=list(influence_association),
        )

    # ------------------------------------------------------------------
    # Adding geometry to a bound mesh
    # ------------------------------------------------------------------

    @classmethod
    @CoreUtils.undoable
    def add_to_skin(
        cls,
        target,
        meshes,
        combine: bool = True,
        rigid: bool = False,
        delete_sources: bool = True,
        tolerance: float = 1e-4,
        max_iterations: int = 10,
    ) -> List[str]:
        """Skin extra geometry to *target*'s skin, exactly where it sits now.

        The add-a-part workflow for a mesh that is already bound: a connector
        modeled inside a plug, a strap on a deforming hose. Each new vertex
        takes its weights from the closest point on *target*'s deformed
        surface and is then UN-POSED through the skin, so it lands under the
        cluster's existing bind pose: the rig may stand at any pose (bind
        pose not required), and the result shows the geometry where it was
        modeled. *target*'s own weights, influences and bind pose are kept.

        Parameters:
            target (str/obj): The skinned mesh (transform or shape).
            meshes (str/obj/list): Mesh(es) to add, modeled in place at the
                rig's CURRENT pose.
            combine (bool): True merges them into *target* (one mesh, one
                skinCluster; UVs, normals and per-face materials kept). False
                binds each as its own mesh to *target*'s influences, sharing
                its bind pose (one dagPose for the exporter).
            rigid (bool): True gives every vertex of a source mesh the SAME
                weights (the mean of its samples), so it rides as a solid
                insert; False samples per vertex, so it bends with the surface.
            delete_sources (bool): combine only: delete the source meshes.
            tolerance (float): Un-pose convergence, world units.
            max_iterations (int): Un-pose refinement cap.

        Returns:
            (list) combine: ``[target]``; otherwise the newly bound meshes.

        Raises:
            ValueError: *target* is not skinned, a source is not a mesh (or is
                *target*), or (combine) another deformer sits between the
                skinCluster and *target*'s original shape.
        """
        target = cls._mesh_transform(target)
        skin_cluster = cls.get_skin_cluster(target) if target else None
        if not skin_cluster:
            raise ValueError(f"Not a skinned mesh: {target}")
        if not isinstance(meshes, (list, tuple, set)):
            meshes = [meshes]
        sources = []
        for mesh in meshes:
            transform = cls._mesh_transform(mesh)
            if not transform:
                raise ValueError(f"Not a mesh: {mesh}")
            if transform == target:
                raise ValueError(f"Cannot add {target} to its own skin.")
            if transform not in sources:
                sources.append(transform)
        if not sources:
            return [target] if combine else []

        max_influences = 0
        if cmds.getAttr(f"{skin_cluster}.maintainMaxInfluences"):
            max_influences = cmds.getAttr(f"{skin_cluster}.maxInfluences")
        samples = []
        for source in sources:
            points = cls._world_points(source)
            rows = cls._sample_surface_weights(skin_cluster, points, max_influences)
            if rigid:
                mean = [sum(col) / len(rows) for col in zip(*rows)]
                rows = [cls._limit_row(mean, max_influences)] * len(rows)
            samples.append((source, points, rows))

        if combine:
            cls._combine_into_skin(
                target, skin_cluster, samples, tolerance, max_iterations
            )
            if delete_sources:
                for source, _, _ in samples:
                    # A transform that parents other nodes keeps them: only
                    # its geometry was merged.
                    shapes = cmds.listRelatives(source, shapes=True, fullPath=True)
                    children = cmds.listRelatives(source, children=True, fullPath=True)
                    cmds.delete(
                        shapes if set(children or []) - set(shapes or []) else source
                    )
            return [target]
        return [
            cls._bind_like(
                skin_cluster, source, points, rows, tolerance, max_iterations
            )
            for source, points, rows in samples
        ]

    @staticmethod
    def _mesh_transform(node) -> Optional[str]:
        """Long name of the mesh transform for *node* (transform or shape)."""
        node = str(node)
        if not cmds.objExists(node):
            return None
        if cmds.nodeType(node) == "mesh":
            node = cmds.listRelatives(node, parent=True, fullPath=True)[0]
        shapes = cmds.listRelatives(
            node, shapes=True, noIntermediate=True, fullPath=True
        )
        if not cmds.ls(shapes or [], type="mesh"):
            return None
        return cmds.ls(node, long=True)[0]

    @staticmethod
    def _world_points(mesh) -> List["om.MPoint"]:
        """The visible (deformed) shape's points in world space.

        Copied point by point: ``list(MPointArray)`` holds references into
        the array's memory, which dangle once the array is collected.
        """
        dag = CurveWeights._geometry_dag(mesh)
        points = om.MFnMesh(dag).getPoints(om.MSpace.kWorld)
        return [om.MPoint(p) for p in points]

    @staticmethod
    def _limit_row(row: Sequence[float], max_influences: int) -> List[float]:
        """Keep the *max_influences* largest weights (0 = all); sum to 1."""
        row = list(row)
        if max_influences and sum(1 for w in row if w > 0) > max_influences:
            ranked = sorted(range(len(row)), key=lambda i: -row[i])
            keep = set(ranked[:max_influences])
            row = [w if i in keep else 0.0 for i, w in enumerate(row)]
        total = sum(row)
        return [w / total for w in row] if total > 0 else row

    @classmethod
    def _sample_surface_weights(
        cls, skin_cluster, world_points, max_influences: int = 0
    ) -> List[List[float]]:
        """Weight rows (physical influence order) interpolated at the closest
        points of *skin_cluster*'s deformed surface to *world_points*."""
        dag = CurveWeights._geometry_dag(cls._resolve_geometry(skin_cluster))
        fn_mesh = om.MFnMesh(dag)
        to_local = dag.inclusiveMatrixInverse()
        flat, influences = cls.get_weights(skin_cluster)
        n_inf = len(influences)
        intersector = om.MMeshIntersector()
        intersector.create(dag.node(), om.MMatrix())
        rows = []
        for point in world_points:
            hit = intersector.getClosestPoint(om.MPoint(point) * to_local)
            tri = fn_mesh.getPolygonTriangleVertices(hit.face, hit.triangle)
            corners = [fn_mesh.getPoint(v, om.MSpace.kObject) for v in tri]
            row = [0.0] * n_inf
            for v, b in zip(tri, cls._barycentric(hit.point, corners)):
                for i, w in enumerate(flat[v * n_inf : (v + 1) * n_inf]):
                    row[i] += b * w
            rows.append(cls._limit_row(row, max_influences))
        return rows

    @staticmethod
    def _barycentric(point, corners) -> Tuple[float, float, float]:
        """Clamped barycentric coordinates of *point* in triangle *corners*."""
        a, b, c = (om.MVector(p) for p in corners)
        p = om.MVector(point)
        v0, v1, v2 = b - a, c - a, p - a
        d00, d01, d11 = v0 * v0, v0 * v1, v1 * v1
        d20, d21 = v2 * v0, v2 * v1
        denom = d00 * d11 - d01 * d01
        if abs(denom) < 1e-12:  # degenerate triangle: its first corner
            return 1.0, 0.0, 0.0
        v = (d11 * d20 - d01 * d21) / denom
        w = (d00 * d21 - d01 * d20) / denom
        coords = [max(0.0, 1.0 - v - w), max(0.0, v), max(0.0, w)]
        total = sum(coords) or 1.0
        return tuple(c / total for c in coords)

    @classmethod
    def _skin_orig_shape(cls, skin_cluster, exclusive: bool = False) -> str:
        """The intermediate shape holding *skin_cluster*'s bind-space input
        (``originalGeometry[0]``).

        Parameters:
            exclusive (bool): Also require the skin to be the shape's ONLY
                deformer: fed straight from it and feeding the output shape.

        Raises:
            ValueError: No original mesh shape, or *exclusive* and another
                node sits between it, the cluster and the output.
        """
        sources = cmds.listConnections(
            f"{skin_cluster}.originalGeometry[0]",
            source=True,
            destination=False,
            shapes=True,
        )
        orig = cmds.ls(sources or [], type="mesh", long=True)
        if not orig:
            raise ValueError(f"{skin_cluster} has no original mesh shape.")
        if exclusive:
            fed = cmds.ls(
                cmds.listConnections(
                    f"{skin_cluster}.input[0].inputGeometry",
                    source=True,
                    destination=False,
                    shapes=True,
                )
                or [],
                long=True,
            )
            output = cls._resolve_geometry(skin_cluster)
            feeds = cmds.listConnections(
                f"{output}.inMesh", source=True, destination=False
            )
            if fed != orig or feeds != [skin_cluster]:
                raise ValueError(
                    f"{skin_cluster} is not the only deformer on {output}; "
                    "use combine=False."
                )
        return orig[0]

    @classmethod
    def _combine_into_skin(
        cls, target, skin_cluster, samples, tolerance, max_iterations
    ) -> None:
        """Append *samples*' geometry to *skin_cluster*'s original shape."""
        from mayatk.mat_utils._mat_utils import MatUtils

        orig = cls._skin_orig_shape(skin_cluster, exclusive=True)
        output = cls._resolve_geometry(skin_cluster)
        assignments = MatUtils.get_shading_assignments(target)
        face_offset = cmds.polyEvaluate(output, face=True)
        merged: Dict[str, List[int]] = {
            sg: list(range(face_offset)) if faces is None else list(faces)
            for sg, faces in assignments.items()
        }
        for source, _, _ in samples:
            n_faces = cmds.polyEvaluate(source, face=True)
            for sg, faces in MatUtils.get_shading_assignments(source).items():
                faces = range(n_faces) if faces is None else faces
                merged.setdefault(sg, []).extend(face_offset + f for f in faces)
            face_offset += n_faces

        # Merge in object space, every piece under an identity transform; the
        # sources' points are placeholders the solve below overwrites with
        # their bind-space positions. The merged mesh REPLACES the orig's input, so its
        # old modeling history (which would re-apply its edits to the new
        # topology) is cut off and swept once the swap is done.
        feeds = cmds.listConnections(f"{orig}.inMesh", source=True, destination=False)
        history = cmds.listHistory(feeds[0]) if feeds else []
        base_count = om.MFnMesh(CurveWeights._geometry_dag(orig)).numVertices
        out_count = om.MFnMesh(CurveWeights._geometry_dag(output)).numVertices
        if base_count != out_count:
            raise ValueError(
                f"{orig} ({base_count} vertices) does not match {output} "
                f"({out_count}); the bind's input topology is out of sync."
            )
        pieces = [cls._copy_mesh(orig)]
        new_points, new_rows = [], []
        for source, points, rows in samples:
            pieces.append(cls._copy_mesh(source))
            new_points.extend(points)
            new_rows.extend(rows)
        united = cmds.polyUnite(pieces, constructionHistory=False, mergeUVSets=1)[0]
        leftovers = [piece for piece in pieces if cmds.objExists(piece)]
        if leftovers:
            cmds.delete(leftovers)
        united_shape = cmds.listRelatives(united, shapes=True, fullPath=True)[0]
        cmds.connectAttr(f"{united_shape}.outMesh", f"{orig}.inMesh", force=True)
        cmds.dgeval(f"{orig}.outMesh")
        cmds.disconnectAttr(f"{united_shape}.outMesh", f"{orig}.inMesh")
        cmds.delete(united)
        stale = [node for node in history if cls._is_orphaned_history(node)]
        if stale:
            cmds.delete(stale)

        vertex_ids = list(range(base_count, base_count + len(new_points)))
        cls.set_weights(
            skin_cluster,
            [w for row in new_rows for w in row],
            vertices=vertex_ids,
            normalize=False,
        )
        cls._solve_bind_points(
            skin_cluster, vertex_ids, new_points, new_rows, tolerance, max_iterations
        )
        if len(merged) > 1 or set(merged) != set(assignments):
            MatUtils.apply_shading_assignments(target, merged)

    @staticmethod
    def _is_orphaned_history(node) -> bool:
        """True when *node* is mesh construction history (a poly node or an
        intermediate mesh shape) that no longer feeds any visible shape.

        The type gate matters: ``listHistory`` also walks non-geometry inputs
        (a poly node's ``manipMatrix`` reaches the shape's world matrix, and
        from there the rig and its animation), none of which is ever swept.
        """
        if not cmds.objExists(node):
            return False
        if cmds.nodeType(node) == "mesh":
            if not cmds.getAttr(f"{node}.intermediateObject"):
                return False
        elif "polyBase" not in (cmds.nodeType(node, inherited=True) or []):
            return False
        future = cmds.listHistory(node, future=True) or []
        return not any(
            not cmds.getAttr(f"{shape}.intermediateObject")
            for shape in cmds.ls(future, shapes=True)
        )

    @staticmethod
    def _copy_mesh(mesh) -> str:
        """*mesh*'s geometry copied under a new identity transform."""
        dag = CurveWeights._geometry_dag(mesh)
        transform = cmds.ls(
            cmds.createNode("transform", name="addToSkin_tmp"), long=True
        )[0]
        parent = om.MSelectionList().add(transform).getDependNode(0)
        om.MFnMesh().copy(dag.node(), parent)
        return transform

    @classmethod
    def _unpose_inverses(cls, skin_cluster, rows) -> List["om.MMatrix"]:
        """Per weight row, the inverse of the LINEAR skin transform
        ``world = p * G * sum(w * BPM * M) * G^-1 * W_out`` (bind -> world)."""
        fn = cls._skin_fn(skin_cluster)
        skin = []
        for path in fn.influenceObjects():
            # Logical index: the bindPreMatrix[] / matrix[] plug slot.
            i = fn.indexForInfluenceObject(path)
            bind = om.MMatrix(cmds.getAttr(f"{skin_cluster}.bindPreMatrix[{i}]"))
            pose = om.MMatrix(cmds.getAttr(f"{skin_cluster}.matrix[{i}]"))
            skin.append(bind * pose)
        geom = om.MMatrix(cmds.getAttr(f"{skin_cluster}.geomMatrix"))
        out_dag = CurveWeights._geometry_dag(cls._resolve_geometry(skin_cluster))
        to_world = geom.inverse() * out_dag.inclusiveMatrix()
        inverses = []
        for row in rows:
            blend = om.MMatrix([0.0] * 16)
            for w, m in zip(row, skin):
                if w:
                    blend += m * w
            inverses.append((geom * blend * to_world).inverse())
        return inverses

    @classmethod
    def _solve_bind_points(
        cls, skin_cluster, vertex_ids, world_points, rows, tolerance, max_iterations
    ) -> float:
        """Move *vertex_ids* of the cluster's original shape until the skinned
        output lands on *world_points*; exact under any skinning method.

        Starts from the linear inverse and corrects by the measured residual
        (the real deformer evaluates each pass), so dual-quaternion and
        blended skins converge too.

        Returns:
            (float) The final max world-space error.
        """
        from mayatk.core_utils.undo_recorder import UndoRecorder

        orig = cls._skin_orig_shape(skin_cluster)
        orig_fn = om.MFnMesh(CurveWeights._geometry_dag(orig))
        output = cls._resolve_geometry(skin_cluster)
        out_fn = om.MFnMesh(CurveWeights._geometry_dag(output))
        inverses = cls._unpose_inverses(skin_cluster, rows)
        before = orig_fn.getPoints(om.MSpace.kObject)
        points = om.MPointArray(before)
        for v, p, inv in zip(vertex_ids, world_points, inverses):
            points[v] = om.MPoint(p) * inv
        error = float("inf")
        with UndoRecorder.record() as recorder:
            for _ in range(max(1, max_iterations)):
                orig_fn.setPoints(points, om.MSpace.kObject)
                current = out_fn.getPoints(om.MSpace.kWorld)
                error = 0.0
                for v, p, inv in zip(vertex_ids, world_points, inverses):
                    delta = om.MPoint(p) - current[v]
                    error = max(error, delta.length())
                    points[v] += delta * inv
                if error <= tolerance:
                    break
            final = orig_fn.getPoints(om.MSpace.kObject)
            recorder.snapshot(
                undo=lambda: orig_fn.setPoints(before, om.MSpace.kObject),
                redo=lambda: orig_fn.setPoints(final, om.MSpace.kObject),
            )
        if error > tolerance:
            om.MGlobal.displayWarning(
                f"add_to_skin: {skin_cluster} un-pose stopped {error:.4g} from "
                "the modeled position (raise max_iterations)."
            )
        return error

    @classmethod
    def _bind_like(
        cls, skin_cluster, source, world_points, rows, tolerance, max_iterations
    ) -> str:
        """Bind *source* to *skin_cluster*'s influences under ITS bind pose."""
        from mayatk.xform_utils.matrices import Matrices

        if cls.get_skin_cluster(source):
            cls.unbind(source)
        cmds.delete(source, constructionHistory=True)
        # The skin alone must carry it: a transform that also follows an
        # animated parent would move twice.
        if cmds.listRelatives(source, parent=True):
            Matrices.pin_world_matrix(source)
        # Wired by hand, not ``cmds.skinCluster`` (``bind``): that records the
        # bind at the joints' CURRENT pose, while this part joins the
        # existing skin's bind -- same bindPreMatrix per influence, same
        # dagPose -- so it is un-posed into that bind's space below.
        new_cluster = cmds.deformer(
            source,
            type="skinCluster",
            name=f"{CoreUtils.leaf_name(source)}_skinCluster",
        )[0]
        src_fn = cls._skin_fn(skin_cluster)
        for slot, path in enumerate(src_fn.influenceObjects()):
            joint = path.fullPathName()
            i = src_fn.indexForInfluenceObject(path)
            cmds.connectAttr(f"{joint}.worldMatrix[0]", f"{new_cluster}.matrix[{slot}]")
            cmds.setAttr(
                f"{new_cluster}.bindPreMatrix[{slot}]",
                cmds.getAttr(f"{skin_cluster}.bindPreMatrix[{i}]"),
                type="matrix",
            )
            for src_attr, dst_attr in (
                ("lockInfluenceWeights", "lockWeights"),
                ("objectColorRGB", "influenceColor"),
            ):
                if cmds.attributeQuery(src_attr, node=joint, exists=True):
                    cmds.connectAttr(
                        f"{joint}.{src_attr}", f"{new_cluster}.{dst_attr}[{slot}]"
                    )
        for attr in cls._CLUSTER_SETTINGS:
            cmds.setAttr(
                f"{new_cluster}.{attr}", cmds.getAttr(f"{skin_cluster}.{attr}")
            )
        cmds.setAttr(
            f"{new_cluster}.geomMatrix",
            cmds.getAttr(f"{source}.worldMatrix[0]"),
            type="matrix",
        )
        shared = _BindPoses.of(skin_cluster)
        if shared:
            cmds.connectAttr(f"{shared}.message", f"{new_cluster}.bindPose")
        cls.set_weights(new_cluster, [w for row in rows for w in row], normalize=False)
        cls._solve_bind_points(
            new_cluster,
            list(range(len(world_points))),
            world_points,
            rows,
            tolerance,
            max_iterations,
        )
        return source

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    @classmethod
    def export_weights(cls, mesh, file_path: Optional[str] = None) -> str:
        """Export skin weights to XML (cmds.deformerWeights).

        Default path: ``<mesh>.xml`` in a fresh ``ptk.TempArtifacts``
        folder (``skin_weights``; aged out by its sweep, so import it back
        within the week or pass *file_path*). Returns the full file path.

        Note: RigUtils.rebind_skin_clusters uses the same mechanism and should
        delegate here eventually.
        """
        skin_cluster = cls.get_skin_cluster(mesh)
        if not skin_cluster:
            raise ValueError(f"No skinCluster on mesh: {mesh}")
        if file_path is None:
            directory = ptk.TempArtifacts("skin_weights").dir_path()
            file_path = os.path.join(directory, f"{CoreUtils.leaf_name(mesh)}.xml")
        directory, filename = os.path.split(file_path)
        os.makedirs(directory, exist_ok=True)
        cmds.deformerWeights(
            filename,
            path=directory,
            export=True,
            deformer=skin_cluster,
            vertexConnections=True,
        )
        return file_path

    @classmethod
    @CoreUtils.undoable
    def import_weights(cls, mesh, file_path: str, method: str = "index") -> None:
        """Import skin weights from XML and renormalize.

        Parameters:
            method (str): "index" (exact topology) | "nearest" | "bilinear".
        """
        skin_cluster = cls.get_skin_cluster(mesh)
        if not skin_cluster:
            raise ValueError(f"No skinCluster on mesh: {mesh}")
        directory, filename = os.path.split(str(file_path))
        cmds.deformerWeights(
            filename,
            path=directory,
            im=True,
            deformer=skin_cluster,
            method=method,
        )
        cmds.skinCluster(skin_cluster, edit=True, forceNormalizeWeights=True)

    # ------------------------------------------------------------------
    # Procedural weighting
    # ------------------------------------------------------------------

    @classmethod
    @CoreUtils.undoable
    def add_influence(
        cls,
        skin_cluster: str,
        influence: str,
        bind_matrix: Optional[Union["om.MMatrix", Sequence[float]]] = None,
        weight: float = 0.0,
    ) -> int:
        """Add *influence* to *skin_cluster* and return its physical index
        (the order every weight array here uses). Already an influence:
        nothing is added, but a given *bind_matrix* still re-registers its
        bind pose.

        Parameters:
            bind_matrix: World matrix (MMatrix or 16 floats) to register as
                the influence's BIND pose instead of its current world
                matrix — the deformation it contributes is then measured
                from there. Maya binds a new influence where it stands,
                which is only right while the skin is at its bind pose: on
                a rig that has moved since the bind (a tube rig riding its
                module), a vertex the influence drives is otherwise expected
                back at the geometry's rest frame and snaps there the moment
                it is weighted (10 units, measured). Pass the matrix the
                influence WOULD have had at the bind pose.
            weight: Initial weight (``skinCluster -addInfluence -weight``).

        Returns:
            (int) The influence's physical index.
        """
        skin_cluster, influence = str(skin_cluster), str(influence)
        long_name = (cmds.ls(influence, long=True) or [influence])[0]
        index_map = cls._influence_index_map(skin_cluster)
        if long_name not in index_map and influence not in index_map:
            cmds.skinCluster(
                skin_cluster, edit=True, addInfluence=long_name, weight=weight
            )
            index_map = cls._influence_index_map(skin_cluster)
        idx = index_map.get(long_name, index_map.get(influence))
        if idx is None:
            raise RuntimeError(f"{influence} did not join {skin_cluster}.")
        if bind_matrix is not None:
            m = (
                bind_matrix
                if isinstance(bind_matrix, om.MMatrix)
                else om.MMatrix(list(bind_matrix))
            )
            # bindPreMatrix is LOGICAL-indexed (matrix[] can be sparse after
            # a removeInfluence); the physical index is what weights use.
            sel = om.MSelectionList()
            sel.add(long_name)
            logical = cls._skin_fn(skin_cluster).indexForInfluenceObject(
                sel.getDagPath(0)
            )
            cmds.setAttr(
                f"{skin_cluster}.bindPreMatrix[{logical}]",
                *list(m.inverse()),
                type="matrix",
            )
        return idx

    @classmethod
    @CoreUtils.undoable
    def apply_falloff(
        cls,
        skin_cluster,
        target_influence,
        center,
        radius: float = 5.0,
        profile: Union[str, Callable] = "linear",
        source_influence: Optional[str] = None,
        add_influence: bool = True,
        undoable: bool = True,
    ) -> int:
        """Distance-based weight falloff around *center*.

        For each vertex within *radius* of center: ``t = 1 - d/radius``,
        ``w = profile(t)``. With *source_influence* the vertex is weighted
        ``{target: w, source: 1 - w}``; without it, the target receives ``w``
        and the remainder redistributes across the other influences
        (skinPercent semantics). Vertex positions are fetched in one batched
        MFnMesh.getPoints call. ``profile="linear"`` reproduces the classic
        ``w = 1 - d/radius`` falloff exactly.

        Parameters:
            target_influence (str): Influence receiving the falloff weight
                (added as a 0-weight influence if missing and *add_influence*).
            center (str/tuple): World-space point or a node whose position to use.
            radius (float): World-space falloff distance.
            source_influence (str): Optional influence to blend against 1:1.
            undoable (bool): Route the write through skinPercent (undo-safe).

        Returns:
            (int) The number of affected vertices.
        """
        skin_cluster = str(skin_cluster)
        target_influence = str(target_influence)
        profile_fn = resolve_falloff_profile(profile)
        if isinstance(center, str):
            center = cmds.xform(center, q=True, ws=True, t=True)
        center_v = om.MVector(center[0], center[1], center[2])

        influences = cls.get_influences(skin_cluster)
        influence_leaves = {i.split("|")[-1] for i in influences}
        if target_influence.split("|")[-1] not in influence_leaves:
            if not add_influence:
                raise ValueError(f"Influence not in skinCluster: {target_influence}")
            cls.add_influence(skin_cluster, target_influence)

        geo = cls._resolve_geometry(skin_cluster)
        points = CurveWeights._mesh_points(geo)
        affected: Dict[int, Dict[str, float]] = {}
        for i, p in enumerate(points):
            d = (om.MVector(p.x, p.y, p.z) - center_v).length()
            if d > radius:
                continue
            t = 1.0 - (d / radius)
            w = min(max(float(profile_fn(t)), 0.0), 1.0)
            if source_influence:
                affected[i] = {
                    target_influence: w,
                    str(source_influence): 1.0 - w,
                }
            else:
                affected[i] = {target_influence: w}
        if affected:
            cls.set_vertex_weights(skin_cluster, affected, undoable=undoable)
        return len(affected)

    # ------------------------------------------------------------------
    # Deformers / conveniences
    # ------------------------------------------------------------------

    @classmethod
    @CoreUtils.undoable
    def add_delta_mush(
        cls,
        mesh,
        smoothing_iterations: int = 10,
        smoothing_step: float = 0.5,
        pin_border_vertices: bool = True,
        name: Optional[str] = None,
    ) -> str:
        """Add a deltaMush finishing pass (softens residual skinning artifacts).

        Returns:
            (str) The deltaMush node.
        """
        kwargs = dict(
            smoothingIterations=smoothing_iterations,
            smoothingStep=smoothing_step,
            pinBorderVertices=pin_border_vertices,
        )
        if name:
            kwargs["name"] = name
        result = cmds.deltaMush(str(mesh), **kwargs)
        return result[0] if isinstance(result, (list, tuple)) else result

    @classmethod
    @CoreUtils.undoable
    def bind_to_curve(
        cls,
        geometry,
        joints,
        curve: Optional[str] = None,
        centerline: Optional[Sequence] = None,
        profile: Union[str, Callable] = "smoothstep",
        degree: int = 3,
        skinning_method: str = "dqs",
        max_influences: Optional[int] = None,
        rings: Optional[Sequence[Sequence[int]]] = None,
        name: Optional[str] = None,
        **bind_kwargs,
    ) -> str:
        """One-call precision bind for tube-like geometry.

        Solves analytic arc-length weights along the curve/centerline
        (CurveWeights.solve — ring-uniform, a C2-smooth cubic basis by
        default; see *degree*), binds, and writes the solved weights in one
        batched call. Defaults to dual quaternion skinning for
        volume-preserving bends and twist. *max_influences* defaults to
        ``degree + 1`` (what the solve produces).

        *geometry* is a mesh or a NURBS curve — the tube rig binds its mesh
        AND the IK curve driving it through this one path, so both carry the
        same smooth weight model. Pass the axis curve as *geometry* and as
        *curve* to weight a curve against its own arc length.

        Returns:
            (str) The skinCluster name.
        """
        joints = [
            str(j) for j in (joints if isinstance(joints, (list, tuple)) else [joints])
        ]
        # Solve first: fails fast (bad joints/curve) before creating the cluster.
        weights, influences = CurveWeights.solve(
            geometry,
            joints,
            curve=curve,
            centerline=centerline,
            profile=profile,
            degree=degree,
            rings=rings,
        )
        if max_influences is None:
            max_influences = CurveWeights.effective_degree(degree, len(joints)) + 1
        skin_cluster = cls.bind(
            geometry,
            joints,
            skinning_method=skinning_method,
            max_influences=max_influences,
            name=name,
            **bind_kwargs,
        )
        try:
            # Cluster was created in this same undo chunk: the non-undoable batch
            # write is safe (undoing the chunk deletes the deformer entirely).
            # The solve pins every row to sum to exactly 1, so the write needs
            # no normalizing -- yet an INTERACTIVE cluster re-normalizes every
            # setWeights whatever its flag, warning "Specified weights required
            # modification for normalization" on rows already exact (every
            # tube-rig build printed it). Write with the mode off, then restore.
            mode = cmds.getAttr(f"{skin_cluster}.normalizeWeights")
            cmds.setAttr(f"{skin_cluster}.normalizeWeights", 0)
            try:
                cls.set_weights(
                    skin_cluster,
                    weights,
                    influences=influences,
                    normalize=False,
                    undoable=False,
                )
            finally:
                cmds.setAttr(f"{skin_cluster}.normalizeWeights", mode)
        except Exception:
            # This call created the cluster, so it owns the rollback. Left
            # behind, a half-written cluster is worse than none: the geometry
            # reads as already bound, so a caller's fallback bind raises
            # instead of running and the geometry keeps DEFAULT weights while
            # the caller reports failure. The rollback is best-effort and
            # never replaces the original error — that one names the actual
            # fault, and callers log it.
            try:
                cls.unbind(geometry)
            except Exception as cleanup_error:
                om.MGlobal.displayWarning(
                    f"bind_to_curve: could not roll back {skin_cluster} "
                    f"after a failed weight write: {cleanup_error}"
                )
            raise
        return skin_cluster

    # ------------------------------------------------------------------
    # Export preparation
    # ------------------------------------------------------------------

    @classmethod
    def flatten_influences(
        cls,
        skin_clusters: Optional[Sequence[str]] = None,
        frames: Optional[Sequence[float]] = None,
        unpin_geometry: bool = True,
        root_suffix: str = "_skeleton",
        root_parent: str = "ancestor",
        orient_bones: bool = False,
    ) -> Dict[str, Dict[str, str]]:
        """Give every mesh skin ONE shear-free skeleton for export.

        Each skinCluster's influences (skins sharing an influence count as one
        set) are reparented flat under a new root joint, placed under the skinned
        mesh's own parent (see *root_parent*), with translate /
        rotate / scale keys fitted to the world matrices sampled from the
        UNTOUCHED scene at *frames* (``WorldFitBake``). Two exporter limits fall
        away at once, both measured on production wire looms skinned to a joint
        chain plus an anchor joint under a second root: mayaUSDExport silently
        writes no skin at all for a skinCluster whose influences do not share one
        root joint (the deformed points get baked per frame instead), and
        Blender's FBX importer splits such a skin across two armatures and parents
        the mesh to the wrong one. And because each influence now sits directly
        under an unscaled root, its local matrix is its world matrix relative to
        that ancestor -- TRS-representable, where the parent-relative matrix of a
        stretched, scale-compensated chain shears, which the SkelAnimation / FBX
        decomposition drops (0.95 cm of drift at the end of a 10 cm test tube).

        *unpin_geometry* also undoes the "deformed geometry must not inherit" pin
        (``Matrices.pin_world_matrix``) on each skinned mesh. Maya's skinCluster
        deforms in world space, so the pin keeps a mesh from being moved twice; an
        armature modifier deforms RELATIVE to its armature object, so there the
        mesh must ride its parent exactly as the joints do -- with the pin
        honored, a mesh whose module moves lands the module's motion away from
        its skeleton (measured: 0.5-1.3 m on a fixture, 1.0-1.7 m in production).

        DESTRUCTIVE, for a scene opened for conversion and never saved: the
        influences' drivers are cut, their offsetParentMatrix reset, joint orients
        and segmentScaleCompensate zeroed, the IK handles touching them and the
        constraint nodes under them DELETED (a conversion scene has no restore to
        serve, and nothing may re-drive a keyed influence: a later driven-animation
        pass such as the FBX route's SmartBake must find no handle or constraint on
        them) and the meshes un-pinned. Skins on curves are left alone
        (neither exporter writes them). The skin itself is untouched: the
        influences' world matrices are what it reads, and those are preserved at
        every sampled frame.

        Parameters:
            skin_clusters: The skinClusters to prepare (default: every one whose
                geometry is a mesh).
            frames: The frames to fit keys at (default: every integer frame of the
                scene's authored animation range). Pass the frames the export
                will sample -- between fitted keys the curves interpolate.
            unpin_geometry: Undo the world-matrix pin on the skinned meshes.
            root_suffix: Appended to the first skinned mesh's name for the root.
            orient_bones: Re-frame each influence so its bone runs down +Y, the
                axis both carriers draw a bone along. Off by default: it trades
                this method's "every world matrix kept" contract for the weaker
                (but, for a skin, equivalent) "every DEFORMED POINT kept", and
                only a caller that knows its target's bone convention should ask. A Maya chain is typically
                X-down-bone, and nothing in FBX or USD records that, so the bones
                otherwise arrive drawn ACROSS the chain rather than along it. The
                joints do not move: only their axes are relabeled (a constant
                ``R`` folded into the fitted keys), and each skinCluster's
                ``bindPreMatrix`` moves by ``R^-1`` so the deformation is
                untouched, and what hangs on the joint (a clip on a hose) is
                fitted to its new axes, standing where it stood
                (:meth:`_hung_on`). Axis-aligned by construction, which permutes a
                diagonal scale instead of shearing it. Declined, with a warning,
                for a skin whose ``bindPreMatrix`` is driven.
            root_parent: Where the root joint lives. ``"ancestor"``: under the
                first skinned mesh's parent, so the skeleton rides exactly what the
                un-pinned mesh rides -- what mayaUsd's SkelRoot placement and
                Blender's USD importer need (that importer keeps a mesh's own
                transform literal and deforms relative to the armature object, so
                the shared motion must cancel).
                ``"world"``: under a new top-level ``<mesh><root_suffix>_GRP``
                transform, so every joint local IS its world matrix and the
                armature Blender's FBX importer makes of that group is top-level.
                That importer parents a skinned mesh to its armature and places it
                from the armature node's LOCAL bind matrix, which is its global one
                only at the top level: seven production looms landed 2.4-3.7 m out
                (their ancestors' bind translation) under a nested one.

        Returns:
            ``{root joint: {influence now under it: the parent it had before}}``
            (long names; iterating a value still yields the influences). The
            flatten is what DESTROYS that hierarchy, and it is the only record of
            it: a carrier sizes a bone from the distance to its children, so a
            skeleton of siblings arrives drawn at the root's spread rather than
            the chain's -- 2.49 m bones on a loom whose joints sit 0.89 cm apart
            (``MayaSceneImport``'s ``bones`` manifest section replays it). An
            influence that refused its reparent (locked or referenced) is left
            where it was, with a warning -- that skin then still spans two roots.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils
        from mayatk.anim_utils.world_fit_bake import WorldFitBake

        if skin_clusters is None:
            skin_clusters = cmds.ls(type="skinCluster") or []
        skins: List[Tuple[str, List[str], List[str]]] = []
        for sc in [str(sc) for sc in ptk.make_iterable(skin_clusters)]:
            cls._off_own_joints(sc)
        for sc in ptk.make_iterable(skin_clusters):
            sc = str(sc)
            shapes = [
                g
                for g in (cmds.skinCluster(sc, query=True, geometry=True) or [])
                if cmds.nodeType(g) == "mesh"
            ]
            if not shapes:
                continue
            meshes = cmds.listRelatives(shapes, parent=True, fullPath=True) or []
            influences = cls.get_influences(sc, long_names=True)
            if meshes and influences:
                skins.append((sc, meshes, influences))
        if not skins:
            return {}

        # Skins sharing an influence share a skeleton: an influence has ONE parent.
        groups: List[Dict[str, List[str]]] = []
        for sc, meshes, influences in skins:
            merged = {
                "meshes": list(meshes),
                "influences": list(influences),
                "skins": [sc],
            }
            for group in [g for g in groups if set(g["influences"]) & set(influences)]:
                groups.remove(group)
                for key in ("meshes", "influences", "skins"):
                    merged[key] = group[key] + [
                        n for n in merged[key] if n not in group[key]
                    ]
            groups.append(merged)

        if frames is None:
            start, end = AnimUtils.scene_animation_range()
            frames = range(int(round(start)), int(round(end)) + 1)
        frames = [float(f) for f in frames]

        if root_parent not in ("ancestor", "world"):
            raise ValueError(
                f"root_parent must be 'ancestor' or 'world', got {root_parent!r}"
            )
        # Every root first, then ONE timeline pass for every group: currentTime is
        # the expensive step, and an identity joint added under an ancestor moves
        # nothing (a production module sampled 7 skins over 4742 frames).
        plans: List[Tuple[str, List[str], List[Tuple[str, str, str, bool]]]] = []
        orient: Dict[str, List[float]] = {}
        for group in groups:
            root = cls._skeleton_root(
                group["meshes"],
                root_suffix,
                root_parent,
                group["influences"],
                group["skins"],
            )
            # ``path != root``: a REUSED root is itself one of the influences (the
            # carrier binds it coming back), and it cannot be reparented under, or
            # keyed relative to, itself. Leaving it out is not a loss -- every other
            # influence is fitted RELATIVE to it, so its own motion is already in
            # their keys, and it keeps the animation it arrived with.
            plan = [
                (path, uuid, root, True)
                for path in group["influences"]
                if path != root
                for uuid in (cmds.ls(path, uuid=True) or [None])[:1]
                if uuid
            ]
            if orient_bones:
                influences = set(group["influences"])
                # Only chain links vote: a joint whose parent is not an influence
                # (a chain root, a lone anchor) has no bone to run down.
                axis = cls._chain_axis(
                    {
                        path: path.rsplit("|", 1)[0]
                        for path, _, _, _ in plan
                        if path.rsplit("|", 1)[0] in influences
                    }
                )
                rotation = cls._frame_rotation(axis)
                if axis != "+y" and cls._rebase_bind(
                    group["skins"], group["influences"], rotation
                ):
                    orient.update({path: rotation for path, _, _, _ in plan})
            plans.append((root, group["meshes"], plan))
        every = [entry for _, _, plan in plans for entry in plan]
        hung = cls._hung_on(orient, {path for path, _, _, _ in every})
        joints = {path: uuid for path, uuid, _, _ in every}
        rows = WorldFitBake.sample_locals(every + hung, frames, orient=orient or None)
        # The joints are keyed next; what drove them must not be found again.
        # Held as handles, not names: the census has to run before the
        # reparents, and a handle parented under an influence that moves is
        # renamed by the move.
        handles = CoreUtils.node_handles(
            list(WorldFitBake.ik_handles_touching(path for path, _, _, _ in every))
        )
        stale: List[str] = []
        result: Dict[str, Dict[str, str]] = {}
        for root, meshes, plan in plans:
            placed: Dict[str, str] = {}
            for path, uuid, target, _ in plan:
                node = (cmds.ls(uuid, long=True) or [None])[0]
                if not node or (path, target) not in rows:
                    continue
                try:
                    WorldFitBake.bake_node(node, target, frames, rows[(path, target)])
                except RuntimeError as error:  # WorldFitBake.Failed included
                    cmds.warning(
                        f"flatten_influences: {node} kept its place ({error}); its "
                        "skin still spans more than one root."
                    )
                    continue
                # The pre-flatten parent, read off the path sampled before any
                # mutation -- what the skeleton's shape has to be rebuilt from.
                placed[(cmds.ls(uuid, long=True) or [node])[0]] = path.rsplit("|", 1)[0]
            stale += [
                child
                for child in (
                    cmds.listRelatives(list(placed), children=True, fullPath=True) or []
                )
                if "constraint" in (cmds.nodeType(child, inherited=True) or [])
            ]
            if unpin_geometry:
                for mesh in meshes:
                    cls._unpin_skinned_mesh(mesh)
            result[root] = placed
        turned = {path for placed in result.values() for path in placed}
        for path, uuid, joint, _ in hung:
            node = (cmds.ls(uuid, long=True) or [None])[0]
            target = (cmds.ls(joints[joint], long=True) or [None])[0]
            if not node or target not in turned:
                continue
            fitted = rows[(path, joint)]
            still = all(abs(a - b) < 1e-6 for row in fitted for a, b in zip(row, fitted[0]))
            try:
                WorldFitBake.bake_node(node, target, frames, fitted, reparent=False, keys=not still)
            except RuntimeError as error:
                cmds.warning(f"flatten_influences: {node} is off its joint ({error}).")
        stale += CoreUtils.resolve_handles(handles)
        if stale:
            cmds.delete(stale)
        return result

    @staticmethod
    def _hung_on(
        joints: Iterable[str], influences: Iterable[str]
    ) -> List[Tuple[str, str, str, bool]]:
        """What hangs on *joints* and follows them, no influence itself, as entries of a
        ``WorldFitBake`` plan: ``(path, UUID, the joint, False)``. Not what rides a joint to
        drive it (a constraint, an IK effector or handle), nor a node that ignores its
        parent."""
        joints, influences = list(joints), set(influences)
        children = (cmds.listRelatives(joints, children=True, type="transform", fullPath=True) or []) if joints else []
        out = []
        for child in dict.fromkeys(children):
            kinds = cmds.nodeType(child, inherited=True) or []
            if child in influences or {"constraint", "ikEffector", "ikHandle"}.intersection(kinds):
                continue
            if cmds.getAttr(f"{child}.inheritsTransform"):
                out.append((child, cmds.ls(child, uuid=True)[0], child.rsplit("|", 1)[0], False))
        return out

    @classmethod
    def _off_own_joints(cls, skin_cluster: str) -> None:
        """Move each mesh of *skin_cluster* that is parented under one of its influences beside the
        topmost of them, its own channels as they are: its skeleton is to stand on what it rides, which
        cannot be a joint of that skeleton."""
        influences = set(cls.get_influences(skin_cluster, long_names=True))
        for shape in cmds.ls(cmds.skinCluster(skin_cluster, query=True, geometry=True) or [], type="mesh", long=True):
            names = shape.split("|")[:-1]
            above = ["|".join(names[:i]) for i in range(2, len(names))]
            joint = next((p for p in above if p in influences), None)
            if joint is None:
                continue
            mesh, home = "|".join(names), joint.rpartition("|")[0]
            try:
                cmds.parent(mesh, home, relative=True) if home else cmds.parent(mesh, world=True, relative=True)
            except RuntimeError as error:
                cmds.warning(f"flatten_influences: {mesh} stays under its own joint ({error}).")

    #: Proper rotations whose SECOND row is the named joint-local axis: the
    #: constant that re-frames a joint so its bone runs down +Y, which is the axis
    #: both carriers draw a bone along. Maya rigs are typically X-down-bone, so
    #: their bones otherwise arrive drawn ACROSS the chain. Axis-aligned
    #: deliberately -- such a rotation PERMUTES a diagonal scale, where an
    #: arbitrary one would shear it and cost the exactness the flatten exists for.
    _BONE_AXIS_FRAMES = {
        "+x": (0, -1, 0, 1, 0, 0, 0, 0, 1),
        "-x": (0, 1, 0, -1, 0, 0, 0, 0, 1),
        "+y": (1, 0, 0, 0, 1, 0, 0, 0, 1),
        "-y": (1, 0, 0, 0, -1, 0, 0, 0, -1),
        "+z": (1, 0, 0, 0, 0, 1, 0, -1, 0),
        "-z": (1, 0, 0, 0, 0, -1, 0, 1, 0),
    }

    @classmethod
    def _chain_axis(cls, parents: Dict[str, str]) -> str:
        """The joint-LOCAL axis running down the chain, by majority vote over
        *parents* (``{child: the joint above it}``, read from the UNTOUCHED scene).
        ``"+y"`` when there is nothing to vote on -- the carriers' own convention,
        i.e. nothing to re-frame."""
        votes: Dict[str, int] = {}
        for child, parent in parents.items():
            if not (parent and cmds.objExists(parent)):
                continue
            delta = [
                a - b
                for a, b in zip(
                    cmds.xform(child, query=True, worldSpace=True, translation=True),
                    cmds.xform(parent, query=True, worldSpace=True, translation=True),
                )
            ]
            frame = cmds.xform(parent, query=True, worldSpace=True, matrix=True)
            along = []
            for axis in range(3):
                row = frame[axis * 4 : axis * 4 + 3]
                scale = sum(v * v for v in row) ** 0.5
                along.append(
                    sum(d * v for d, v in zip(delta, row)) / scale if scale else 0.0
                )
            best = max(range(3), key=lambda a: abs(along[a]))
            if abs(along[best]) < 1e-6:  # coincident joints vote for nothing
                continue
            key = ("+" if along[best] > 0 else "-") + "xyz"[best]
            votes[key] = votes.get(key, 0) + 1
        return max(votes, key=votes.get) if votes else "+y"

    @classmethod
    def _frame_rotation(cls, axis: str) -> List[float]:
        """:attr:`_BONE_AXIS_FRAMES` *axis* as a 4x4 row-major matrix."""
        r = cls._BONE_AXIS_FRAMES[axis]
        return [*r[0:3], 0.0, *r[3:6], 0.0, *r[6:9], 0.0, 0.0, 0.0, 0.0, 1.0]

    @classmethod
    def _rebase_bind(
        cls, skin_clusters: Sequence[str], influences: Sequence[str], rotation
    ) -> bool:
        """Move each skinCluster's bind for *influences* by ``R^-1``, so a joint
        re-framed to ``R * world`` deforms EXACTLY as before: Maya skins by
        ``p . bindPreMatrix . worldMatrix``, and
        ``p . (bindPre . R^-1) . (R . world)`` is the same point. Returns whether
        anything was written. Nothing is, and False comes back, if any
        ``bindPreMatrix`` is driven -- a partly rebased skin would tear."""
        import maya.api.OpenMaya as om2

        wanted = set(influences)
        inverse = om2.MMatrix(rotation).inverse()
        writes = []
        for sc in skin_clusters:
            links = (
                cmds.listConnections(
                    f"{sc}.matrix",
                    connections=True,
                    plugs=True,
                    source=True,
                    destination=False,
                )
                or []
            )
            for destination, source in zip(links[::2], links[1::2]):
                joint = (cmds.ls(source.split(".")[0], long=True) or [None])[0]
                if joint not in wanted:
                    continue
                plug = f"{sc}.bindPreMatrix[{destination[destination.index('[') + 1 : -1]}]"
                if cmds.listConnections(plug, source=True, destination=False):
                    cmds.warning(
                        f"flatten_influences: {plug} is driven; that skeleton keeps "
                        "its authored bone axis."
                    )
                    return False
                writes.append((plug, om2.MMatrix(cmds.getAttr(plug)) * inverse))
        for plug, matrix in writes:
            cmds.setAttr(plug, list(matrix), type="matrix")
        return bool(writes)

    @staticmethod
    def _reusable_flatten_root(
        influences: List[str], root_parent: str, skins: Optional[List[str]] = None
    ) -> str:
        """A PREVIOUS flatten's root joint for this influence set, or ``""``.

        The flatten must be idempotent: a scene that has already been through it
        (every foreign-scene conversion runs it, so any re-converted scene has)
        must reuse the root it already has instead of growing a second one beside
        it. Measured on the production module before this existed -- a
        ``.ma -> .blend -> .ma`` round trip left ``WIRE_LOOM_A_skeleton_GRP`` empty
        and added ``_GRP1``, then ``_GRP2``, with the superseded root joint riding
        along as an inert extra bone: +7 joints and +7 transforms per round trip.
        It does NOT explain the skins a round trip loses -- with this in, objects
        converged 1617 -> 1610 and bones 189 -> 182 while the skinClusters still
        went 7 -> 4 (that one is Blender's importer; BACKLOG 2026-09-20).

        Recognized STRUCTURALLY, not by name or by a tag: after a flatten every
        influence is a direct child of one joint that is not itself an influence,
        which is precisely this shape. A name would be the wrong key (the wrapper
        is named for the mesh's SHORT name, which Maya does not require to be
        unique -- two ``WIRE_LOOM_A`` transforms under different parents is what
        seeded the ``_GRP1`` spelling in the first place) and a stamped attribute
        would have to survive a carrier that need not carry it.

        An authored rig fails the test on its first pass (a chain's influences
        have different parents), so it still gets a fresh root. The ``"world"``
        route additionally requires the found root to sit under a TOP-LEVEL group,
        which is the placement Blender's FBX importer needs; anything nested is
        refused and rebuilt.

        The root comes back BOUND. Blender's FBX exporter writes every bone of an
        armature into the skin's deformer set, so a root that deforms nothing is
        nonetheless influence 0 by the time the scene returns
        (``connectAttr "|..._skeleton_GRP|..._skeleton.wm" "skinCluster1.ma[0]"``,
        measured). Being LISTED is therefore not the test -- carrying WEIGHT is,
        which is the same rule blendertk's ``_place_skeleton_roots`` applies from
        the other side. A weighted parent is a real chain root and is refused;
        a weightless one is a previous flatten's root and is reused, and the
        caller must then leave it out of its own reparent plan.
        """
        if not influences:
            return ""
        parents = {path.rsplit("|", 1)[0] for path in influences}
        if len(parents) == 1:
            root = parents.pop()
            if root in set(influences):
                return ""  # its own parent: a cycle, not a shape we made
        else:
            # The root is itself one of the influences: every OTHER influence is
            # its direct child, and nothing else.
            candidates = [
                path
                for path in influences
                if parents == {path, path.rsplit("|", 1)[0]}
                and all(
                    other.rsplit("|", 1)[0] == path
                    for other in influences
                    if other != path
                )
            ]
            if len(candidates) != 1:
                return ""
            root = candidates[0]
            # By LONG path, never by leaf: this whole branch exists for scenes
            # carrying duplicate short names, so a leaf comparison would read the
            # TWIN's root as weighted and refuse the reuse on exactly the skins
            # this is here to settle.
            weighted = set()
            for skin in skins or []:
                names = cmds.skinCluster(skin, query=True, weightedInfluence=True) or []
                weighted.update(cmds.ls(names, long=True) or [])
            if (cmds.ls(root, long=True) or [root])[0] in weighted:
                return ""  # deforms something: a real chain root, not a wrapper
        # ``not root``: a world-level influence has no parent path to reuse.
        if not root or cmds.nodeType(root) != "joint":
            return ""
        # "|GRP|root" -- for the world route the group holding it has to be top
        # level, which is the placement Blender's FBX importer needs.
        if root_parent == "world" and root.count("|") != 2:
            return ""
        return root

    @staticmethod
    def _skeleton_root(
        meshes: List[str],
        suffix: str,
        root_parent: str,
        influences: Optional[List[str]] = None,
        skins: Optional[List[str]] = None,
    ) -> str:
        """The root joint this skin's influences flatten under.

        A previous flatten's root is REUSED where the influences still hang off
        one (:meth:`_reusable_flatten_root`), which is what makes a re-converted
        scene stop growing a skeleton per pass. Otherwise a new one: for
        ``"world"`` under a new top-level ``<mesh><suffix>_GRP``; else under the
        first mesh's parent -- what the un-pinned mesh rides is exactly what its
        skeleton must ride (a relative importer cancels the shared motion), and
        mayaUsd roots its SkelRoot at the top the two share. A top-level mesh gets
        the root under itself.

        It sits ON that parent's origin, and deliberately. Moving it to the middle
        of the chain -- so it does not arrive as a lone bone meters from its own
        skin -- is free INSIDE Maya (the fitted keys are taken relative to this
        root whatever its offset: measured 0.000000 cm across 7 production looms)
        but not in the carrier. mayaUsd derives a skeleton's ``bindTransforms``
        from the skinCluster's ``bindPreMatrix``, and this joint influences
        nothing, so it has no bind and goes out as IDENTITY -- true only while it
        sits where its SkelRoot does. Moved, the payload then says identity for a
        joint that is somewhere else, while every fitted key is relative to where
        it REALLY is, and the pulled skin misses Maya by 380 mm (measured; it was
        0.31 mm before and after). Giving it a bind instead, by adding it to each
        skinCluster as a zero-weight influence, is equally deformation-neutral in
        Maya and equally wrong in the payload. So the bone is placed by the
        IMPORTER, where a bone nothing is weighted to provably cannot move a skin
        -- blendertk's ``MayaSceneImport._place_skeleton_roots``."""
        reused = SkinUtils._reusable_flatten_root(
            list(influences or []), root_parent, list(skins or [])
        )
        if reused:
            return reused
        # A SHORT name Maya does not already hold. Maya allows duplicate short
        # names under different parents, and ``cmds.joint`` takes the name as
        # given -- so two meshes sharing a leaf name (``WIRE_LOOM_A`` twice, the
        # production norm) produced two root joints both called
        # ``WIRE_LOOM_A_skeleton``. The carriers resolve a skin's deformers BY
        # NAME: both skins then claimed the first armature and the twin's mesh
        # would arrive claiming the wrong one. A real hazard, fixed here on its
        # own merits -- but NOT the cause of the skins a round trip loses: with
        # every root name unique the count stayed 7 -> 4 and merely moved which
        # twin lost its binding (BACKLOG 2026-09-20). ``cmds.group``
        # uniquifies on its own, but taking the suffix from the SAME resolved base
        # keeps the group and the joint reading as one pair.
        base = CoreUtils.short_name(meshes[0]) + suffix
        name, index = base, 1
        while cmds.ls(name) or cmds.ls(name + "_GRP"):
            name, index = f"{base}{index}", index + 1
        if root_parent == "world":
            ancestor = cmds.group(empty=True, world=True, name=name + "_GRP")
        else:
            ancestor = meshes[0].rsplit("|", 1)[0] or meshes[0]
        cmds.select(clear=True)
        root = cmds.joint(name=name)
        return cmds.ls(cmds.parent(root, ancestor, relative=True)[0], long=True)[0]

    @staticmethod
    def _unpin_skinned_mesh(mesh: str) -> bool:
        """Undo a world-matrix pin on *mesh* (see :meth:`flatten_influences`);
        False when it inherits already or its offsetParentMatrix is driven. A
        non-inheriting mesh is taken to BE the pin idiom (its offsetParentMatrix
        holding the parent's bind-time world); one an artist merely set not to
        inherit under a parent that has since moved would land off by that move."""
        from mayatk.xform_utils.matrices import Matrices

        if cmds.getAttr(f"{mesh}.inheritsTransform"):
            return False
        if cmds.listConnections(
            f"{mesh}.offsetParentMatrix", source=True, destination=False
        ):
            cmds.warning(
                f"flatten_influences: {mesh} has a driven offsetParentMatrix; "
                "left pinned (an armature-relative importer will place it off)."
            )
            return False
        try:
            Matrices.unpin_world_matrix(mesh)
        except RuntimeError as error:
            cmds.warning(f"flatten_influences: could not un-pin {mesh}: {error}")
            return False
        return True
