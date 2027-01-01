# !/usr/bin/python
# coding=utf-8
from __future__ import annotations

import os
from typing import List, Optional

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
except ImportError:
    pass
import pythontk as ptk

# from this package:
from mayatk.core_utils._core_utils import BoundingBox, CoreUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.display_utils._display_utils import DisplayUtils
from mayatk.ui_utils._ui_utils import UiUtils
from mayatk.xform_utils._xform_utils import XformUtils


class CamUtils(ptk.HelpMixin):
    """ """

    # Maya's built-in startup cameras plus common orthographic views
    # created on-demand by CamUtils helpers, in the order a menu lists them.
    DEFAULT_CAMERAS = (
        "persp",
        "top",
        "front",
        "side",
        "back",
        "bottom",
        "left",
        "right",
        "alignToPoly",
    )

    @staticmethod
    @CoreUtils.undoable
    def group_cameras(
        name="cameras", non_default=True, root_only=False, hide_group=False
    ):
        """Group cameras in the scene based on the provided parameters.

        Parameters:
                name (str): The name of the group that will contain the cameras. Default is 'cameras'.
                non_default (bool, optional): If True, only non-default cameras will be grouped. Default is True.
                root_only (bool, optional): If True, only root-level cameras (not parented to other objects) will be grouped. Default is False.
                hide_group (bool, optional): If True, the newly created group will be hidden. Default is False.

        Returns:
                str: The created group node containing the cameras.
        """
        if cmds.objExists(name):
            cmds.error(f"Group '{name}' already exists.")
            return

        # Create the group and set its visibility
        group = cmds.group(empty=True, name=name)
        cmds.setAttr(f"{group}.visibility", not hide_group)

        all_cameras = cmds.ls(type="camera", long=True) or []
        all_camera_transforms = []
        for cam in all_cameras:
            parent = NodeUtils.get_parent(cam)
            if parent:
                all_camera_transforms.append(parent)

        if root_only:
            all_camera_transforms = [
                cam
                for cam in all_camera_transforms
                if NodeUtils.get_parent(cam) is None
            ]

        # Parent cameras to the group based on the non_default flag
        for cam in all_camera_transforms:
            if non_default:
                cam_short = CoreUtils.short_name(cam)
                if cam_short not in CamUtils.DEFAULT_CAMERAS:
                    cmds.parent(cam, group)
            else:
                cmds.parent(cam, group)

        return group

    @classmethod
    def toggle_safe_frames(cls):
        """Toggle display of the film gate for the current camera."""
        camera = cls.get_current_cam()

        state = cmds.camera(camera, q=True, displayResolution=1)
        if state:
            cmds.camera(
                camera,
                edit=1,
                displayFilmGate=False,
                displayResolution=False,
                overscan=1.0,
            )
        else:
            cmds.camera(
                camera,
                edit=1,
                displayFilmGate=False,
                displayResolution=True,
                overscan=1.3,
            )

    @staticmethod
    def get_current_cam():
        """Get the currently active camera."""
        from maya.OpenMaya import MDagPath
        from maya.OpenMayaUI import M3dView

        view = M3dView.active3dView()
        cam = MDagPath()
        view.getCamera(cam)
        camPath = cam.fullPathName()
        return camPath

    @staticmethod
    @CoreUtils.undoable
    def create_camera_from_view(name="camera#"):
        """Create a new camera based on the current view."""
        # Find the current modelPanel (viewport)
        current_panel = UiUtils.get_model_panel(with_focus=True)
        if current_panel:
            camera = cmds.modelPanel(current_panel, q=1, cam=1)
            new_camera = cmds.duplicate(camera)[0]
            cmds.showHidden(new_camera)
            new_camera = cmds.rename(new_camera, name)
            return new_camera
        cmds.warning(
            "create_camera_from_view: no viewport has focus; no camera created."
        )
        return None

    @classmethod
    def _resolve_camera_shapes(cls, camera=None):
        """Coerce `camera` (name / transform / shape / list) to a list of camera *shape* nodes.

        `camera=None` resolves to the current viewport camera — the one every
        interactive helper here acts on.
        """
        shapes = []
        if camera:
            # The list, never unpacked: ``cmds.ls()`` with no names lists every
            # node, so a camera of only empty names ([""]) resolved them all.
            raw = cmds.ls(CoreUtils.as_strings(camera), long=True) or []
        else:
            current = cls.get_current_cam()
            raw = [current] if current and cmds.objExists(current) else []

        for node in raw:
            node_type = cmds.nodeType(node)
            if node_type == "camera":
                shapes.append(node)
            elif node_type == "transform":
                node_shapes = NodeUtils.get_shapes(node)
                if node_shapes and cmds.nodeType(node_shapes[0]) == "camera":
                    shapes.append(node_shapes[0])
        return shapes

    @classmethod
    def get_view_state(cls, camera=None):
        """Snapshot a camera's placement and lens clipping, for a later restore.

        The counterpart of :meth:`set_view_state` — together they let a framing
        tool return the user to exactly the view they had before it moved them.

        Parameters:
            camera (str/optional): Camera transform or shape. None -> the current
                viewport camera.

        Returns:
            dict or None: Opaque state (transform matrix, center of interest,
            tumble pivot, clip planes, orthographic width), or None when no
            camera resolves.
        """
        shapes = cls._resolve_camera_shapes(camera)
        if not shapes:
            return None
        shape = shapes[0]
        xform = NodeUtils.get_parent(shape)
        if not xform:
            return None
        return {
            "camera": shape,
            "transform": xform,
            "matrix": cmds.xform(xform, q=True, ws=True, matrix=True),
            "center_of_interest": cmds.getAttr(f"{shape}.centerOfInterest"),
            # Framing moves the pivot the tumble tool orbits in "tumble pivot"
            # mode; the view isn't back until that is too.
            "tumble_pivot": tuple(cmds.getAttr(f"{shape}.tumblePivot")[0]),
            "near_clip": cmds.getAttr(f"{shape}.nearClipPlane"),
            "far_clip": cmds.getAttr(f"{shape}.farClipPlane"),
            "ortho_width": cmds.getAttr(f"{shape}.orthographicWidth"),
        }

    @classmethod
    def set_view_state(cls, state):
        """Restore a snapshot taken by :meth:`get_view_state`.

        Locked or connected attributes are skipped rather than raising, so a
        constrained / referenced camera degrades to a partial restore — the lens
        settings still come back even when the transform itself can't move.

        Parameters:
            state (dict): A :meth:`get_view_state` result.

        Returns:
            bool: True when the camera's placement was restored.
        """
        if not state:
            return False
        xform = state.get("transform")
        if not xform or not cmds.objExists(xform):
            return False
        try:
            XformUtils.set_object_matrix(xform, state["matrix"], world=True)
            moved = True
        except RuntimeError:  # locked / constrained / referenced transform
            moved = False

        shape = state.get("camera")
        if shape and cmds.objExists(shape):
            for attr, key in (
                ("centerOfInterest", "center_of_interest"),
                ("tumblePivot", "tumble_pivot"),
                ("nearClipPlane", "near_clip"),
                ("farClipPlane", "far_clip"),
                ("orthographicWidth", "ortho_width"),
            ):
                value = state.get(key)
                if value is None:
                    continue
                try:
                    if isinstance(value, (tuple, list)):
                        cmds.setAttr(f"{shape}.{attr}", *value)
                    else:
                        cmds.setAttr(f"{shape}.{attr}", value)
                except RuntimeError:  # locked / connected attr
                    pass
        return moved

    @classmethod
    def zoom_view(cls, camera=None, factor=2.0):
        """Magnify the view about its center of interest by ``factor``.

        The step-in primitive behind framing tools: a perspective camera dollies
        toward its *world* center of interest — which stays put, as does the
        tumble pivot, so orbiting afterwards still turns around what was framed;
        an orthographic camera scales its orthographic width instead (dollying
        one only slides it toward the geometry it is looking through).

        Parameters:
            camera (str/optional): Camera transform or shape. None -> the
                current viewport camera.
            factor (float): Magnification. ``> 1`` moves in (``2`` halves the
                view distance / orthographic width), ``< 1`` backs out.

        Returns:
            float or None: The resulting view distance (perspective) or
            orthographic width, or None when no camera resolves.
        """
        shapes = cls._resolve_camera_shapes(camera)
        if not shapes or factor <= 0:
            return None
        shape = shapes[0]
        if cmds.getAttr(f"{shape}.orthographic"):
            cmds.dolly(shape, orthoScale=1.0 / factor)
            return cmds.getAttr(f"{shape}.orthographicWidth")
        distance = cmds.getAttr(f"{shape}.centerOfInterest") / factor
        # ``-absolute`` re-seats the camera at that distance along its view axis,
        # keeping the world center of interest where it is (relative dolly
        # drags the point of interest along with the camera).
        cmds.dolly(shape, absolute=True, distance=distance)
        return distance

    @classmethod
    def fit_camera_clipping(cls, objects=None, camera=None, buffer=0.25):
        """Widen a camera's clip planes until `objects` can't be clipped by them.

        Where :meth:`adjust_camera_clipping` sets planes from the whole scene,
        this fits them to what you're actually looking at, and only ever *widens*
        — a camera that already contains the objects is left alone, so it is safe
        to call on every framing.

        Parameters:
            objects (str/list/optional): What must stay unclipped. None -> the
                current selection, else all visible geometry.
            camera (str/optional): Camera transform or shape. None -> the current
                viewport camera.
            buffer (float): Slack either side, as a fraction of the objects'
                bounding-box diagonal — headroom to dolly / orbit around them
                before anything clips.

        Returns:
            tuple or None: The applied ``(near, far)``, or None when nothing
            needed changing (or no camera / geometry resolved).
        """
        shapes = cls._resolve_camera_shapes(camera)
        if not shapes:
            return None
        shape = shapes[0]
        xform = NodeUtils.get_parent(shape)
        if not xform:
            return None

        if objects is None:
            # inherit_parent_visibility: without it the helper returns every renderable
            # transform regardless of visibility, so hidden geometry would widen the planes.
            objects = cmds.ls(selection=True) or DisplayUtils.get_visible_geometry(
                inherit_parent_visibility=True
            )
        objects = CoreUtils.as_strings(objects)
        if not objects:
            return None
        try:
            bbox = cmds.exactWorldBoundingBox(objects)
        except (RuntimeError, TypeError):
            return None
        box = BoundingBox(bbox[:3], bbox[3:])

        # Depth of every bbox corner along the camera's view axis (Maya cameras
        # look down their local -Z, so depth is the negated local z).
        inverse = om.MMatrix(cmds.xform(xform, q=True, ws=True, matrix=True)).inverse()
        depths = [-(om.MPoint(c) * inverse).z for c in box.corners]
        # Slack scales with the objects' size, floored against how far away they are so a small
        # or degenerate selection (a single vertex) still gets usable headroom at any zoom.
        pad = max(box.diagonal, max(depths) * 0.1, 1e-4) * buffer

        far_target = max(depths) + pad
        # Floor the near plane to keep the depth buffer's precision usable even
        # when the camera sits inside the bounding box (negative near depth).
        near_target = max(min(depths) - pad, far_target / 1e5, 1e-3)

        current_near = cmds.getAttr(f"{shape}.nearClipPlane")
        current_far = cmds.getAttr(f"{shape}.farClipPlane")
        new_near = min(current_near, near_target)
        new_far = max(current_far, far_target)
        # Relative tolerance: the plugs store 32-bit floats, so comparing a freshly computed
        # double against the read-back value exactly would "change" them on every call.
        if ptk.are_similar(
            new_near, current_near, max(1e-6, abs(current_near) * 1e-5)
        ) and ptk.are_similar(new_far, current_far, max(1e-6, abs(current_far) * 1e-5)):
            return None

        try:
            cmds.setAttr(f"{shape}.nearClipPlane", new_near)
            cmds.setAttr(f"{shape}.farClipPlane", new_far)
        except RuntimeError:  # locked / connected attr
            return None
        return new_near, new_far

    @classmethod
    @CoreUtils.undoable
    def adjust_camera_clipping(cls, camera=None, near_clip=None, far_clip=None):
        """Adjusts the near and far clipping planes of one or multiple cameras.

        Parameters:
            camera (str/list/optional): The camera or list of cameras to adjust. If None, adjusts the current viewport camera.
            near_clip (float/str/optional): The value for the near clipping plane.
                - If None (default): Do not change.
                - If 'auto': Automatically calculated based on scene geometry.
                - If 'reset': Resets to default (0.1).
                - If float: Sets to the specific value.
            far_clip (float/str/optional): The value for the far clipping plane.
                - If None (default): Do not change.
                - If 'auto': Automatically calculated based on scene geometry.
                - If 'reset': Resets to default (10000).
                - If float: Sets to the specific value.
        """
        target_cameras = cls._resolve_camera_shapes(camera)
        if not target_cameras:
            return

        # Check if we need auto calculation
        needs_auto = (near_clip == "auto") or (far_clip == "auto")

        # Pre-calculate scene bbox if needed for auto mode
        bbox = None
        bbox_points = None

        if needs_auto:
            all_geo = cmds.ls(dag=True, geometry=True, visible=True) or []
            if not all_geo:
                all_geo = cmds.ls(dag=True, geometry=True) or []

            if all_geo:
                # bbox is [xmin, ymin, zmin, xmax, ymax, zmax]
                bbox = cmds.exactWorldBoundingBox(all_geo)
                bbox_points = BoundingBox(bbox[:3], bbox[3:]).corners

        for cam in target_cameras:
            # Only get camera position if we are doing auto calculations
            cam_pos = None
            max_dist = 0  # Distance to furthest point of bbox

            if needs_auto:
                cam_transform = NodeUtils.get_parent(cam)
                if cam_transform:
                    pos = cmds.xform(cam_transform, q=True, ws=True, t=True)
                    cam_pos = om.MVector(pos[0], pos[1], pos[2])

                if bbox_points and cam_pos is not None:
                    for pt in bbox_points:
                        d = (pt - cam_pos).length()
                        if d > max_dist:
                            max_dist = d

            # Determine Near Clip
            if near_clip is not None:
                new_near = None
                if near_clip == "reset":
                    new_near = 0.1
                elif near_clip == "auto":
                    if bbox and cam_pos is not None:
                        # Use a safe ratio of the far distance to maintain Z-buffer precision
                        # while ensuring we don't clip foreground objects excessively.
                        # Ratio of 3000 is conservative (e.g. Far=3000 -> Near=1.0)
                        # We also ensure a minimum of 0.1 (standard Maya default)
                        estimated_far = max_dist * 1.2
                        new_near = estimated_far / 3000.0
                        new_near = max(new_near, 0.1)
                    else:
                        new_near = 0.1
                elif isinstance(near_clip, (int, float)):
                    new_near = near_clip

                if new_near is not None:
                    cmds.setAttr(f"{cam}.nearClipPlane", new_near)

            # Determine Far Clip
            if far_clip is not None:
                new_far = None
                if far_clip == "reset":
                    new_far = 10000.0
                elif far_clip == "auto":
                    if bbox_points and cam_pos is not None:
                        new_far = max_dist * 1.2
                    else:
                        new_far = 10000.0
                elif isinstance(far_clip, (int, float)):
                    new_far = far_clip

                if new_far is not None:
                    cmds.setAttr(f"{cam}.farClipPlane", new_far)

    @staticmethod
    def _get_default_camera(camera_name):
        """Get the default Maya camera by name, regardless of grouping or naming.

        Parameters:
            camera_name (str): The base name of the camera ('top', 'front', 'side', 'persp')

        Returns:
            str or None: The actual camera name to use with lookThru, or None if not found
        """
        try:
            all_cameras = cmds.ls(type="camera") or []
            startup_cameras = []

            for cam in all_cameras:
                try:
                    if cmds.camera(cam, q=True, startupCamera=True):
                        startup_cameras.append(cam)
                except Exception:
                    continue

            # Find the camera that matches our desired view
            camera_map = {
                "top": ["top", "topShape"],
                "front": ["front", "frontShape"],
                "side": ["side", "sideShape"],
                "persp": ["persp", "perspShape"],
            }

            search_names = camera_map.get(camera_name, [camera_name])

            # Look for matching startup camera
            for cam in startup_cameras:
                cam_name = cam
                transform = NodeUtils.get_parent(cam)
                transform_name = transform if transform else ""

                # Check if camera shape or transform matches our search names
                for search_name in search_names:
                    if (
                        search_name in cam_name.lower()
                        or search_name in transform_name.lower()
                        or cam_name.endswith(search_name)
                        or transform_name.endswith(search_name)
                    ):
                        return cam

            # If no startup camera found, try by name existence
            for search_name in search_names:
                if cmds.objExists(search_name):
                    return search_name

        except Exception as e:
            cmds.warning(
                f"Could not search for the default camera '{camera_name}': {e}"
            )

        return None

    @classmethod
    def switch_viewport_camera(cls, camera_name):
        """Unified method to switch to a camera, creating custom ones if needed.

        Parameters:
            camera_name (str): Name of the camera to switch to

        Returns:
            str or None: The camera that was switched to, or None if switching failed
        """
        # Store initial selection to restore later
        initial_selection = cmds.ls(selection=True) or []

        # Camera configuration - simplified approach
        camera_config = {
            # Custom cameras (create if missing)
            "back": {"default": False, "view_set": "back"},
            "left": {"default": False, "view_set": "leftSide"},
            "bottom": {"default": False, "view_set": "bottom"},
        }

        # Check if it's a custom camera
        config = camera_config.get(camera_name)
        camera_used = None

        if config and not config["default"]:
            # Handle custom cameras (create if missing)
            if cmds.objExists(camera_name):
                cmds.lookThru(camera_name)
                camera_used = camera_name
            else:
                # Create the custom camera
                cam, camShape = cmds.camera()
                cmds.rename(cam, camera_name)
                cmds.lookThru(camera_name)
                cmds.hide(camera_name)
                camera_used = camera_name

                # Apply view setting if specified
                view_set = config.get("view_set")
                if view_set:
                    cmds.viewSet(**{view_set: 1})
        else:
            # Handle default Maya cameras
            default_cam = cls._get_default_camera(camera_name)
            if default_cam:
                cmds.lookThru(default_cam)
                camera_used = default_cam
            else:
                cmds.warning(f"The default camera '{camera_name}' is not in the scene.")

        # Restore initial selection
        if initial_selection:
            cmds.select(initial_selection)
        else:
            cmds.select(clear=True)

        return camera_used

    @classmethod
    def get_cameras(cls, default: bool = False) -> list:
        """The cameras a user picks from: each camera's transform, named as
        ``cmds.ls`` names it. Twin of blendertk's ``CamUtils.get_cameras`` (the
        scene's camera objects there, by name).

        Parameters:
            default: The default cameras in place of the user's own: Maya's
                startup cameras and the views the helpers here make
                (:attr:`DEFAULT_CAMERAS`, in its order).
        """
        order = {name: i for i, name in enumerate(cls.DEFAULT_CAMERAS)}
        cameras = []
        for shape in cmds.ls(type="camera", long=True) or []:
            try:
                startup = cmds.camera(shape, query=True, startupCamera=True)
            except RuntimeError:
                continue
            for name in cmds.ls(shape.rsplit("|", 1)[0]) or []:
                # By its namespace too: an asset's "ns:left" is the asset's own.
                if (startup or CoreUtils.leaf_name(name) in order) == default:
                    cameras.append(name)
        if default:
            cameras.sort(key=lambda n: order.get(CoreUtils.leaf_name(n), len(order)))
        return cameras

    #: The camera attributes a capture through another camera borrows for
    #: persp (and puts back after): its lens, film back and clipping.
    CAPTURE_ATTRS = (
        "focalLength",
        "horizontalFilmAperture",
        "verticalFilmAperture",
        "filmFit",
        "orthographic",
        "orthographicWidth",
        "nearClipPlane",
        "farClipPlane",
        "centerOfInterest",
    )

    @staticmethod
    def capture_view(
        objects: Optional[List[str]] = None,
        camera: Optional[str] = None,
        width: int = 960,
        height: int = 540,
    ) -> str:
        """An image of the scene as a viewport shows it: a hardware render of
        the current frame to a PNG in pythontk's temp root, with the scene left
        as it was (the persp camera, the selection, the render settings, the
        undo queue and the unsaved-changes flag). It needs no window, so it
        works in mayapy. Twin of blendertk's ``CamUtils.capture_view`` (a
        Workbench render there).

        Its colors are the display's: the render (``ogsRender``, Viewport 2.0
        as a playblast draws it, pixel for pixel) writes through the scene's
        view transform, which a playblast to an image leaves out (it writes
        the scene's linear values, darker and more saturated than the scene
        looks). With color management off the values are written as they are.

        Not ``PlayblastExporter``'s still capture
        (``MayaPlayblastHost.capture_still``): its camera override retargets a
        model panel, which a batch mayapy lacks, so there it drops the camera
        named; this aims the persp camera itself (CODE_STANDARD section 15).

        Parameters:
            objects: The objects to frame, through the persp camera's view
                (default: the whole scene). Ignored with *camera*.
            camera: A camera to look through (its transform or shape) instead.
            width: The image's width, in pixels.
            height: The image's height, in pixels.

        Returns:
            The PNG's path (the temp root sweeps it by age).

        Raises:
            ValueError: *camera* names no camera.
        """
        # By its path: a scene may hold another node of that name (an import's).
        persp = (cmds.ls("|persp") or ["persp"])[0]
        source = None
        if camera is not None:
            if not cmds.objExists(camera):
                raise ValueError(f"No camera named {camera!r}.")
            if cmds.nodeType(camera) == "camera":
                source = camera
            else:
                source = (
                    cmds.listRelatives(
                        camera, shapes=True, type="camera", fullPath=True
                    )
                    or [None]
                )[0]
            if source is None:
                raise ValueError(f"{camera!r} is no camera.")
        shape = cmds.listRelatives(persp, shapes=True, type="camera", fullPath=True)[0]
        path = ptk.TempArtifacts("view_capture", max_age_days=1).path(extension=".png")
        modified = cmds.file(query=True, modified=True)
        undo = cmds.undoInfo(query=True, stateWithoutFlush=True)
        selection = cmds.ls(selection=True, long=True) or []
        matrix = cmds.xform(persp, query=True, worldSpace=True, matrix=True)
        lens = {a: cmds.getAttr(f"{shape}.{a}") for a in CamUtils.CAPTURE_ATTRS}
        render = {a: cmds.getAttr(f"defaultRenderGlobals.{a}") for a in ("imageFilePrefix", "imageFormat")}
        managed = cmds.colorManagementPrefs(query=True, cmEnabled=True)
        output = {
            flag: cmds.colorManagementPrefs(query=True, outputTarget="renderer", **{flag: True})
            for flag in ("outputTransformEnabled", "outputUseViewTransform")
        }
        # Once two cameras are renderable Maya names a render by its camera
        # (``<camera>/<name>``): the absolute name below becomes one under the
        # project's images folder, so no image is written and a folder is left
        # in the project. The other cameras sit out this one render.
        others = [
            other
            for other in cmds.ls(type="camera", long=True) or []
            if other != shape and cmds.getAttr(f"{other}.renderable")
        ]
        cmds.undoInfo(stateWithoutFlush=False)  # a read: nothing to undo
        try:
            for other in others:
                cmds.setAttr(f"{other}.renderable", False)
            if source is not None:
                owner = cmds.listRelatives(source, parent=True, fullPath=True)[0]
                XformUtils.set_object_matrix(persp, XformUtils.get_object_matrix(owner, world=True), world=True)
                for attr in CamUtils.CAPTURE_ATTRS:
                    cmds.setAttr(f"{shape}.{attr}", cmds.getAttr(f"{source}.{attr}"))
            elif objects:
                cmds.select(objects, replace=True)
                cmds.viewFit(persp, fitFactor=0.9)
            else:
                cmds.viewFit(persp, allObjects=True, fitFactor=0.9)
            # The render names its file by the scene's render settings: an
            # absolute prefix puts it in the temp root, never the project's.
            cmds.setAttr(
                "defaultRenderGlobals.imageFilePrefix",
                os.path.splitext(path)[0].replace("\\", "/"),
                type="string",
            )
            cmds.setAttr("defaultRenderGlobals.imageFormat", 32)  # PNG
            if managed:
                for flag in output:
                    cmds.colorManagementPrefs(edit=True, outputTarget="renderer", **{flag: True})
            written = cmds.ogsRender(
                camera=persp,
                width=int(width),
                height=int(height),
                currentFrame=True,
                noRenderView=True,
            )
            if not written or not os.path.isfile(written):
                raise RuntimeError("Maya's hardware render wrote no image.")
            if not ptk.FileUtils.is_same_file(written, path):
                ptk.FileUtils.replace_file(written, path)  # a scene set to render frames numbers the file
        finally:
            # Each put back on its own: one that fails (a locked attribute)
            # never keeps the undo queue off or the scene marked changed.
            restores = [
                lambda: XformUtils.set_object_matrix(persp, matrix, world=True),
                lambda: cmds.setAttr(
                    "defaultRenderGlobals.imageFilePrefix", render["imageFilePrefix"] or "", type="string"
                ),
                lambda: cmds.setAttr("defaultRenderGlobals.imageFormat", render["imageFormat"]),
            ]
            restores += [
                lambda f=flag, v=value: cmds.colorManagementPrefs(edit=True, outputTarget="renderer", **{f: v})
                for flag, value in output.items()
            ]
            restores += [
                lambda a=attr, v=value: cmds.setAttr(f"{shape}.{a}", v)
                for attr, value in lens.items()
            ]
            restores += [lambda c=other: cmds.setAttr(f"{c}.renderable", True) for other in others]
            restores += [
                lambda: (
                    cmds.select(selection, replace=True)
                    if selection
                    else cmds.select(clear=True)
                ),
                lambda: cmds.undoInfo(stateWithoutFlush=undo),
                lambda: cmds.file(modified=modified),
            ]
            for restore in restores:
                try:
                    restore()
                except Exception as exc:
                    cmds.warning(
                        f"capture_view: could not put the scene back as it was: {exc}"
                    )
        return path

    @staticmethod
    @CoreUtils.undoable
    def create_camera(focal_length: float = 35.0) -> str:
        """Create a camera with *focal_length* (mm), selected. Twin of blendertk's
        ``CamUtils.create_camera`` (Blender's Add > Camera there). One undo step.

        Returns:
            str: The new camera's transform.
        """
        transform, _shape = cmds.camera(focalLength=focal_length)
        cmds.select(transform, replace=True)
        return transform

    @staticmethod
    @CoreUtils.undoable
    def look_through(camera: str, select: bool = False) -> str:
        """Look through *camera* in the active viewport (``lookThru``), selecting
        it first when *select*. Twin of blendertk's ``CamUtils.look_through``
        (the scene camera, in camera view, there).

        Returns:
            str: *camera*.

        Raises:
            ValueError: No such camera.
        """
        if not camera or not cmds.objExists(camera):
            raise ValueError(f"No camera named {camera!r}.")
        if select:
            cmds.select(camera, replace=True)
        cmds.lookThru(camera)
        return camera

    @staticmethod
    @CoreUtils.undoable
    def align_view_to_selection() -> list:
        """Look along the selected polygon's normal and frame the selection
        (``AlignCameraToPolygon``) through the hidden orthographic ``alignToPoly``
        camera, made on first use and reused after. Twin of blendertk's
        ``CamUtils.align_view_to_selection`` (Align View to Active there). One
        undo step.

        Returns:
            list: The selection it aligned to; ``[]`` with nothing selected.
        """
        import maya.mel as mel  # this path only; the module top imports cmds / om

        selection = cmds.ls(selection=True) or []
        if not selection:
            return []
        if not cmds.objExists("alignToPoly"):
            camera = cmds.camera()[0]
            cmds.hide(camera)
            cmds.rename(camera, "alignToPoly")
            cmds.select(selection, replace=True)  # making the camera selected it
        if not cmds.camera("alignToPoly", query=True, orthographic=True):
            cmds.viewPlace("alignToPoly", ortho=True)
        cmds.lookThru("alignToPoly")
        mel.eval("AlignCameraToPolygon")
        cmds.viewFit(fitFactor=5.0)
        return selection

    #: :meth:`navigate_view` modes -> Maya's camera tool contexts (View > Camera Tools).
    _NAV_CONTEXTS = {
        "ORBIT": "tumbleContext",
        "DOLLY": "dollyContext",
        "TRACK": "trackContext",
        "ROLL": "rollContext",
    }

    @classmethod
    def navigate_view(cls, mode: str = "ORBIT") -> bool:
        """Arm Maya's interactive camera tool for *mode*: drag in a view to orbit
        (Tumble), dolly, track or roll it. Twin of blendertk's
        ``CamUtils.navigate_view`` (a modal drag operator there: Blender has no
        armable navigation tool).

        Parameters:
            mode (str): ``"ORBIT"``, ``"DOLLY"``, ``"TRACK"`` or ``"ROLL"``.

        Returns:
            bool: True once the tool is active.

        Raises:
            ValueError: An unknown mode.
            RuntimeError: Maya refused the tool (batch has no camera tools).
        """
        context = cls._NAV_CONTEXTS.get(str(mode).upper())
        if context is None:
            raise ValueError(
                f"mode must be one of {', '.join(cls._NAV_CONTEXTS)}, not {mode!r}."
            )
        cmds.setToolTo(context)
        return True


# --------------------------------------------------------------------------------------------

if __name__ == "__main__":
    pass

# --------------------------------------------------------------------------------------------
# Notes
# --------------------------------------------------------------------------------------------
