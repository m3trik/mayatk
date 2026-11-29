# !/usr/bin/python
# coding=utf-8
"""Map image files to textured polygon planes in Maya.

Provides ``ImageToPlane`` — a batch-capable utility that creates a polygon
plane per image, sized to match the source aspect ratio, with a fully wired
material (Stingray PBS or standardSurface).
"""

import os
from typing import Dict, List, Optional

import pythontk as ptk

try:
    import maya.cmds as cmds
except ImportError:
    cmds = None

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.mat_utils.shader_attribute_map import ShaderAttributeMap


class ImageToPlane(ptk.LoggingMixin):
    """Create textured polygon planes from image files.

    All public methods are class-level — no instance state required.

    Workflow
    --------
    1. Call :meth:`create` with one or more image paths.
    2. Each image produces a polygon plane whose width/height matches the
       source pixel ratio, a shader (Stingray PBS or standardSurface),
       a ``file`` texture node, and a ``place2dTexture``.
    3. Planes are created at the world origin.
    """

    #: The ``mat_type`` values the Image to Plane panel offers, as ``(label, value)``
    #: in its combo's order (the combo saves an index); blendertk's twin lists its one.
    MAT_TYPES = (("Stingray PBS", "stingray"), ("Standard Surface", "standard"))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @classmethod
    @CoreUtils.undoable
    def create(
        cls,
        image_paths: List[str],
        mat_type: str = "stingray",
        suffix: Optional[str] = None,
        prefix: str = "",
        plane_height: float = 10.0,
        axis: Optional[List[float]] = None,
        group: bool = False,
        group_name: str = "imagePlanes_GRP",
        stingray_opacity_mode: str = "transparent",
        mask_threshold: float = 0.5,
        roughness: float = 0.0,
    ) -> Dict[str, object]:
        """Create textured planes for one or more images.

        Parameters:
            image_paths: Absolute paths to image files.
            mat_type: ``"stingray"`` for StingrayPBS, ``"standard"``
                for the preferred standard shader (standardSurface/lambert),
                or an explicit Maya shader type (``"lambert"``, ``"blinn"``...).
            suffix: Appended to the image stem for material naming. ``None``
                (default) takes the shared naming convention's ``material``
                entry ("_MAT" as shipped).
            prefix: Prepended to the image stem for material naming.
            plane_height: Height of each plane in scene units.  Width is
                derived from the image aspect ratio.
            axis: Plane normal axis as ``[x, y, z]``.  Defaults to
                ``[0, 0, 1]`` (facing camera in front view).
            group: If *True*, parent all created planes under a single group.
            group_name: Name of the group node when *group* is True.
            stingray_opacity_mode: For ``mat_type="stingray"`` when the image
                has alpha. ``"transparent"`` (default) uses ``Standard_Transparent.sfx``
                — alpha blend, soft edges, faint VP2.0 preview tint over the quad.
                ``"masked"`` uses ``Standard_Masked.sfx`` — alpha test, no preview
                tint, hard edges at ``mask_threshold``.
            mask_threshold: Alpha cutoff for ``stingray_opacity_mode="masked"``.
            roughness: Surface roughness for the created material.  Defaults to
                ``0.0`` (fully smooth) so image planes read as flat, un-scattered
                reference cards.  Applied to whichever roughness attribute the
                chosen shader type exposes; shaders with no roughness concept
                (lambert) are left untouched.

        Returns:
            dict: ``{image_stem: plane_transform, ...}`` (plus ``"__group__"`` when
            grouped), left selected: the group when grouped, else the planes.
        """
        # None => the shared naming convention (pythontk.NamingConvention),
        # so a studio that respells this affix changes one definition rather
        # than every signature that ever hardcoded it.
        if suffix is None:
            suffix = ptk.NamingConvention.affix("material")
        if axis is None:
            axis = [0, 0, 1]

        results: Dict[str, object] = {}
        for path in image_paths:
            path = os.path.normpath(path)
            if not os.path.isfile(path):
                cls.logger.warning("Image not found: %s", path)
                continue
            try:
                plane = cls._create_single(
                    path,
                    mat_type=mat_type,
                    suffix=suffix,
                    prefix=prefix,
                    plane_height=plane_height,
                    axis=axis,
                    stingray_opacity_mode=stingray_opacity_mode,
                    mask_threshold=mask_threshold,
                    roughness=roughness,
                )
                stem = os.path.splitext(os.path.basename(path))[0]
                results[stem] = plane
            except Exception:
                cls.logger.error(
                    "Failed to create plane for %s",
                    path,
                    exc_info=True,
                )

        if group and results:
            grp = cmds.group(list(results.values()), name=group_name)
            results["__group__"] = grp

        # Direct rather than @add_to_isolation: the return is a dict keyed by
        # image stem, so passing the values explicitly is clearer than relying
        # on the decorator's dict unwrapping.
        if results:
            from mayatk.display_utils._display_utils import DisplayUtils

            DisplayUtils.add_to_isolation_set(list(results.values()))
            # Leave the result selected, as Maya's own create commands do: the
            # group when grouped, else every plane.
            cmds.select(
                results.get("__group__") or list(results.values()), replace=True
            )

        return results

    @classmethod
    @CoreUtils.undoable
    def remove(cls, objects=None) -> int:
        """Remove planes, and what of their materials nothing else uses.

        Deletes each object, then its shading group, shader, file node and
        place2dTexture in that order, each only once it is orphaned: a shading
        group with no members left, any other node feeding nothing but Maya's
        own bookkeeping lists. A material another object still wears stays
        whole. Mirrors blendertk's ``ImageToPlane.remove`` (orphans only).

        Parameters:
            objects: Objects to remove.  If *None*, uses the current
                selection.

        Returns:
            int: Number of objects removed.
        """
        if objects is None:
            objects = cmds.ls(selection=True) or []
        if not objects:
            return 0

        count = 0
        for obj in list(objects):
            try:
                obj_str = str(obj)
                network = []  # downstream first: each is orphaned by the one before
                shapes = (
                    cmds.listRelatives(
                        obj_str, shapes=True, noIntermediate=True, fullPath=True
                    )
                    or []
                )
                for shape in shapes:
                    for sg in cmds.listConnections(shape, type="shadingEngine") or []:
                        if sg.split("|")[-1].split(":")[-1] == "initialShadingGroup":
                            continue
                        network.append(sg)
                        for shader in cmds.listConnections(f"{sg}.surfaceShader") or []:
                            network.append(shader)
                            for f in (
                                cmds.listConnections(
                                    shader, type="file", source=True, destination=False
                                )
                                or []
                            ):
                                network.append(f)
                                network += (
                                    cmds.listConnections(f, type="place2dTexture") or []
                                )

                if cmds.objExists(obj_str):
                    cmds.delete(obj_str)
                for node in dict.fromkeys(network):
                    if cmds.objExists(node) and cls._orphaned(node):
                        cmds.delete(node)
                count += 1
            except Exception:
                cls.logger.debug("Could not fully clean %s", obj, exc_info=True)
        return count

    #: Maya's own lists every shader, texture and utility is registered in: a
    #: link to one of them is no use.
    _BOOKKEEPING_LISTS = frozenset(
        ("defaultShaderList", "defaultTextureList", "defaultRenderUtilityList")
    )

    @classmethod
    def _orphaned(cls, node: str) -> bool:
        """Whether nothing uses *node* any more: a shading group with no members,
        any other node with nothing downstream but :attr:`_BOOKKEEPING_LISTS`."""
        if cmds.nodeType(node) == "shadingEngine":
            return not cmds.sets(node, query=True)
        users = cmds.listConnections(node, source=False, destination=True) or []
        return all(cmds.nodeType(u) in cls._BOOKKEEPING_LISTS for u in users)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @classmethod
    def _create_single(
        cls,
        image_path,
        mat_type,
        suffix,
        plane_height,
        axis,
        prefix="",
        stingray_opacity_mode="transparent",
        mask_threshold=0.5,
        roughness=0.0,
    ):
        """Create one plane + material from a single image path."""
        stem = os.path.splitext(os.path.basename(image_path))[0]

        # --- Dimensions via Maya file node ---
        w, h = cls._get_image_dimensions(image_path)
        aspect = w / h if h else 1.0
        plane_width = plane_height * aspect

        # --- Poly plane ---
        plane, _ = cmds.polyPlane(
            name=stem,
            width=plane_width,
            height=plane_height,
            subdivisionsX=1,
            subdivisionsY=1,
            axis=axis,
        )

        # --- File node (shared helper) ---
        mat_name = f"{prefix}{stem}{suffix}"
        file_node, _ = MatUtils.create_file_node(image_path, name=mat_name)
        has_alpha = cls._file_has_alpha(file_node)

        # --- Material (transparent variant if image has alpha) ---
        shader = cls._create_shader(
            mat_name,
            mat_type,
            opacity=has_alpha,
            stingray_opacity_mode=stingray_opacity_mode,
        )

        # --- Roughness ---
        cls._set_roughness(shader, roughness)

        # --- Connect texture → shader ---
        cls._connect_texture(
            shader,
            file_node,
            mat_type,
            opacity=has_alpha,
            stingray_opacity_mode=stingray_opacity_mode,
            mask_threshold=mask_threshold,
        )

        # --- Shading group + assign (shared helper) ---
        MatUtils.create_shading_group(shader, name=f"{mat_name}_SG", assign_to=plane)

        return plane

    @classmethod
    def _create_shader(
        cls, name, mat_type, opacity=False, stingray_opacity_mode="transparent"
    ):
        """Create a shader of the requested type.

        ``mat_type`` accepts ``"stingray"``, ``"standard"`` (auto-pick
        standardSurface or lambert), or any explicit Maya shader node
        type (``"lambert"``, ``"blinn"``, ``"phong"``, ``"standardSurface"``).
        Explicit types are useful for FBX export pipelines (lambert is
        the most universally translated).
        """
        if mat_type == "stingray":
            sr_mode = stingray_opacity_mode if opacity else "none"
            return MatUtils.create_stingray_shader(name, opacity_mode=sr_mode)
        if mat_type == "standard":
            return MatUtils._create_standard_shader(name=name, return_type="shader")
        # Explicit node type (lambert / blinn / phong / standardSurface / ...)
        return cmds.shadingNode(mat_type, asShader=True, name=name)

    @staticmethod
    def _set_roughness(shader, value):
        """Set the shader's roughness, adapting to the attribute it exposes.

        StingrayPBS graphs expose scalar ``roughness``; ``standardSurface`` uses
        ``specularRoughness`` (the two are mutually exclusive per shader type).
        Shaders with no roughness concept (lambert) are skipped silently.
        """
        if value is None:
            return
        # First existing attr wins; the names never coexist on one node.
        for attr in ("roughness", "specularRoughness"):
            if cmds.attributeQuery(attr, node=shader, exists=True):
                try:
                    cmds.setAttr(f"{shader}.{attr}", value)
                except Exception:
                    pass
                return

    @staticmethod
    def _connect_texture(
        shader,
        file_node,
        mat_type,
        opacity=False,
        stingray_opacity_mode="transparent",
        mask_threshold=0.5,
    ):
        """Wire the file node colour output (and alpha if requested) to the shader."""
        if mat_type == "stingray":
            # Colour: every Stingray preset exposes TEX_color_map + use_color_map.
            cmds.connectAttr(
                f"{file_node}.outColor", f"{shader}.TEX_color_map", force=True
            )
            cmds.setAttr(f"{shader}.use_color_map", 1)
            if opacity:
                cmds.setAttr(f"{shader}.use_opacity_map", 1)
                if stingray_opacity_mode == "masked":
                    # Standard_Masked.sfx exposes TEX_mask_map as a color3.
                    # Scalar outAlpha → fan out to R/G/B (matches the
                    # opacityR/G/B pattern used in game_shader.py).
                    for ch in ("X", "Y", "Z"):
                        cmds.connectAttr(
                            f"{file_node}.outAlpha",
                            f"{shader}.TEX_mask_map{ch}",
                            force=True,
                        )
                    if cmds.attributeQuery("mask_threshold", node=shader, exists=True):
                        cmds.setAttr(f"{shader}.mask_threshold", mask_threshold)
                else:
                    # Standard_Transparent.sfx exposes scalar `opacity`.
                    cmds.connectAttr(
                        f"{file_node}.outAlpha", f"{shader}.opacity", force=True
                    )
        else:
            # standardSurface / lambert / blinn
            color_attr = (
                "baseColor"
                if cmds.attributeQuery("baseColor", node=shader, exists=True)
                else "color"
            )
            cmds.connectAttr(
                f"{file_node}.outColor", f"{shader}.{color_attr}", force=True
            )
            if opacity:
                # The shader map owns each type's opacity slot and arity:
                # standardSurface's float3 `opacity`, openPBR's scalar
                # `geometryOpacity` (which the old opacityR/transparency probe
                # missed, leaving an OpenPBR plane opaque), lambert/blinn's
                # inverted `transparency`.
                ShaderAttributeMap.connect_channel(file_node, "opacity", str(shader))

    @staticmethod
    def _file_has_alpha(file_node):
        """Return True if the loaded image has a usable alpha channel.

        Stingray's transparency graph is heavy; only enable it when the file
        actually carries alpha. ``fileHasAlpha`` is populated by Maya the
        moment the texture name is set.
        """
        try:
            if not cmds.getAttr(f"{file_node}.fileHasAlpha"):
                return False
        except Exception:
            return False
        # alphaIsLuminance off => outAlpha reflects the file's alpha channel,
        # which is what we want for PNG/TGA cutouts.
        try:
            cmds.setAttr(f"{file_node}.alphaIsLuminance", 0)
        except Exception:
            pass
        return True

    @staticmethod
    def _get_image_dimensions(image_path):
        """Return ``(width, height)`` of an image using Maya's native query.

        Falls back to sensible defaults (1, 1) if the query fails.
        """
        try:
            # Create a temporary file node to query resolution
            tmp = cmds.shadingNode("file", asTexture=True)
            cmds.setAttr(f"{tmp}.fileTextureName", image_path, type="string")
            w = cmds.getAttr(f"{tmp}.outSizeX")
            h = cmds.getAttr(f"{tmp}.outSizeY")
            cmds.delete(tmp)
            if w and h:
                return w, h
        except Exception:
            pass
        return 1, 1
