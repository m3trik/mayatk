# !/usr/bin/python
# coding=utf-8
import contextlib
import logging
import os
import traceback
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple, Union

try:
    import maya.cmds as cmds
except Exception:
    cmds = None
import pythontk as ptk


# ---------------------------------------------------------------------------
# String-node helpers.  Nodes are plain cmds name strings everywhere in this
# module; anything that renames or reparents a node invalidates the string,
# so mutation flows track nodes by UUID (`_uuid_of` / `_node_from_uuid`).
# ---------------------------------------------------------------------------


# From mayatk package
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.env_utils.namespace_sandbox import NamespaceSandbox
from mayatk.env_utils._reference_file import ReferenceFile, ReferenceNode
from mayatk.env_utils.scene_import import SceneImport
from mayatk.env_utils.hierarchy_sync._replaced_objects import ReplacedObjects
from mayatk.cam_utils._cam_utils import CamUtils
from mayatk.display_utils.color_id import ColorUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils.data_nodes import DataNodes


# ---------------------------------------------------------------------------
# Node name utilities (module-level functions, no class wrapper needed)
# ---------------------------------------------------------------------------

# Centralized in CamUtils — keep a module alias for backward compatibility.
MAYA_DEFAULT_CAMERAS = CamUtils.DEFAULT_CAMERAS


# ---------------------------------------------------------------------------
# Node filtering utilities (module-level functions)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Shared rename helper (used by ObjectSwapper methods)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# HierarchyMapBuilder — uses maya.cmds for fast traversal
# ---------------------------------------------------------------------------


class HierarchyMapBuilder:
    """Builds hierarchy path maps for Maya transforms.

    Uses ``maya.cmds`` internally for significantly faster scene traversal
    compared to using object wrappers, while still returning node names in the resulting map
    so that downstream consumers keep working unchanged.
    """

    @staticmethod
    def build_path_map(
        root,
        exclude_namespace_prefixes: List[str] = None,
        strip_namespaces: bool = False,
    ) -> Dict[str, Any]:
        """Build a mapping of hierarchical paths to transform nodes.

        Args:
            root: ``"SCENE_WIDE_MODE"`` sentinel or a transform root node.
            exclude_namespace_prefixes: namespace prefixes to skip.
            strip_namespaces: if True, strip namespace prefixes from stored
                component names.
        """
        # First pass: traverse with cmds (strings only).
        key_to_long: Dict[str, str] = {}
        exclude_ns = exclude_namespace_prefixes or []

        def _should_exclude(short_name: str) -> bool:
            for ns in exclude_ns:
                if short_name.startswith(ns + ":"):
                    return True
            return False

        def _traverse(start_path: str, start_parent_key: str = ""):
            # Iterative walk — deep hierarchies must not hit Python's
            # recursion limit.
            stack = [(start_path, start_parent_key)]
            while stack:
                long_path, parent_key = stack.pop()
                short_name = long_path.rsplit("|", 1)[-1]
                if _should_exclude(short_name):
                    continue
                comp = HierarchySync.format_component(short_name, strip_namespaces)
                current_key = f"{parent_key}|{comp}" if parent_key else comp
                key_to_long[current_key] = long_path
                children = cmds.listRelatives(
                    long_path, children=True, fullPath=True, type="transform"
                )
                if children:
                    for child_path in children:
                        stack.append((child_path, current_key))

        if root == "SCENE_WIDE_MODE":
            assemblies = cmds.ls(assemblies=True, long=True)
            for asm in cmds.ls(assemblies, type="transform", long=True):
                _traverse(asm)
        else:
            _traverse(_HierarchySyncInternal._full_path(root))

        # Second pass: validate long paths still exist; values are now strings.
        if not key_to_long:
            return {}
        long_paths = list(key_to_long.values())
        valid = set(cmds.ls(long_paths, long=True) or [])

        path_map: Dict[str, Any] = {}
        for key, long_path in key_to_long.items():
            if long_path in valid:
                path_map[key] = long_path

        return path_map

    @staticmethod
    def build_path_map_from_nodes(
        nodes: List[Any], strip_namespaces: bool = False
    ) -> Dict[str, Any]:
        """Build a path map from an arbitrary list of transforms: names, or a
        reference file's :class:`ReferenceNode`.

        Root nodes are inferred as those whose parent is not in the set.
        Values are the nodes' full paths.
        """
        keys: Dict[str, str] = {}
        paths = map(_HierarchySyncInternal._full_path, nodes)
        for path in sorted(paths, key=lambda path: path.count("|")):
            above, _, name = path.rpartition("|")
            comp = HierarchySync.format_component(name, strip_namespaces)
            keys[path] = f"{keys[above]}|{comp}" if above in keys else comp
        return {key: path for path, key in keys.items()}


class MayaObjectMatcher(ptk.LoggingMixin):
    """Maya-specific object matching with fuzzy logic and container searches."""

    def __init__(self, import_manager, fuzzy_matching: bool = True):
        super().__init__()
        self.import_manager = import_manager
        self.fuzzy_matching = fuzzy_matching
        #: The targets the last :meth:`find_matches` found nothing for.
        self.unmatched: List[str] = []

    def find_matches(
        self,
        target_objects: List[str],
        imported_transforms: List,
        dry_run: bool = False,
    ) -> Tuple[List, Dict]:
        """Find the nodes *target_objects* name.

        Parameters:
            target_objects: What to find. A path (it has a ``|``; the leading
                one may be left out) is a full one: the node there, else the one
                there with namespaces ignored, or no match. A bare name is every
                node that has it, namespaces ignored, else, with
                :attr:`fuzzy_matching`, the one named most like it.
            imported_transforms: The nodes to find them in: a reference file's
                (:class:`ReferenceNode`), or the scene's.
            dry_run: Say so in the log.

        Returns:
            ``(found_objects, fuzzy_match_map)``: each node once, and the name
            asked for by the node a fuzzy match gave. What had no match is in
            :attr:`unmatched`.
        """
        self.unmatched = []
        found_objects: List[Any] = []
        fuzzy_match_map: Dict[Any, str] = {}
        log_prefix = "[DRY-RUN] " if dry_run else ""

        # Pre-built indices for O(1) exact lookups.
        name_to_nodes: Dict[str, List[Any]] = {}
        place_to_nodes: Dict[str, List[Any]] = {}
        path_to_nodes: Dict[str, List[Any]] = {}
        by_place = any("|" in target for target in target_objects)
        for node in imported_transforms:
            clean = HierarchySync.get_clean_node_name(node)
            name_to_nodes.setdefault(clean, []).append(node)
            if by_place:
                path = _HierarchySyncInternal._full_path(node)
                place = HierarchySync.clean_hierarchy_path(path)
                place_to_nodes.setdefault(place, []).append(node)
                path_to_nodes.setdefault(path, []).append(node)

        for target in target_objects:
            if "|" in target:
                path = "|" + target.lstrip("|")
                place = HierarchySync.clean_hierarchy_path(path)
                exact_matches = path_to_nodes.get(path) or place_to_nodes.get(place)
                if not exact_matches:
                    self.unmatched.append(target)
                    continue
            else:
                target_name = HierarchySync.get_clean_node_name_from_string(target)
                exact_matches = name_to_nodes.get(target_name, [])
            if exact_matches:
                found_objects.extend(exact_matches)
                self.logger.notice(f"{log_prefix}Exact match found: {target}")
                continue

            # Log debug info about why exact match failed
            self._log_debug_info(target_name, name_to_nodes, dry_run)

            match_result = self.fuzzy_matching and self._find_fuzzy_match(
                target_name, name_to_nodes, dry_run
            )
            if not match_result:
                self.unmatched.append(target)
                continue
            matching_node, fuzzy_target_name = match_result
            found_objects.append(matching_node)
            fuzzy_match_map[matching_node] = fuzzy_target_name

        return list(dict.fromkeys(found_objects)), fuzzy_match_map

    def _find_fuzzy_match(
        self,
        target_name: str,
        name_to_nodes: Dict[str, List[Any]],
        dry_run: bool = False,
    ) -> Optional[Tuple[Any, str]]:
        """Find fuzzy match for target object using pre-built name index."""
        if cmds.objExists(target_name):
            log_prefix = "[DRY-RUN] " if dry_run else ""
            self.logger.debug(
                f"{log_prefix}Target '{target_name}' exists in current scene - will attempt fuzzy match for replacement"
            )

        import_names = list(name_to_nodes.keys())

        # Try fuzzy matching with standard threshold
        matches = ptk.FuzzyMatcher.find_all_matches(
            [target_name], import_names, score_threshold=0.7
        )

        log_prefix = "[DRY-RUN] " if dry_run else ""
        self.logger.debug(
            f"{log_prefix}Fuzzy matching for '{target_name}' with threshold 0.7: {len(matches)} matches found"
        )

        if matches and target_name in matches:
            matched_name, score = matches[target_name]
            nodes = name_to_nodes.get(matched_name)
            if nodes:
                self.logger.notice(
                    f"{log_prefix}Fuzzy match: '{target_name}' -> '{matched_name}' (score: {score:.2f})"
                )
                return nodes[0], target_name

        return None

    def _log_debug_info(
        self,
        target_name: str,
        name_to_nodes: Dict[str, List[Any]],
        dry_run: bool = False,
    ):
        """Log debug information for matching process."""
        log_prefix = "[DRY-RUN] " if dry_run else ""
        self.logger.debug(
            f"{log_prefix}No exact match for '{target_name}' in imported objects: {list(name_to_nodes.keys())}"
        )


class _HierarchySyncInternal(object):
    """Internal helpers for HierarchySync."""

    @staticmethod
    def _full_path(node) -> str:
        """Longest DAG path for *node* (falls back to ``str(node)`` if gone)."""
        if node is None:
            return ""
        if isinstance(node, ReferenceNode):
            return node
        s = str(node)
        long_paths = cmds.ls(s, long=True) or [s]
        return long_paths[0]

    @staticmethod
    def _shape_types(node) -> List[str]:
        """The node types of the shapes on *node*, of the scene or of a reference
        file, each once, sorted."""
        if isinstance(node, ReferenceNode):
            return sorted(node.shapes)
        path = _HierarchySyncInternal._full_path(node)
        shapes = cmds.listRelatives(path, shapes=True, fullPath=True) or []
        return sorted({cmds.nodeType(shape) for shape in shapes})

    @staticmethod
    def _node_name(node) -> str:
        """Leaf name (namespace kept) of a node string."""
        if node is None:
            return ""
        return str(node).split("|")[-1]

    @staticmethod
    def _rename(node, new_name) -> str:
        """Rename a node string; returns the resulting name."""
        return cmds.rename(str(node), new_name)

    @staticmethod
    def _uuid_of(node) -> Optional[str]:
        """UUID of *node*, or None if it doesn't resolve to exactly one node."""
        found = cmds.ls(str(node), uuid=True) or []
        return found[0] if len(found) == 1 else None

    @staticmethod
    def _node_from_uuid(uuid: Optional[str]) -> Optional[str]:
        """Current long path of the node with *uuid*, or None."""
        if not uuid:
            return None
        found = cmds.ls(uuid, long=True) or []
        return found[0] if found else None

    @staticmethod
    def _rename_node_removing_namespace(
        node, allow_maya_auto_rename: bool = False, logger=None
    ):
        """Rename a single *node* by stripping its namespace prefix.

        If *allow_maya_auto_rename* is True Maya will resolve conflicts automatically.
        Otherwise a ``_1``, ``_2`` … suffix is appended manually.
        """
        try:
            current_name = str(node).split("|")[-1]
            if ":" not in current_name:
                return  # nothing to strip
            clean_name = current_name.split(":")[-1]

            if allow_maya_auto_rename:
                try:
                    final_name = _HierarchySyncInternal._rename(node, clean_name)
                    if logger and final_name != clean_name:
                        logger.debug(
                            f"Maya auto-renamed {current_name} -> {final_name}"
                        )
                except RuntimeError as e:
                    if logger:
                        logger.debug(f"Maya auto-rename failed for {current_name}: {e}")
            else:
                # A DAG node's name need only differ from its siblings'.
                path = _HierarchySyncInternal._full_path(node)
                place = path[: path.rfind("|") + 1] + clean_name
                if (
                    not cmds.objExists(place)
                    or _HierarchySyncInternal._full_path(place) == path
                ):
                    _HierarchySyncInternal._rename(node, clean_name)
                else:
                    counter = 1
                    unique_name = f"{clean_name}_{counter}"
                    while cmds.objExists(unique_name):
                        counter += 1
                        unique_name = f"{clean_name}_{counter}"
                    _HierarchySyncInternal._rename(node, unique_name)
                    if logger:
                        logger.debug(
                            f"Renamed {current_name} -> {unique_name} (conflict)"
                        )
        except RuntimeError as e:
            if logger:
                logger.debug(f"Could not rename {node}: {e}")


class HierarchySync(ptk.LoggingMixin, _HierarchySyncInternal):
    """Core hierarchy analysis and repair manager."""

    def __init__(
        self,
        import_manager: Optional[NamespaceSandbox] = None,
        fuzzy_matching: bool = True,
        dry_run: bool = True,
    ):
        super().__init__()
        self.dry_run = dry_run
        self.fuzzy_matching = fuzzy_matching
        self.import_manager = import_manager

        # Initialize state
        self.current_scene_path_map: Dict[str, Any] = {}
        self.reference_scene_path_map: Dict[str, Any] = {}
        self.differences: Dict[str, Any] = {}
        self.missing_objects: List[str] = []
        self.extra_objects: List[str] = []

        # Reverse mappings: cleaned_path → raw_path (populated by analyze_hierarchies)
        self.clean_to_raw_current: Dict[str, str] = {}
        self.clean_to_raw_reference: Dict[str, str] = {}

        # Cleaned paths that collapse onto more than one raw path (namespace
        # stripping collisions).  Repairs refuse to resolve these — acting on
        # an arbitrary pick could modify the wrong node.
        self._ambiguous_clean_current: set = set()
        self._ambiguous_clean_reference: set = set()

    def analyze_hierarchies(
        self,
        current_tree_root=None,
        reference_tree_root=None,
        reference_objects: List = None,
        filter_meshes: bool = True,
        filter_cameras: bool = False,
        filter_lights: bool = False,
        inc_names: Optional[List[str]] = None,
        exc_names: Optional[List[str]] = None,
        inc_types: Optional[List[str]] = None,
        exc_types: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Analyze differences between current and reference hierarchies.

        *reference_objects* are a reference file's (:class:`ReferenceNode`), or
        objects in the scene: then nothing in their namespaces is the current
        hierarchy's."""
        try:
            ref_namespaces: List[str] = []
            if reference_objects:
                # Derive namespaces from imported reference objects
                ref_namespaces = sorted(
                    {
                        str(n).split("|")[-1].split(":")[0]
                        for n in reference_objects
                        if ":" in str(n).split("|")[-1]
                        and not isinstance(n, ReferenceNode)
                    }
                )
                if ref_namespaces:
                    self.logger.debug(
                        f"Reference namespaces detected: {', '.join(ref_namespaces)}"
                    )

            # Build current scene path map EXCLUDING reference namespaces (raw, keep namespaces)
            self.current_scene_path_map = HierarchyMapBuilder.build_path_map(
                current_tree_root or "SCENE_WIDE_MODE",
                exclude_namespace_prefixes=ref_namespaces,
                strip_namespaces=False,
            )

            self.logger.progress(
                f"Built current scene path map: {len(self.current_scene_path_map)} paths"
            )

            # Build reference map strictly from the reference's objects (keeps namespaces)
            if reference_objects:
                self.reference_scene_path_map = (
                    HierarchyMapBuilder.build_path_map_from_nodes(
                        reference_objects, strip_namespaces=False
                    )
                )
            else:
                # Fallback to scene-wide if no reference provided
                self.reference_scene_path_map = HierarchyMapBuilder.build_path_map(
                    reference_tree_root or "SCENE_WIDE_MODE",
                    strip_namespaces=False,
                )

            self.logger.progress(
                f"Built reference path map: {len(self.reference_scene_path_map)} paths"
            )

            # Single-pass filtering: cameras + type filters in one iteration per map.
            exclude_types: List[str] = []
            if filter_meshes:
                exclude_types.append("mesh")
            if filter_cameras:
                exclude_types.append("camera")
            if filter_lights:
                exclude_types.append("light")

            for attr in ("current_scene_path_map", "reference_scene_path_map"):
                pmap = getattr(self, attr)
                filtered: Dict[str, Any] = {}
                for path, node in pmap.items():
                    if HierarchySync.is_default_maya_camera(path, node):
                        continue
                    if exclude_types:
                        if not HierarchySync.should_keep_node_by_type(
                            node, exclude_types, exclude=True
                        ):
                            continue
                    filtered[path] = node
                setattr(self, attr, filtered)

            self.logger.debug(
                f"Filtering done — current: {len(self.current_scene_path_map)}, "
                f"reference: {len(self.reference_scene_path_map)}"
            )

            # Prepare cleaned versions (strip namespaces per component) for comparison
            current_paths_raw = set(self.current_scene_path_map.keys())
            reference_paths_raw = set(self.reference_scene_path_map.keys())

            cleaned_current_paths = {
                HierarchySync.clean_hierarchy_path(p) for p in current_paths_raw
            }
            cleaned_reference_paths = {
                HierarchySync.clean_hierarchy_path(p) for p in reference_paths_raw
            }

            # Differences
            # Simple 1:1 cleaned path comparison (strict). Fuzzy handling occurs elsewhere.
            self.missing_objects = sorted(
                cleaned_reference_paths - cleaned_current_paths
            )
            self.extra_objects = sorted(cleaned_current_paths - cleaned_reference_paths)

            # Optional name pattern filtering (shell-style) using pythontk filter_list util
            if inc_names or exc_names:
                try:
                    patterns_inc = [p for p in (inc_names or []) if p]
                    patterns_exc = [p for p in (exc_names or []) if p]
                    if patterns_inc or patterns_exc:
                        before_missing = len(self.missing_objects)
                        before_extra = len(self.extra_objects)
                        self.missing_objects = ptk.filter_list(
                            self.missing_objects,
                            inc=patterns_inc or None,
                            exc=patterns_exc or None,
                        )
                        self.extra_objects = ptk.filter_list(
                            self.extra_objects,
                            inc=patterns_inc or None,
                            exc=patterns_exc or None,
                        )
                        self.logger.debug(
                            f"Applied name filters inc={patterns_inc} exc={patterns_exc} -> missing {before_missing}->{len(self.missing_objects)} extra {before_extra}->{len(self.extra_objects)}"
                        )
                except Exception as filt_err:
                    self.logger.warning(f"Name filtering failed: {filt_err}")

            # Optional type-based filtering (operates on diff lists)
            if inc_types or exc_types:
                try:
                    type_inc = [t for t in (inc_types or []) if t]
                    type_exc = [t for t in (exc_types or []) if t]
                    if type_inc or type_exc:
                        # Build cleaned-path -> shape type set maps for both sides
                        def build_type_map(path_map):
                            result = {}
                            for raw_path, node in path_map.items():
                                cleaned = HierarchySync.clean_hierarchy_path(raw_path)
                                try:
                                    stypes = self._shape_types(node) or ["transform"]
                                except Exception:
                                    stypes = ["unknown"]
                                # merge (handles namespace-collapsed duplicates)
                                result.setdefault(cleaned, set()).update(stypes)
                            return {k: sorted(v) for k, v in result.items()}

                        current_type_map = build_type_map(self.current_scene_path_map)
                        reference_type_map = build_type_map(
                            self.reference_scene_path_map
                        )

                        def map_missing(p):
                            return ",".join(reference_type_map.get(p, []))

                        def map_extra(p):
                            return ",".join(current_type_map.get(p, []))

                        before_missing_t = len(self.missing_objects)
                        before_extra_t = len(self.extra_objects)
                        self.missing_objects = ptk.filter_list(
                            self.missing_objects,
                            inc=type_inc or None,
                            exc=type_exc or None,
                            map_func=map_missing,
                            check_unmapped=True,
                        )
                        self.extra_objects = ptk.filter_list(
                            self.extra_objects,
                            inc=type_inc or None,
                            exc=type_exc or None,
                            map_func=map_extra,
                            check_unmapped=True,
                        )
                        self.logger.debug(
                            f"Applied type filters inc={type_inc} exc={type_exc} -> missing {before_missing_t}->{len(self.missing_objects)} extra {before_extra_t}->{len(self.extra_objects)}"
                        )
                except Exception as type_filt_err:
                    self.logger.warning(f"Type filtering failed: {type_filt_err}")

            self.log_table(
                data=[
                    ["Current paths", str(len(cleaned_current_paths))],
                    ["Reference paths", str(len(cleaned_reference_paths))],
                    ["Missing", str(len(self.missing_objects))],
                    ["Extra", str(len(self.extra_objects))],
                ],
                headers=["Metric", "Count"],
                title="PATH COMPARISON",
            )

            # Debug final differences
            self.logger.debug(
                f"[RESULT] Missing objects (sample): {self.missing_objects[:5]}"
            )
            self.logger.debug(
                f"[RESULT] Extra objects (sample): {self.extra_objects[:5]}"
            )

            # ── Build reverse mapping: cleaned_path → raw_path ──
            # Track collisions (two raw paths collapsing onto one cleaned
            # path) — resolving those would be a coin flip, so repairs
            # refuse them via _resolve_node.
            self.clean_to_raw_current = {}
            self._ambiguous_clean_current = set()
            for raw_path in current_paths_raw:
                cleaned = HierarchySync.clean_hierarchy_path(raw_path)
                if cleaned in self.clean_to_raw_current:
                    self._ambiguous_clean_current.add(cleaned)
                else:
                    self.clean_to_raw_current[cleaned] = raw_path
            if self._ambiguous_clean_current:
                self.logger.warning(
                    f"{len(self._ambiguous_clean_current)} cleaned path(s) are "
                    f"ambiguous after namespace stripping — repairs will skip "
                    f"them (e.g. {sorted(self._ambiguous_clean_current)[0]})"
                )

            self.clean_to_raw_reference = {}
            self._ambiguous_clean_reference = set()
            for raw_path in reference_paths_raw:
                cleaned = HierarchySync.clean_hierarchy_path(raw_path)
                if cleaned in self.clean_to_raw_reference:
                    self._ambiguous_clean_reference.add(cleaned)
                else:
                    self.clean_to_raw_reference[cleaned] = raw_path

            # ── Pair off what moved or was renamed ──
            # What is left is truly missing or truly extra.
            self.differences = ptk.HierarchyAnalyzer.pair_differences(
                self.missing_objects,
                self.extra_objects,
                fuzzy=self.fuzzy_matching,
                compatible=self._reparent_pair_compatible,
            )
            self.missing_objects = self.differences["missing"]
            self.extra_objects = self.differences["extra"]

            self.log_table(
                data=[
                    ["Truly missing", str(len(self.missing_objects))],
                    ["Truly extra", str(len(self.extra_objects))],
                    ["Reparented", str(self.differences["total_reparented"])],
                    ["Fuzzy renamed", str(self.differences["total_fuzzy"])],
                ],
                headers=["Category", "Count"],
                title="DIFF CATEGORIES",
            )

            return self.differences

        except Exception as e:
            self.logger.error(f"Failed to analyze hierarchies: {e}")
            # Reset state so later repair calls can't act on a half-built or
            # stale diff from a previous run.
            self.differences = {}
            self.missing_objects = []
            self.extra_objects = []
            self.clean_to_raw_current = {}
            self.clean_to_raw_reference = {}
            self._ambiguous_clean_current = set()
            self._ambiguous_clean_reference = set()
            return {}

    def _reparent_pair_compatible(self, reference_path: str, current_path: str) -> bool:
        """Whether two leaf-name-matched nodes carry the same shape types: Maya's
        veto for a move (``ptk.HierarchyAnalyzer.pair_differences``). Leaf-name
        identity alone can pair a genuinely-missing mesh with a new empty group
        that happens to share the name.

        Returns True when the pairing looks legitimate (same sorted set of
        shape node types, or either side cannot be resolved — benefit of
        the doubt for injected/test path maps).
        """
        try:
            ref_node = self._resolve_node(reference_path, source="reference")
            cur_node = self._resolve_node(current_path, source="current")
            if not ref_node or not cur_node:
                return True
            if self._shape_types(ref_node) == self._shape_types(cur_node):
                return True
            self.logger.debug(
                f"Reparent pairing rejected for "
                f"'{reference_path.rsplit('|', 1)[-1]}' (shape types differ)"
            )
            return False
        except Exception:
            return True

    # ------------------------------------------------------------------ #
    # Hierarchy repair methods (operate on results from analyze_hierarchies)
    # ------------------------------------------------------------------ #

    def _resolve_node(self, cleaned_path: str, source: str = "current"):
        """Resolve a cleaned diff path to a live node name.

        Args:
            cleaned_path: Namespace-stripped hierarchy path from the diff.
            source: ``"current"`` or ``"reference"`` — which path map to look up.

        Returns:
            Transform node name, or *None* if not found.
        """
        if source == "current":
            if cleaned_path in self._ambiguous_clean_current:
                self.logger.warning(
                    f"Refusing to resolve ambiguous path '{cleaned_path}' "
                    f"(multiple nodes collapse onto it after namespace stripping)"
                )
                return None
            raw = self.clean_to_raw_current.get(cleaned_path)
            path_map = self.current_scene_path_map
        else:
            if cleaned_path in self._ambiguous_clean_reference:
                self.logger.warning(
                    f"Refusing to resolve ambiguous reference path '{cleaned_path}'"
                )
                return None
            raw = self.clean_to_raw_reference.get(cleaned_path)
            path_map = self.reference_scene_path_map

        if raw and raw in path_map:
            node = path_map[raw]
            # The scene's are name strings; validate they still resolve.
            try:
                if isinstance(node, ReferenceNode) or cmds.objExists(str(node)):
                    return node
            except Exception:
                pass

        # Fallback: the recorded raw path may be stale (an earlier repair
        # pass renamed a namespace or sibling) — re-locate the node in the
        # live scene by its cleaned path.
        if source == "current":
            return self._resolve_by_cleaned_path(cleaned_path)
        return None

    @staticmethod
    def _resolve_by_cleaned_path(cleaned_path: str) -> Optional[str]:
        """Locate a live transform whose namespace-stripped full path equals
        *cleaned_path*.  Returns the long path on a unique match, else None.
        """
        try:
            leaf = cleaned_path.rsplit("|", 1)[-1]
            candidates = list(cmds.ls(leaf, long=True, type="transform") or [])
            candidates += list(cmds.ls(f"*:{leaf}", long=True, type="transform") or [])
            matches = [
                c
                for c in dict.fromkeys(candidates)
                if HierarchySync.clean_hierarchy_path(c.lstrip("|")) == cleaned_path
            ]
            return matches[0] if len(matches) == 1 else None
        except Exception:
            return None

    @staticmethod
    def _ensure_parent_chain(path: str, tag_stubs: bool = True):
        """Create any missing intermediate transforms for *path* and return the
        immediate parent node (or *None* for root-level items).

        *path* is a pipe-separated cleaned hierarchy path, e.g.
        ``GRP_A|GRP_B|LEAF``.  For this example the method ensures ``GRP_A``
        and ``GRP_B`` exist and returns the node name for ``GRP_B``.

        Uses parent-relative child lookups to correctly handle duplicate
        names at different hierarchy levels (e.g. ``A|A|A``).

        Args:
            path: Cleaned hierarchy path.
            tag_stubs: When True (default), newly created intermediates are
                finalized as protected stub transforms (tagged/colored/
                locked).  Pass False for plain transforms — e.g. parent
                chains rebuilt for pulled objects, which the user owns.
        """
        parts = path.split("|")
        if len(parts) <= 1:
            return None  # root-level, no parent needed

        current_parent = None
        for component in parts[:-1]:  # everything except the leaf
            if current_parent is not None:
                # Look for component as a direct child of current_parent
                parent_long = cmds.ls(str(current_parent), l=True)[0]
                children = (
                    cmds.listRelatives(
                        parent_long,
                        children=True,
                        fullPath=True,
                        type="transform",
                    )
                    or []
                )
                match = None
                for c in children:
                    if c.rsplit("|", 1)[-1] == component:
                        match = c
                        break
                if match:
                    current_parent = match
                else:
                    # Create directly under the parent — creating at world
                    # root first invites Maya's auto-suffix when a root-level
                    # node shares the name (B → B1), silently corrupting the
                    # rebuilt chain.
                    HierarchySync._unlock_if_stub(current_parent)
                    new_grp = cmds.createNode(
                        "transform", name=component, parent=parent_long
                    )
                    HierarchySync._relock_if_stub(current_parent)
                    if tag_stubs:
                        HierarchySync._finalize_stub_node(new_grp)
                    current_parent = new_grp
            else:
                # Root level — use leading pipe for unambiguous lookup
                root_path = f"|{component}"
                if cmds.objExists(root_path):
                    current_parent = root_path
                else:
                    current_parent = cmds.createNode("transform", name=component)
                    if tag_stubs:
                        HierarchySync._finalize_stub_node(current_parent)
        return current_parent

    def create_stubs(self, paths: Optional[List[str]] = None) -> List[str]:
        """Create empty transform stubs for missing hierarchy paths.

        This makes the current scene's skeleton match the reference without
        importing actual geometry.  Each stub is an empty transform node
        parented at the correct position in the hierarchy.

        Args:
            paths: Cleaned hierarchy paths to stub.  Defaults to
                ``self.differences["missing"]``.

        Returns:
            List of created node names.
        """
        targets = paths if paths is not None else self.differences.get("missing", [])
        if not targets:
            self.logger.notice("No missing items to stub.")
            return []

        created: List[str] = []
        for cleaned_path in targets:
            leaf = cleaned_path.rsplit("|", 1)[-1]

            if self.dry_run:
                if self._hierarchy_path_exists(cleaned_path):
                    self.logger.debug(f"Stub skipped (already exists): {cleaned_path}")
                    continue
                self.logger.info(f"[DRY-RUN] Would create stub: {cleaned_path}")
                created.append(leaf)
                continue

            try:
                parent = self._ensure_parent_chain(cleaned_path)
                # Check if leaf already exists under this specific parent
                if parent is not None:
                    parent_long = cmds.ls(str(parent), l=True)[0]
                    children = (
                        cmds.listRelatives(
                            parent_long,
                            children=True,
                            fullPath=True,
                            type="transform",
                        )
                        or []
                    )
                    if any(c.rsplit("|", 1)[-1] == leaf for c in children):
                        self.logger.debug(
                            f"Stub skipped (already exists): {cleaned_path}"
                        )
                        continue
                    # Create in place — creating at world root and parenting
                    # afterwards lets Maya auto-suffix on a root-level name
                    # clash, leaving the stub with the wrong name.
                    self._unlock_if_stub(parent)
                    stub = cmds.createNode("transform", name=leaf, parent=parent_long)
                    self._relock_if_stub(parent)
                else:
                    if cmds.objExists(f"|{leaf}"):
                        self.logger.debug(
                            f"Stub skipped (already exists): {cleaned_path}"
                        )
                        continue
                    stub = cmds.createNode("transform", name=leaf)
                self._finalize_stub_node(stub)
                created.append(_HierarchySyncInternal._node_name(stub))
                self.logger.debug(
                    f"Created stub: {_HierarchySyncInternal._full_path(stub)}"
                )
            except Exception as e:
                self.logger.warning(f"Failed to create stub for {cleaned_path}: {e}")

        self.logger.result(f"Created {len(created)} stub transform(s).")
        return created

    @staticmethod
    def _hierarchy_path_exists(cleaned_path: str) -> bool:
        """Read-only check whether *cleaned_path* already exists in the scene
        (component-wise, parent-relative — duplicate names elsewhere don't
        produce false positives)."""
        current = None
        for component in cleaned_path.split("|"):
            if current is None:
                root_path = f"|{component}"
                if not cmds.objExists(root_path):
                    return False
                current = root_path
            else:
                children = (
                    cmds.listRelatives(
                        current, children=True, fullPath=True, type="transform"
                    )
                    or []
                )
                match = next(
                    (c for c in children if c.rsplit("|", 1)[-1] == component), None
                )
                if match is None:
                    return False
                current = match
        return True

    # -- stub protection -----------------------------------------------

    #: Outliner color for stub transforms (muted teal, consistent
    #: with the "informational" palette used in diff formatting).
    STUB_OUTLINER_COLOR = (0.42, 0.55, 0.62)

    #: Custom attribute name used to identify stub transforms. The string value is
    #: intentionally frozen at the pre-rename "hierarchyManager…" spelling for
    #: back-compat: existing scenes tag nodes with `.hierarchyManagerStub` and
    #: discovery relies on `*.hierarchyManagerStub` — do NOT rename to match the class.
    STUB_ATTR = "hierarchyManagerStub"

    #: Human-readable note stored on every stub node.
    STUB_NOTE = (
        "Placeholder created by Hierarchy Sync. "
        "This empty transform preserves the reference hierarchy structure. "
        "Locked to prevent accidental deletion by scene-cleanup operations."
    )

    #: What marks a stub, the first alone enough to tell one.
    _STUB_MARKS = {STUB_ATTR: True, "notes": STUB_NOTE}

    @staticmethod
    def _finalize_stub_node(node) -> None:
        """Tag, color, and lock a newly created stub transform.

        Applies:
        * A boolean ``hierarchyManagerStub`` attribute (for programmatic
          discovery via ``*.hierarchyManagerStub``).
        * A ``notes`` attribute with a human-readable explanation.
        * A teal outliner color so stubs are visually distinct.
        * A node lock so Maya's *Optimize Scene Size* cannot delete them.
        """
        name = str(node)
        try:
            # Tag ----------------------------------------------------------
            if not cmds.attributeQuery(HierarchySync.STUB_ATTR, node=name, exists=True):
                cmds.addAttr(name, ln=HierarchySync.STUB_ATTR, at="bool", dv=True)
                cmds.setAttr(f"{name}.{HierarchySync.STUB_ATTR}", True)

            # Note ---------------------------------------------------------
            if not cmds.attributeQuery("notes", node=name, exists=True):
                cmds.addAttr(name, ln="notes", dt="string")
            cmds.setAttr(f"{name}.notes", HierarchySync.STUB_NOTE, type="string")

            # Color -------------------------------------------------------
            ColorUtils.set_color_attribute(
                node,
                HierarchySync.STUB_OUTLINER_COLOR,
                attr_type="outliner",
                force=True,
            )

            # Lock ---------------------------------------------------------
            cmds.lockNode(name, lock=True)
        except Exception:
            pass  # best-effort; don't block stub creation

    @staticmethod
    def _unlock_if_stub(node) -> None:
        """Unlock *node* if it was locked by :meth:`_finalize_stub_node`.

        Call before ``cmds.delete`` or ``cmds.parent`` on a node that may be a
        locked stub.  Safe to call on any node (non-stubs are ignored).
        """
        name = str(node)
        try:
            if cmds.attributeQuery(HierarchySync.STUB_ATTR, node=name, exists=True):
                cmds.lockNode(name, lock=False)
        except Exception:
            pass

    @staticmethod
    def _relock_if_stub(node) -> None:
        """Re-lock *node* if it carries the stub attribute.

        Call after ``cmds.parent`` to restore the protection that was
        temporarily lifted by :meth:`_unlock_if_stub`.
        """
        name = str(node)
        try:
            if cmds.attributeQuery(HierarchySync.STUB_ATTR, node=name, exists=True):
                cmds.lockNode(name, lock=True)
        except Exception:
            pass

    @staticmethod
    def _node_has_animation_connections(name: str) -> bool:
        """Connection-level animation check for a single node (no recursion).

        Covers time-based/driven-key curves, constraints (child-parented OR
        connected from elsewhere), expressions, anim-layer blend nodes,
        motion paths, and pairBlend nodes.
        """
        if cmds.listConnections(name, type="animCurve", s=True, d=False):
            return True
        if cmds.listRelatives(name, type="constraint"):
            return True
        if cmds.listConnections(name, type="constraint", s=True, d=False):
            return True
        if cmds.listConnections(name, type="expression"):
            return True
        if cmds.listConnections(name, type="animBlendNodeBase"):
            return True
        if cmds.listConnections(name, type="motionPath", s=True, d=False):
            return True
        if cmds.listConnections(name, type="pairBlend", s=True, d=False):
            return True
        return False

    @staticmethod
    def _has_animation_data(node, check_descendants=False) -> bool:
        """Return True if *node* carries animation of any supported kind.

        Checks the node itself AND its shapes (keyed shape attributes such as
        camera focal length count) for:

        * Time-based and set-driven key curves (``animCurve``).
        * Constraints (``parentConstraint``, ``aimConstraint``, …) — whether
          parented under the node or connected from elsewhere.
        * Expressions.
        * Anim-layer blend nodes (``animBlendNodeBase`` subtypes).
        * Motion paths (``motionPath``) and constraint-blend ``pairBlend``\\s.

        When *check_descendants* is True the check also sweeps all
        descendants (transforms AND shapes) — useful before deleting a
        parent (the subtree would be destroyed too).

        A node that Maya cannot answer for counts as animated: every caller
        keeps what is, and a "no" would let a merge drop its keys unsaid.
        """
        try:
            name = _HierarchySyncInternal._full_path(node)
            if not cmds.objExists(name):
                return False

            if HierarchySync._node_has_animation_connections(name):
                return True
            for shape in cmds.listRelatives(name, shapes=True, fullPath=True) or []:
                if HierarchySync._node_has_animation_connections(shape):
                    return True

            if check_descendants:
                descendants = (
                    cmds.listRelatives(name, allDescendents=True, fullPath=True) or []
                )
                for desc in descendants:
                    if HierarchySync._node_has_animation_connections(desc):
                        return True
        except Exception:
            return True
        return False

    @staticmethod
    def _has_animated_ancestor(node) -> bool:
        """Return True if any ancestor of *node* carries animation data.

        Used by ``quarantine_extras``: an extra parented under an animated
        object is likely intentionally attached — moving it would detach it
        from that motion. An ancestor that Maya cannot answer for counts too.
        """
        try:
            name = _HierarchySyncInternal._full_path(node)
            if not cmds.objExists(name):
                return False
            parent = cmds.listRelatives(name, parent=True, fullPath=True)
            while parent:
                if HierarchySync._has_animation_data(parent[0]):
                    return True
                parent = cmds.listRelatives(parent[0], parent=True, fullPath=True)
        except Exception:
            return True
        return False

    @staticmethod
    def _external_animation_dependents(name: str) -> set:
        """Names of animation nodes OUTSIDE *name*'s subtree that depend on it.

        A node that drives a set-driven key, is a constraint target, feeds an
        expression, or feeds a motion path used elsewhere cannot be deleted
        without silently breaking another node's animation.
        """
        result: set = set()
        root_long = cmds.ls(name, long=True)[0]
        subtree = set(
            cmds.listRelatives(root_long, allDescendents=True, fullPath=True) or []
        )
        subtree.add(root_long)
        subtree_leaves = {p.rsplit("|", 1)[-1] for p in subtree}

        for node_path in subtree:
            outgoing = cmds.listConnections(node_path, s=False, d=True) or []
            anim_deps = (
                cmds.ls(
                    list(dict.fromkeys(outgoing)),
                    type=["constraint", "animCurve", "expression", "motionPath"],
                )
                or []
            )
            for dep in anim_deps:
                dep_long = (cmds.ls(dep, long=True) or [dep])[0]
                if dep_long in subtree or dep in subtree_leaves:
                    continue  # e.g. the node's own child constraint
                result.add(dep)
        return result

    @staticmethod
    def _is_locator_transform(node) -> bool:
        """Return True if *node* is a transform with a locator shape child."""
        try:
            # Use the full path to avoid ambiguity with duplicate short
            # names at different hierarchy levels.
            name = _HierarchySyncInternal._full_path(node)
            if not cmds.objExists(name):
                return False
            shapes = cmds.listRelatives(name, shapes=True, fullPath=True) or []
            return any(cmds.nodeType(s) == "locator" for s in shapes)
        except Exception:
            return False

    @staticmethod
    def _find_locator_group_root(node):
        """Walk up the hierarchy to find the root of a locator-group chain.

        A locator-group chain is: ``GRP → LOC → children``.  If an object
        sits under a locator (transform with a ``locatorShape``), the
        locator and its parent group form an atomic unit that must be moved
        together.  If the GRP is itself under another locator the walk
        continues upward.

        Returns the root transform of the chain (always the GRP *above*
        the highest locator), or *None* if *node* is not inside a
        locator-group chain.
        """
        try:
            current = node
            root = None

            # If the node itself is a locator, start from its parent GRP
            if HierarchySync._is_locator_transform(current):
                parent = NodeUtils.get_parent(current, type=None, full_path=True)
                if parent is not None:
                    root = parent
                    current = parent
                else:
                    return current  # locator at world root

            while True:
                parent = NodeUtils.get_parent(current, type=None, full_path=True)
                if parent is None:
                    break
                if HierarchySync._is_locator_transform(parent):
                    # Parent is a locator — the GRP above it is the root
                    grandparent = NodeUtils.get_parent(
                        parent, type=None, full_path=True
                    )
                    if grandparent is not None:
                        root = grandparent
                        current = grandparent
                        continue  # keep walking up
                    else:
                        # Locator is at world root — locator itself is root
                        root = parent
                        break
                elif root is not None:
                    # Parent is not a locator and we already found a root
                    break
                else:
                    current = parent
                    continue
            return root
        except Exception:
            return None

    def _promote_to_locator_groups(
        self,
        paths: List[str],
        extras_set: Optional[set] = None,
    ) -> List[str]:
        """Promote paths to their locator-group roots if applicable.

        For each cleaned path, resolve it to a live node and check if it
        sits inside a locator-group chain.  If so, replace the path with
        the root of that chain (the GRP above the locator).  Deduplicates
        the result.

        Args:
            paths: Cleaned hierarchy paths (e.g. from ``differences["extra"]``).
            extras_set: Full set of extra paths.  When provided, promotion
                is only applied if the locator-group root is itself extra.
                This prevents quarantining a matched root just because one
                of its locator-group children is extra.

        Returns:
            Deduplicated list of paths with locator-group promotion applied.
        """
        promoted: Dict[str, str] = {}  # original_path -> promoted_path
        for p in paths:
            node = self._resolve_node(p, source="current")
            if not node:
                promoted[p] = p
                continue

            root = self._find_locator_group_root(node)
            if root is not None:
                root_full = cmds.ls(str(root), l=True)[0].lstrip("|")
                # Find the cleaned path for this root
                root_cleaned = None
                for clean, raw in self.clean_to_raw_current.items():
                    if raw == root_full or raw == cmds.ls(str(root), l=True)[0]:
                        root_cleaned = clean
                        break
                if root_cleaned is None:
                    # Build cleaned path from full path components
                    root_cleaned = HierarchySync.clean_hierarchy_path(root_full)

                # Only promote when the root is itself extra.  If the root
                # is a matched/expected node we must not quarantine it.
                if extras_set is not None and root_cleaned not in extras_set:
                    promoted[p] = p
                else:
                    promoted[p] = root_cleaned
            else:
                promoted[p] = p

        # Deduplicate while preserving order
        seen = set()
        result = []
        for orig in paths:
            target = promoted.get(orig, orig)
            if target not in seen:
                seen.add(target)
                result.append(target)
        return result

    @staticmethod
    def _classify_animation(node) -> dict:
        """Return a structured breakdown of animation on *node*.

        Separates time-based anim curves (safe to transfer via
        disconnect/reconnect) from non-transferable connections
        (constraints, driven keys, expressions, anim layers).

        Returns a dict with keys:
            ``curves``        – list of ``(src_plug, dest_plug)`` for time-based curves
            ``driven_keys``   – list of ``(src_plug, dest_plug)`` for set-driven keys
            ``constraints``   – list of constraint node names
            ``expressions``   – list of expression node names
            ``motion_paths``  – list of motionPath node names
            ``pair_blends``   – list of pairBlend node names: keys met a constraint
            ``is_referenced`` – True if the node comes from a Maya file reference
            ``has_anim_layers`` – True if anim-layer blend nodes are connected
        """
        name = str(node)
        result = {
            "curves": [],
            "driven_keys": [],
            "constraints": [],
            "expressions": [],
            "motion_paths": [],
            "pair_blends": [],
            "is_referenced": False,
            "has_anim_layers": False,
        }
        pairs = (
            cmds.listConnections(
                name,
                type="animCurve",
                s=True,
                d=False,
                connections=True,
                plugs=True,
            )
            or []
        )
        for i in range(0, len(pairs), 2):
            dest_plug = pairs[i]
            src_plug = pairs[i + 1]
            curve = src_plug.split(".")[0]
            input_conns = cmds.listConnections(curve + ".input", s=True, d=False) or []
            if input_conns and input_conns[0] != "time1":
                result["driven_keys"].append((src_plug, dest_plug))
            else:
                result["curves"].append((src_plug, dest_plug))

        constraints = set(cmds.listRelatives(name, type="constraint") or [])
        constraints.update(
            cmds.listConnections(name, type="constraint", s=True, d=False) or []
        )
        result["constraints"] = sorted(constraints)
        result["expressions"] = list(
            set(cmds.listConnections(name, type="expression") or [])
        )
        result["motion_paths"] = list(
            set(cmds.listConnections(name, type="motionPath", s=True, d=False) or [])
        )
        try:
            result["is_referenced"] = cmds.referenceQuery(name, isNodeReferenced=True)
        except Exception:
            result["is_referenced"] = False
        result["pair_blends"] = list(
            set(cmds.listConnections(name, type="pairBlend", s=True, d=False) or [])
        )
        result["has_anim_layers"] = bool(
            cmds.listConnections(name, type="animBlendNodeBase")
        )
        return result

    @staticmethod
    def _transfer_anim_curves(old_node, new_node, logger=None) -> dict:
        """Give *new_node* the time-based anim curves of *old_node*, which keeps them
        too: whichever of the two is deleted, now or by a cancel, no key goes with it.

        **All-or-nothing**: destination attributes are validated up front, and
        *new_node* has none of them after a failure.

        The curves themselves are shared, or for a referenced node copied
        (``copyKey``/``pasteKey``).

        Returns a dict::

            {"transferred": int,
             "skipped": [{"attr": str, "reason": str}, ...],
             "method": "rewire" | "copyKey"}
        """
        classification = HierarchySync._classify_animation(old_node)
        old_name, new_name = str(old_node), str(new_node)
        result = {"transferred": 0, "skipped": [], "method": "rewire"}

        def _report_non_transferable():
            for _src, dest_plug in classification["driven_keys"]:
                result["skipped"].append(
                    {"attr": dest_plug.split(".")[-1], "reason": "driven key"}
                )
            for c in classification["constraints"]:
                result["skipped"].append({"attr": c, "reason": "constraint"})
            for e in classification["expressions"]:
                result["skipped"].append({"attr": e, "reason": "expression"})
            for m in classification["motion_paths"]:
                result["skipped"].append({"attr": m, "reason": "motion path"})

        # Anim layers — too complex for automatic transfer
        if classification["has_anim_layers"]:
            for _src, dest_plug in classification["curves"]:
                result["skipped"].append(
                    {
                        "attr": dest_plug.split(".")[-1],
                        "reason": "animation on anim layers",
                    }
                )
            _report_non_transferable()
            return result

        use_copy = classification["is_referenced"]
        if use_copy:
            result["method"] = "copyKey"

        # ── Pre-flight: every destination attr must exist ──
        missing = set()
        for _src, dest_plug in classification["curves"]:
            attr_name = dest_plug.split(".")[-1]
            try:
                if not cmds.attributeQuery(attr_name, node=new_name, exists=True):
                    missing.add(attr_name)
            except Exception:
                missing.add(attr_name)
        if missing:
            for _src, dest_plug in classification["curves"]:
                attr_name = dest_plug.split(".")[-1]
                reason = (
                    "attribute not found on replacement"
                    if attr_name in missing
                    else "aborted (all-or-nothing transfer)"
                )
                result["skipped"].append({"attr": attr_name, "reason": reason})
            _report_non_transferable()
            if logger:
                logger.debug(
                    f"Anim transfer aborted — replacement lacks: "
                    f"{', '.join(sorted(missing))}"
                )
            return result

        # ── Match rotate order when rotation curves are moving ──
        # Raw rotate curves evaluate differently under a different order.
        rotate_attrs = {"rotateX", "rotateY", "rotateZ", "rx", "ry", "rz"}
        if any(d.split(".")[-1] in rotate_attrs for _s, d in classification["curves"]):
            try:
                old_ro = cmds.getAttr(f"{old_name}.rotateOrder")
                ro_plug = f"{new_name}.rotateOrder"
                if cmds.getAttr(ro_plug) != old_ro:
                    if cmds.getAttr(ro_plug, lock=True):
                        cmds.setAttr(ro_plug, lock=False)
                    cmds.setAttr(ro_plug, old_ro)
            except Exception:
                pass

        completed: List[Tuple[str, str]] = []  # (src, new_dest)
        try:
            for src_plug, dest_plug in classification["curves"]:
                attr_name = dest_plug.split(".")[-1]
                new_dest = f"{new_name}.{attr_name}"

                # Unlock destination if needed: a lock on "translate" is on "translateX".
                above = cmds.attributeQuery(attr_name, node=new_name, listParent=True)
                for name in (*(above or ()), attr_name):
                    if cmds.getAttr(f"{new_name}.{name}", lock=True):
                        cmds.setAttr(f"{new_name}.{name}", lock=False)

                # Detach any existing curve on the replacement attr.  Only
                # delete the curve node when nothing else uses it — a curve
                # can drive multiple plugs.
                existing_plugs = (
                    cmds.listConnections(
                        new_dest, type="animCurve", s=True, d=False, plugs=True
                    )
                    or []
                )
                for existing_plug in existing_plugs:
                    cmds.disconnectAttr(existing_plug, new_dest)
                    curve_node = existing_plug.split(".")[0]
                    if not cmds.listConnections(curve_node, s=False, d=True):
                        cmds.delete(curve_node)

                if use_copy:
                    cmds.copyKey(old_name, attribute=attr_name)
                    cmds.pasteKey(
                        new_name, attribute=attr_name, option="replaceCompletely"
                    )
                else:
                    cmds.connectAttr(src_plug, new_dest, force=True)
                    completed.append((src_plug, new_dest))
                if cmds.getAttr(dest_plug, lock=True):
                    cmds.setAttr(new_dest, lock=True)
                result["transferred"] += 1
        except Exception as exc:
            for src_plug, new_dest in completed:
                with contextlib.suppress(RuntimeError):
                    cmds.setAttr(new_dest, lock=False)
                    cmds.disconnectAttr(src_plug, new_dest)
            result["transferred"] = 0
            result["skipped"] = [
                {
                    "attr": d.split(".")[-1],
                    "reason": f"transfer failed, rolled back: {exc}",
                }
                for _s, d in classification["curves"]
            ]
            _report_non_transferable()
            if logger:
                logger.warning(f"Anim transfer failed and was rolled back: {exc}")
            return result

        _report_non_transferable()
        return result

    def quarantine_extras(
        self,
        group: str = "_QUARANTINE",
        paths: Optional[List[str]] = None,
        skip_animated: bool = True,
    ) -> List[str]:
        """Move extra (scene-only) items to a root-level quarantine group.

        Items that exist in the current scene but not in the reference are
        reparented under *group* so they no longer pollute the matched
        hierarchy.  A game engine will see them as new top-level content
        rather than orphans breaking the expected structure.

        Ancestor deduplication is applied: if ``GRP`` and ``GRP|CHILD`` are
        both extra, only ``GRP`` is moved (``CHILD`` comes along for free).

        Root-level extras (no ``|`` in path) are already isolated from the
        reference hierarchy and are left in place unless they need to be
        gathered under a specific group.

        Auto-detection: when ``group`` is the default ``"_QUARANTINE"`` and
        all extras share a single root-level ancestor that is itself extra,
        that existing group is reused instead of creating a new one.

        Args:
            group: Name of the root-level quarantine group.
            paths: Cleaned hierarchy paths to quarantine.  Defaults to
                ``self.differences["extra"]``.
            skip_animated: When True, extras parented under an animated
                object are left in place (they may be intentionally
                constrained/attached).

        Returns:
            List of node names that were moved.
        """
        targets = paths if paths is not None else self.differences.get("extra", [])
        if not targets:
            self.logger.notice("No extra items to quarantine.")
            return []

        # ── Ancestor deduplication ──
        targets_set = set(targets)
        roots_only: List[str] = []
        for p in sorted(targets, key=lambda x: x.count("|")):
            # Keep only if no ancestor is also in the target set
            parts = p.split("|")
            if not any(
                "|".join(parts[: i + 1]) in targets_set for i in range(len(parts) - 1)
            ):
                roots_only.append(p)

        # ── Locator-group promotion ──
        # If an extra item sits under a locator (GRP → LOC → children),
        # promote the move target to the GRP so the entire atomic unit
        # stays together.  Re-run ancestor dedup after promotion.
        # Only promote when the root GRP is itself extra — otherwise
        # we would quarantine matched/expected content.
        promoted = self._promote_to_locator_groups(roots_only, extras_set=targets_set)
        if promoted != roots_only:
            promoted_set = set(promoted)
            roots_only = []
            for p in sorted(promoted, key=lambda x: x.count("|")):
                parts = p.split("|")
                if not any(
                    "|".join(parts[: i + 1]) in promoted_set
                    for i in range(len(parts) - 1)
                ):
                    roots_only.append(p)

        # ── Auto-detect existing container ──
        # If the user hasn't set a custom name (still default) and all
        # extras share a single root-level ancestor that is itself extra
        # AND that root has multiple direct extra children, reuse it as
        # the quarantine container instead of creating _QUARANTINE.
        if group == "_QUARANTINE" and roots_only:
            root_names = {p.split("|")[0] for p in roots_only}
            if len(root_names) == 1:
                natural_root = next(iter(root_names))
                # Count direct children of this root that are also extra
                direct_extra_children = sum(
                    1
                    for p in targets_set
                    if p.startswith(natural_root + "|")
                    and "|" not in p[len(natural_root) + 1 :]
                )
                # Only adopt if the root is extra AND has multiple extra
                # children — meaning it's a real container, not a lone orphan.
                if natural_root in targets_set and direct_extra_children >= 2:
                    group = natural_root
                    self.logger.info(
                        f"Using existing root group '{group}' as quarantine "
                        f"(all extras are already under it)."
                    )

        # ── Separate already-root items from nested ones ──
        already_root: List[str] = []
        needs_move: List[str] = []
        for p in roots_only:
            top = p.split("|")[0]
            if "|" not in p:
                # This IS a root-level item
                if p == group:
                    # The quarantine group itself — nothing to do
                    already_root.append(p)
                else:
                    needs_move.append(p)
            elif top == group:
                # Already under the quarantine group
                already_root.append(p)
            else:
                needs_move.append(p)

        if already_root:
            self.logger.info(
                f"{len(already_root)} extra(s) already under '{group}' — skipped."
            )

        moved: List[str] = []

        if not needs_move:
            self.logger.notice(
                f"All {len(already_root)} extra(s) are already contained "
                f"under '{group}'. Nothing to move."
            )
            return [p.rsplit("|", 1)[-1] for p in already_root]

        def _animation_skip(node) -> bool:
            """True when the node itself is animated OR rides an animated
            ancestor (the documented skip_animated contract)."""
            return self._has_animation_data(node) or self._has_animated_ancestor(node)

        if self.dry_run:
            # Collected, not logged per node: every log record is its own
            # paragraph in the output panel, so a dry run over a large tree
            # rendered as one blank-line-separated section per item. The
            # ``result`` line stays its own record — it's the summary.
            plan = []
            for p in needs_move:
                node = self._resolve_node(p, source="current")
                if skip_animated and node and _animation_skip(node):
                    plan.append(f"skip (animated): {p}")
                    continue
                plan.append(f"quarantine     : {p}")
                moved.append(p.rsplit("|", 1)[-1])
            if plan and self.logger.isEnabledFor(logging.INFO):
                self.logger.log_group(f"[DRY-RUN] Plan ({len(plan)})", plan)
            self.logger.result(f"[DRY-RUN] Would quarantine {len(moved)} item(s).")
            return moved

        # Ensure quarantine group exists — prefer a root-level match so a
        # nested node with the same name can't become the container.
        if cmds.objExists(f"|{group}"):
            quarantine_grp = f"|{group}"
        elif cmds.objExists(group):
            quarantine_grp = group
        else:
            quarantine_grp = cmds.createNode("transform", name=group)

        skipped_animated: List[str] = []
        for cleaned_path in needs_move:
            node = self._resolve_node(cleaned_path, source="current")
            if not node:
                self.logger.debug(
                    f"Quarantine skipped (node not found): {cleaned_path}"
                )
                continue
            if skip_animated and _animation_skip(node):
                skipped_animated.append(cleaned_path)
                continue
            try:
                # Stub transforms are locked — lift the lock for the move.
                self._unlock_if_stub(node)
                new_path = (cmds.parent(str(node), quarantine_grp) or [None])[0]
                self._relock_if_stub(new_path or node)
                moved.append(_HierarchySyncInternal._node_name(new_path or node))
                self.logger.debug(
                    f"Quarantined: {_HierarchySyncInternal._full_path(new_path or node)}"
                )
            except Exception as e:
                self.logger.warning(f"Failed to quarantine {cleaned_path}: {e}")

        if skipped_animated:
            for path in skipped_animated:
                self.logger.debug(f"Skipped (animated): {path}")
            self.logger.info(
                f"{len(skipped_animated)} extra(s) skipped (has animation data)."
            )

        self.logger.result(f"Quarantined {len(moved)} item(s) under '{group}'.")
        return moved

    def fix_fuzzy_renames(
        self,
        items: Optional[List[Dict[str, str]]] = None,
        skip_animated: bool = True,
    ) -> List[str]:
        """Rename nodes identified as fuzzy matches to their reference names.

        Each item is a dict with ``current_name`` (cleaned current path) and
        ``target_name`` (cleaned reference path) as produced by
        ``analyze_hierarchies``.

        Returns:
            List of node names that were renamed.
        """
        targets = (
            items if items is not None else self.differences.get("fuzzy_matches", [])
        )
        if not targets:
            self.logger.notice("No fuzzy renames to fix.")
            return []

        renamed: List[str] = []
        for entry in targets:
            current_path = entry.get("current_name", "")
            reference_path = entry.get("target_name", "")
            if not current_path or not reference_path:
                continue

            cur_leaf = current_path.rsplit("|", 1)[-1]
            ref_leaf = reference_path.rsplit("|", 1)[-1]
            if cur_leaf == ref_leaf:
                continue

            if self.dry_run:
                self.logger.info(
                    f"[DRY-RUN] Would rename: '{cur_leaf}' \u2192 '{ref_leaf}'"
                )
                renamed.append(cur_leaf)
                continue

            node = self._resolve_node(current_path, source="current")
            if not node:
                self.logger.debug(f"Rename skipped (node not found): {current_path}")
                continue

            if skip_animated:
                exprs = cmds.listConnections(str(node), type="expression") or []
                if exprs:
                    self.logger.debug(
                        f"Rename skipped (expression-connected): {current_path}"
                    )
                    continue

            try:
                old_name = str(node).split("|")[-1]
                # Use _rename helper \u2014 handles both node (in-place mutation)
                # and string (cmds.rename) inputs.
                actual_name = _HierarchySyncInternal._rename(node, ref_leaf)
                renamed.append(actual_name)
                self.logger.debug(f"Renamed: '{old_name}' \u2192 '{actual_name}'")
            except Exception as e:
                self.logger.warning(f"Failed to rename {cur_leaf}: {e}")

        self.logger.result(f"Renamed {len(renamed)} fuzzy-matched item(s).")
        return renamed

    def _reparent_would_shift_animation(self, node) -> bool:
        """True when moving *node* to a new parent changes how its animation
        evaluates.

        Time-based curves, driven keys, expressions, motion paths, and
        anim-layer output all write LOCAL-space values — under a different
        parent the same values produce different world-space motion.
        Constraints are safe: Maya rewires ``parentInverseMatrix`` on
        reparent, so constrained world behavior is preserved.
        """
        cls = self._classify_animation(node)
        return bool(
            cls["curves"]
            or cls["driven_keys"]
            or cls["expressions"]
            or cls["motion_paths"]
            or cls["pair_blends"]
            or cls["has_anim_layers"]
        )

    def fix_reparented(
        self,
        items: Optional[List[Dict[str, str]]] = None,
        skip_animated: bool = True,
    ) -> List[str]:
        """Move reparented nodes to match their reference hierarchy position.

        Each item is a dict with ``current_path`` and ``reference_path``
        keys (as produced by ``analyze_hierarchies``).

        Args:
            items: List of reparented-item dicts.  Defaults to
                ``self.differences["reparented"]``.
            skip_animated: When True (default), nodes whose animation would
                evaluate differently under a new parent (keys, driven keys,
                expressions, motion paths, anim layers) are left in place
                and reported.  Constraint-only nodes still move — Maya
                preserves constrained world behavior across reparenting.

        Returns:
            List of node names that were reparented.
        """
        targets = items if items is not None else self.differences.get("reparented", [])
        if not targets:
            self.logger.notice("No reparented items to fix.")
            return []

        fixed: List[str] = []
        skipped_locator: List[str] = []
        skipped_animated: List[str] = []
        for entry in targets:
            current_path = entry.get("current_path", "")
            reference_path = entry.get("reference_path", "")
            if not current_path or not reference_path:
                continue

            node = self._resolve_node(current_path, source="current")

            try:
                shifts = skip_animated and node and self._reparent_would_shift_animation(node)
            except Exception as e:
                self.logger.warning(
                    f"Left {current_path} where it is: what moves it is not known: {e}"
                )
                continue
            if shifts:
                skipped_animated.append(current_path)
                continue

            if self.dry_run:
                self.logger.info(
                    f"[DRY-RUN] Would reparent: {current_path} -> {reference_path}"
                )
                fixed.append(current_path.rsplit("|", 1)[-1])
                continue

            if not node:
                self.logger.debug(f"Reparent skipped (node not found): {current_path}")
                continue

            # Nodes inside a locator-group chain (GRP > LOC > children)
            # must not be reparented individually — that would break
            # the atomic unit.  Skip and log instead.
            if self._find_locator_group_root(node) is not None:
                skipped_locator.append(current_path)
                continue

            try:
                old_parent = NodeUtils.get_parent(node, type=None, full_path=True)
                target_parent = self._ensure_parent_chain(reference_path)
                if target_parent:
                    self._unlock_if_stub(target_parent)
                    self._unlock_if_stub(node)
                    new_path = (cmds.parent(str(node), str(target_parent)) or [None])[0]
                    self._relock_if_stub(new_path or node)
                    self._relock_if_stub(target_parent)
                else:
                    self._unlock_if_stub(node)
                    new_path = (cmds.parent(str(node), world=True) or [None])[0]
                    self._relock_if_stub(new_path or node)
                moved_node = new_path or node
                fixed.append(_HierarchySyncInternal._node_name(moved_node))
                self.logger.debug(
                    f"Reparented: {_HierarchySyncInternal._node_name(moved_node)} -> {_HierarchySyncInternal._full_path(moved_node)}"
                )
            except Exception as e:
                self.logger.warning(f"Failed to reparent {current_path}: {e}")
                continue

            # Clean up the now-empty source parent (avoids leftover shells).
            # Isolated from the reparent itself so a cleanup failure isn't
            # mislogged as a failed reparent.
            try:
                self._cleanup_empty_source_parent(old_parent)
            except Exception as cleanup_err:
                self.logger.debug(
                    f"Empty-parent cleanup skipped for {current_path}: {cleanup_err}"
                )

        if skipped_locator:
            for path in skipped_locator:
                self.logger.debug(f"Reparent skipped (inside locator group): {path}")
            self.logger.info(
                f"{len(skipped_locator)} reparent(s) skipped "
                f"(inside locator-group chains)."
            )
        if skipped_animated:
            for path in skipped_animated:
                self.logger.debug(f"Reparent skipped (animated): {path}")
            self.logger.info(
                f"{len(skipped_animated)} reparent(s) skipped — moving these "
                f"animated nodes would change their motion. Disable 'Skip "
                f"Animated' to move them anyway."
            )

        self.logger.result(f"Fixed {len(fixed)} reparented item(s).")
        return fixed

    def _cleanup_empty_source_parent(self, old_parent) -> None:
        """Delete *old_parent* if it is an empty, unanimated leftover shell.

        Preserved when it still has children/shapes, carries animation, or —
        critically — exists in the reference hierarchy (deleting it would
        re-introduce a "missing" diff the next stub pass has to repair).
        """
        if not old_parent or not cmds.objExists(str(old_parent)):
            return
        children = NodeUtils.get_children(old_parent, type="transform")
        shapes = NodeUtils.get_shapes(old_parent)
        if children or shapes:
            return

        old_name = _HierarchySyncInternal._node_name(old_parent)
        old_clean = HierarchySync.clean_hierarchy_path(
            _HierarchySyncInternal._full_path(old_parent).lstrip("|")
        )
        if old_clean in self.clean_to_raw_reference:
            self.logger.debug(
                f"Preserved empty parent '{old_name}' (exists in reference)"
            )
            return
        if HierarchySync._has_animation_data(old_parent):
            self.logger.debug(
                f"Preserved empty parent '{old_name}' (has animation data)"
            )
            return

        HierarchySync._unlock_if_stub(old_parent)
        cmds.delete(str(old_parent))
        self.logger.debug(f"Deleted empty source parent: {old_name}")

    @staticmethod
    def get_clean_node_name(node) -> str:
        """Get a consistent clean node name for matching (strips namespace)."""
        try:
            node_name = str(node).split("|")[-1]
            if node_name:
                return node_name.split(":")[-1] if ":" in node_name else node_name
            full_path = cmds.ls(str(node), l=True)[0]
            last_component = full_path.split("|")[-1] if "|" in full_path else str(node)
            return (
                last_component.split(":")[-1]
                if ":" in last_component
                else last_component
            )
        except Exception:
            s = str(node)
            return s.split(":")[-1] if ":" in s else s

    @staticmethod
    def get_clean_node_name_from_string(node_name: str) -> str:
        """Get a clean node name from a string path (removes namespace prefix)."""
        return ptk.HierarchyPath.clean_namespace(ptk.HierarchyPath.leaf(node_name))

    @staticmethod
    def clean_hierarchy_path(path: str) -> str:
        """Clean namespace prefixes from all components of a hierarchical path."""
        return ptk.HierarchyPath.strip_namespaces(path)

    @staticmethod
    def format_component(name: str, strip_namespaces: bool = False) -> str:
        """Format a single component name with optional namespace stripping."""
        return ptk.HierarchyPath.clean_namespace(name) if strip_namespaces else name

    @staticmethod
    def is_default_maya_camera(path: str, node) -> bool:
        """Check if *node* represents a Maya default camera."""
        try:
            base_name = path.split("|")[-1].split(":")[-1]
            return (
                base_name in MAYA_DEFAULT_CAMERAS
                and "camera" in _HierarchySyncInternal._shape_types(node)
            )
        except (RuntimeError, AttributeError):
            return False

    @staticmethod
    def should_keep_node_by_type(
        node, node_types: List[str], exclude: bool = True
    ) -> bool:
        """Filter nodes by shape types.

        Matching uses each shape's *inherited* node types, so a base class such as
        ``"light"`` matches concrete shapes (``pointLight``, ``directionalLight``,
        ``spotLight``, …) which ``cmds.nodeType`` never reports as a bare
        ``"light"``.  Exact leaf types (``"mesh"``, ``"camera"``) still match since
        a type is a member of its own inherited chain.
        """
        try:
            shapes = _HierarchySyncInternal._shape_types(node)
            if not shapes:
                return True  # Keep transform-only nodes
            shape_types = set().union(*map(ReferenceFile.kinds, shapes))
            has_filtered_type = any(t in shape_types for t in node_types)
            return not has_filtered_type if exclude else has_filtered_type
        except (RuntimeError, AttributeError):
            return True

    @staticmethod
    def filter_path_map_by_cameras(path_map: Dict[str, Any]) -> Dict[str, Any]:
        """Remove Maya default cameras from *path_map*."""
        return {
            path: node
            for path, node in path_map.items()
            if not HierarchySync.is_default_maya_camera(path, node)
        }

    @staticmethod
    def filter_path_map_by_types(
        path_map: Dict[str, Any], node_types: List[str], exclude: bool = True
    ) -> Dict[str, Any]:
        """Filter *path_map* by shape node types."""
        return {
            path: node
            for path, node in path_map.items()
            if HierarchySync.should_keep_node_by_type(node, node_types, exclude)
        }

    @staticmethod
    def select_objects_in_maya(object_names: List[str]) -> int:
        """Select objects in Maya scene by name. Returns count of selected."""
        if not object_names:
            return 0
        valid = []
        for n in object_names:
            if not cmds.objExists(n):
                continue
            # Skip ambiguous short names that resolve to more than one node;
            # feeding them to cmds.select would grab the wrong object.
            if len(cmds.ls(n)) != 1:
                cmds.warning(
                    f"Skipping ambiguous object name (resolves to multiple nodes): {n}"
                )
                continue
            valid.append(n)
        if valid:
            cmds.select(valid, replace=True)
        return len(valid)


class _Merge(NamedTuple):
    """What a merge of one object does to the scene."""

    #: The scene's object that it replaces, if any.
    existing: Optional[str] = None
    #: It and what is replaced under it, parents first.
    replaced: Optional[ReplacedObjects] = None
    #: What stays, each with the place of its new parent: the objects under those
    #: that the source has not, and the shapes on them that it has none for.
    kept: List[Tuple[str, str]] = []
    shapes: List[Tuple[str, str]] = []
    #: Why the merge must preserve it all, empty when it need not.
    why: str = ""


class ObjectSwapper(ptk.LoggingMixin):
    """Handles cross-scene object operations like push/pull."""

    def __init__(
        self,
        import_manager: Optional[NamespaceSandbox] = None,
        fuzzy_matching: bool = True,
        dry_run: bool = True,
        pull_mode: str = "Add to Scene",
        pull_children: bool = False,
    ):
        super().__init__()
        self.dry_run = dry_run
        self.fuzzy_matching = fuzzy_matching
        self.pull_mode = pull_mode
        self.pull_children = pull_children
        self.import_manager = import_manager or NamespaceSandbox(dry_run=False)

        self.matcher = MayaObjectMatcher(self.import_manager, fuzzy_matching)
        #: The full paths the source scene has, namespaces dropped.
        self._source_places: frozenset = frozenset()
        #: The namespace of the import that the object being placed is of.
        self._space = ""
        #: What the last pull placed (dry: would): by the source path of each one
        #: pulled, the UUIDs of it and of what came with it, by theirs.
        self.pulled: Dict[str, Dict[str, str]] = {}
        #: Why each other one was left out, by its source path.
        self.left: Dict[str, str] = {}
        #: What was asked for with a parent that brings it, by that one's source path.
        self._riders: Dict[str, List[str]] = {}

    def pull_objects_from_scene(
        self,
        target_objects: List[str],
        source_file: Union[str, "os.PathLike[str]", ReferenceFile],
    ) -> bool:
        """Pull *target_objects* from the source scene into the current one: matched, by
        path or by name (:meth:`MayaObjectMatcher.find_matches`), in the source's file, then
        imported with what they are worked out from and nothing else of it. What of that
        was not taken goes. A dry pull imports nothing, but a merge's: what it would replace
        is weighed against that.

        Parameters:
            target_objects: What to pull.
            source_file: The source's file, or one read already.

        Returns:
            Whether anything was pulled (:attr:`pulled`, :attr:`left`), or dry, would be.
        """
        self.pulled, self.left = {}, {}
        if not target_objects:
            self.logger.error("No target objects specified for pull")
            return False
        merge = self.pull_mode == "Merge Hierarchies"
        try:
            source = source_file if isinstance(source_file, ReferenceFile) else ReferenceFile(os.fspath(source_file))
            found, _fuzzy = self.matcher.find_matches(target_objects, source.nodes, self.dry_run)
            self.left = dict.fromkeys(self.matcher.unmatched, "not in the reference")
            found = self._to_pull(found, source.nodes)
            if self.dry_run and not merge:
                self.pulled = {self._place_of(path): {} for path in found}
                return bool(found)
            if not found:
                return False
            if self.dry_run:
                self.logger.notice(
                    "To weigh a merge, what was asked for is imported and removed again. That "
                    "clears the undo history"
                )
            with CoreUtils.preserved_selection(), NamespaceSandbox._root_namespace():
                self._bring(source, found)
        except Exception as e:
            self.logger.error(f"Failed to pull objects: {e}")
            self.left = dict.fromkeys(target_objects, str(e))
        return bool(self.pulled)

    def _bring(self, source: ReferenceFile, found: List[str]) -> None:
        """Import *found*, and put each in its place or, dry, say what a merge would do.
        What is left of the import goes, after a cancel too."""
        textures: List[str] = []
        try:
            landed = self.import_manager.import_with_namespace(source, found, self.pull_children)
            if not landed:
                self.left.update(dict.fromkeys(map(self._place_of, found), "it did not import"))
                return
            if not (landed["redoes"] or self.dry_run):
                self.logger.warning(
                    "The pull brings a MASH network. Once it is undone, Maya cannot redo "
                    "it, nor what is done after it"
                )
            textures = cmds.ls(landed["all_nodes"], type="file", uuid=True)
            found = [path.replace("|", f"|{landed['namespace']}:") for path in found]
            if self.dry_run:
                self._forecast(found)
            else:
                self._process_found_objects(found)
        finally:
            self.import_manager.cleanup_all_namespaces()
        if source.converted and not self.dry_run and textures:
            self._keep_pictures(source, cmds.ls(textures, type="file"))

    def _keep_pictures(self, source: ReferenceFile, textures: List[str]) -> None:
        """Have the project of the scene keep the pictures that *source* packs and
        *textures*, the pulled ones, show."""
        home = DataNodes.scene_workspace()
        if not (home and textures):
            return
        try:
            SceneImport.rehome_temp_media(textures, home.media_dir(source.path))
        except OSError as e:
            self.logger.warning(
                f"The pictures that {source.name} packs are in a temp folder, and could not be copied: {e}"
            )

    def _to_pull(self, found_objects: List[str], source_nodes: List[str]) -> List[str]:
        """The objects to pull one by one, parents first: of *found_objects*, only the
        roots when their children go with them. *source_nodes* is all that the source
        scene has."""
        self._source_places = frozenset(map(self._place_of, source_nodes))
        self._riders = {}
        if self.pull_children:
            roots = self._filter_to_root_objects(found_objects)
            for place in set(map(self._place_of, found_objects)):
                for root in map(self._place_of, roots):
                    if place.startswith(f"{root}|"):
                        self._riders.setdefault(root, []).append(place)
            found_objects = roots
        return sorted(found_objects, key=lambda path: path.count("|"))

    def _leave(self, place: str, why: str) -> None:
        """Note *why* the object at *place* in the source is left out, and with it
        what was asked for that it was to bring."""
        self.left.update(dict.fromkeys([place, *self._riders.get(place, ())], why))

    @staticmethod
    def _place_of(obj) -> str:
        """The full path of *obj*, namespaces dropped."""
        return HierarchySync.clean_hierarchy_path(
            _HierarchySyncInternal._full_path(obj)
        )

    @staticmethod
    def _parts_of(obj, whole: bool) -> Dict[str, str]:
        """The UUID of *obj* by its place, and with *whole* of all under it."""
        paths = [_HierarchySyncInternal._full_path(obj)]
        if whole:
            paths = cmds.ls(paths, dag=True, type="transform", long=True)
        places = map(HierarchySync.clean_hierarchy_path, paths)
        return dict(zip(places, cmds.ls(paths, uuid=True)))

    def _forecast(self, found_objects: List[str]) -> None:
        """Log what a merge of *found_objects*, imported, would do, and change nothing."""
        for path in found_objects:
            place = self._place_of(path)
            parts = self._parts_of(path, self.pull_children)
            plan = self._merge_plan(path, parts)
            if plan.why:
                self._leave(place, self._stays(plan))
                continue
            self.pulled[place] = parts
            if plan.existing:
                self.logger.info(f"[DRY-RUN] Would replace '{plan.existing}'")
                self._log_kept(plan, "[DRY-RUN] Would keep")

    def _process_found_objects(self, found_objects: List[str]) -> None:
        """Put each of *found_objects*, imported, parents first, in its place in the
        scene."""
        merge = self.pull_mode == "Merge Hierarchies"
        # By UUID: pulling a parent stales its children's paths.
        pending = [(path, _HierarchySyncInternal._uuid_of(path)) for path in found_objects]
        for path, uuid in pending:
            obj = _HierarchySyncInternal._node_from_uuid(uuid)
            place = HierarchySync.clean_hierarchy_path(path)
            try:
                if not obj:
                    self._leave(place, "gone from the import")
                    continue
                clean_name = HierarchySync.get_clean_node_name(obj)
                now, parts = self._place_of(obj), self._parts_of(obj, self.pull_children)
                why = self._integrate_object(obj, clean_name, merge=merge)
                if why:
                    self._leave(place, why)
                    continue
                # By where they were: a pulled parent may have been given another name.
                self.pulled[place] = {
                    place + part[len(now) :]: one for part, one in parts.items()
                }
                self.logger.debug(f"Successfully processed: {clean_name}")

            except Exception as e:
                self._leave(place, str(e))
                self.logger.debug(f"Full traceback: {traceback.format_exc()}")

    @staticmethod
    def _filter_to_root_objects(objects: List) -> List:
        """Those of *objects* that hang under none of the others."""
        paths = [_HierarchySyncInternal._full_path(obj) for obj in objects]
        given = set(paths)

        def hangs(path: str) -> bool:
            above = path.rpartition("|")[0]
            while above and above not in given:
                above = above.rpartition("|")[0]
            return bool(above)

        return [obj for obj, path in zip(objects, paths) if not hangs(path)]

    def _integrate_object(self, obj, clean_name: str, *, merge: bool) -> str:
        """Integrate a single imported object into the current scene.

        This is the unified entry point that replaces the former matrix of
        ``_process_with_hierarchy*`` / ``_process_as_root_object`` methods.

        Args:
            obj: Transform node name from the imported namespace.
            clean_name: Namespace-stripped leaf name for the object.
            merge: When True (Merge Hierarchies mode), the object it stands
                for is replaced (:meth:`_merge_target`).  When False (Add to
                Scene mode), Maya auto-renames to avoid conflicts.

        Returns:
            Why *obj* is not in its place, empty when it is: the merge preserved
            the object it stands for, or putting it there failed.
        """
        allow_auto_rename = not merge

        if self.pull_children:
            # Whole-hierarchy pull: parent root to world, keeping children intact.
            return self._integrate_hierarchy(
                obj, clean_name, merge=merge, allow_auto_rename=allow_auto_rename
            )
        # Single-object pull: rebuild parent chain, then place the object.
        return self._integrate_single(
            obj, clean_name, merge=merge, allow_auto_rename=allow_auto_rename
        )

    # -- animation-safe merge helpers ------------------------------------

    def _merge_target(self, obj, clean_name: str) -> Optional[str]:
        """The scene's object that *obj* replaces in a merge, or ``None``.

        The one at its path; else the one of its name elsewhere, taken for the
        same object moved, unless the source scene has an object there too.
        Several moved ones are given as the bare name, which
        :meth:`_why_preserved` calls ambiguous.
        """
        place = self._place_of(obj)
        if cmds.objExists(place):
            return place
        moved = [
            node
            for node in cmds.ls(clean_name, long=True, type="transform") or []
            if node not in self._source_places
        ]
        return moved[0] if len(moved) == 1 else clean_name if moved else None

    def _merge_plan(self, obj, parts: Dict[str, str]) -> _Merge:
        """What a merge of *obj* does to the scene, which it leaves unchanged.

        Parameters:
            obj: The object to merge, in its import.
            parts: What is pulled with it (:meth:`_parts_of`).
        """
        name = HierarchySync.get_clean_node_name(obj)
        existing = self._merge_target(obj, name)
        if not existing:
            return _Merge()
        try:
            why = self._why_preserved(existing)
        except Exception as e:
            why = f"what moves it, or follows it, is not known: {e}"
        if why:
            return _Merge(existing, why=why)
        kept = []
        pairs = {}
        pending = [(existing, next(iter(parts)))]
        while pending:
            parent, place = pending.pop()
            pairs[parent] = place
            for child in (
                cmds.listRelatives(
                    parent, children=True, type="transform", fullPath=True
                )
                or []
            ):
                below = f"{place}|{child.rsplit('|', 1)[-1]}"
                if below in parts:
                    pending.append((child, below))
                    continue
                kept.append((child, place))
                new_parent = _HierarchySyncInternal._node_from_uuid(parts[place])
                if (
                    cmds.listConnections(
                        self._channels(child), source=True, destination=False
                    )
                    or len(cmds.ls(child, allPaths=True)) > 1  # moved, it moves in all
                ) and not self._same_place(parent, new_parent):
                    why = f"'{child}' is driven, or an instance, and could not stay where it is"
        replaced = ReplacedObjects(
            [
                (old, _HierarchySyncInternal._node_from_uuid(parts[place]))
                for old, place in sorted(
                    pairs.items(), key=lambda pair: pair[0].count("|")
                )
            ],
            HierarchySync._STUB_MARKS,
        )
        shapes = [(shape, pairs[old]) for shape, old in replaced.staying]
        return _Merge(existing, replaced, kept, shapes, why or replaced.why_not())

    @staticmethod
    def _channels(node: str) -> List[str]:
        """The plugs that place *node* under its parent."""
        return [
            f"{node}.{channel}{axis}"
            for channel, axes in (
                ("translate", "XYZ"),
                ("rotate", "XYZ"),
                ("scale", "XYZ"),
                ("shear", ("XY", "XZ", "YZ")),
            )
            for axis in ("", *axes)
        ]

    @staticmethod
    def _same_place(one: str, other: str) -> bool:
        """Whether what hangs under *one* stands as it would under *other*; either may be
        empty, for the scene's root."""
        root = [float(not i % 5) for i in range(16)]
        one, other = (
            cmds.getAttr(f"{n}.worldMatrix[0]") if n else root for n in (one, other)
        )
        return all(abs(a - b) < 1e-9 for a, b in zip(one, other))

    def _log_kept(self, plan: _Merge, said: str) -> None:
        """Log what a merge keeps, by the object it stays under."""
        under: Dict[str, List[str]] = {}
        for child, place in plan.kept + plan.shapes:
            under.setdefault(place, []).append(child.rsplit("|", 1)[-1])
        for place, names in under.items():
            self.logger.info(f"{said} under '{place}': {', '.join(names)}")

    @staticmethod
    def _stays(plan: _Merge) -> str:
        """What to say of an object left out for the scene's own, preserved."""
        return f"'{plan.existing}' stays as it is ({plan.why})"

    def _put_in_place(self, obj, merge: bool, whole: bool) -> str:
        """Put *obj* at its place in the scene, still in its import namespace;
        in a merge, instead of the object it stands for (:meth:`_merge_target`),
        whose keys it takes, and what else that one has and the source has not.

        Returns:
            Why that object is preserved, and *obj* not placed; empty when it is.
        """
        self._space = _HierarchySyncInternal._node_name(obj).partition(":")[0]
        parts = self._parts_of(obj, whole)
        plan = self._merge_plan(obj, parts) if merge else _Merge()
        existing, why = plan.existing, plan.why
        if existing and not why:
            try:
                plan.replaced.hand_over()
                why = self._hand_over_keys(existing, obj)
            except RuntimeError as e:  # the old one still has it all
                why = str(e).strip()
        if why:
            # Another target may hang under it: then it goes with the import.
            if whole or not cmds.listRelatives(str(obj), children=True, type="transform"):
                try:
                    cmds.delete(str(obj))
                except RuntimeError:
                    pass  # locked: the import's cleanup takes it
            return self._stays(plan._replace(why=why))

        self._build_parent_chain_and_reparent(obj)
        if existing:
            self.logger.debug(f"Replacing existing object: {existing}")
            # First: with the import goes, on a cancel, all that hangs in it.
            uuid = next(iter(parts.values()))
            if whole:
                self._ensure_subtree_out_of_namespace(uuid, allow_auto_rename=True)
            else:
                node = _HierarchySyncInternal._node_from_uuid(uuid)
                self._force_rename_out_of_namespace(node, allow_auto_rename=True)
            for child, place in plan.kept:
                self._move_under(
                    child, _HierarchySyncInternal._node_from_uuid(parts[place])
                )
            for shape, place in plan.shapes:
                parent = _HierarchySyncInternal._node_from_uuid(parts[place])
                cmds.parent(shape, parent, shape=True, relative=True)
            self._log_kept(plan, "Kept")
            self._delete_replaced(existing, [old for old, _new in plan.replaced.pairs])
        return ""

    @staticmethod
    @contextlib.contextmanager
    def _unlocked(node: str):
        """Have *node* unlocked for a while, in which its path may change."""
        uuid = cmds.ls(node, uuid=True)
        locked = (cmds.lockNode(node, query=True, lock=True) or [False])[0]
        if locked:
            cmds.lockNode(node, lock=False)
        try:
            yield
        finally:
            node = cmds.ls(uuid, long=True) if locked else ()
            if node:
                cmds.lockNode(node[0], lock=True)

    @classmethod
    def _move_under(cls, node: str, parent: Optional[str] = None) -> None:
        """Put *node* under *parent*, or at the scene's root, where it stands in the
        world, locked or not."""
        above = (cmds.listRelatives(node, parent=True, fullPath=True) or [None])[0]
        if above == (cmds.ls(parent, long=True)[0] if parent else None):
            return
        # Its channels do not change then: they may be driven.
        relative = cls._same_place(above, parent) or not cmds.getAttr(
            f"{node}.inheritsTransform"
        )
        with cls._unlocked(node):
            locks = [
                plug.rsplit(".", 1)[-1]
                for plug in (() if relative else cls._channels(node))
                if cmds.getAttr(plug, lock=True)
            ]
            for channel in locks:
                cmds.setAttr(f"{node}.{channel}", lock=False)
            to = [parent] if parent else []
            root = {} if parent else {"world": True}
            node = cmds.parent(node, *to, relative=relative, **root)[0]
            for channel in locks:
                cmds.setAttr(f"{node}.{channel}", lock=True)

    @staticmethod
    def _delete_replaced(existing, under: Sequence[str] = ()) -> None:
        """Delete *existing*, a locked stub too, and those *under* it."""
        for node in (existing, *under):
            HierarchySync._unlock_if_stub(node)
        cmds.delete(str(existing))

    @staticmethod
    def _why_preserved(existing) -> str:
        """Why *existing* cannot be replaced, empty when it can: it is referenced,
        ambiguous, drives animation elsewhere, or it or what is under it has
        animation that a replacement cannot take."""
        name = str(existing)

        # Ambiguous short name — operating on it could hit the wrong node.
        matches = cmds.ls(name) or []
        if len(matches) > 1:
            return f"name is ambiguous — {len(matches)} matches"

        # Referenced nodes cannot be deleted.
        try:
            if cmds.referenceQuery(name, isNodeReferenced=True):
                return "node is referenced"
        except Exception:
            pass

        # The node (or its subtree) drives animation on OTHER nodes — as a
        # driven-key driver, constraint target, expression input, or motion
        # path source.  Deleting it would silently break those nodes.
        external = HierarchySync._external_animation_dependents(name)
        if external:
            return f"drives animation elsewhere: {', '.join(sorted(external)[:5])}"

        if not HierarchySync._has_animation_data(existing, check_descendants=True):
            return ""

        classification = HierarchySync._classify_animation(existing)
        has_non_transferable = (
            classification["constraints"]
            or classification["expressions"]
            or classification["driven_keys"]
            or classification["motion_paths"]
            or classification["has_anim_layers"]
        )

        # Check descendants for any animation
        descendants = (
            cmds.listRelatives(
                name, allDescendents=True, type="transform", fullPath=True
            )
            or []
        )
        descendant_animated = any(
            HierarchySync._has_animation_data(d) for d in descendants
        )

        # The root node's OWN shape may carry keyed animation (camera
        # focalLength, light intensity/color, shape visibility) that the
        # transform-only classification and transfer path below cannot move.
        own_shapes = cmds.listRelatives(name, shapes=True, fullPath=True) or []
        shape_animated = any(
            HierarchySync._node_has_animation_connections(s) for s in own_shapes
        )

        if has_non_transferable or descendant_animated or shape_animated:
            reasons = []
            if classification["constraints"]:
                reasons.append(f"{len(classification['constraints'])} constraint(s)")
            if classification["expressions"]:
                reasons.append(f"{len(classification['expressions'])} expression(s)")
            if classification["driven_keys"]:
                reasons.append(f"{len(classification['driven_keys'])} driven key(s)")
            if classification["motion_paths"]:
                reasons.append(f"{len(classification['motion_paths'])} motion path(s)")
            if classification["has_anim_layers"]:
                reasons.append("anim layers")
            if descendant_animated:
                reasons.append("animated descendants")
            if shape_animated:
                reasons.append("shape animation")
            return f"has {', '.join(reasons)}"
        return ""

    def _hand_over_keys(self, existing, replacement) -> str:
        """Give the keys on *existing*, which nothing else animates, to
        *replacement*: why that could not be, empty when it is done."""
        if not HierarchySync._has_animation_data(existing):
            return ""
        with self._unlocked(str(replacement)):
            result = HierarchySync._transfer_anim_curves(
                existing, replacement, logger=self.logger
            )
        if result["skipped"]:
            reasons = ", ".join(skip["reason"] for skip in result["skipped"])
            return f"could not transfer: {reasons}"
        self.logger.debug(
            f"Transferred {result['transferred']} anim curve(s) "
            f"from '{existing}' to replacement ({result['method']})"
        )
        return ""

    # -- hierarchy (pull_children=True) --------------------------------

    def _integrate_hierarchy(
        self, obj, clean_name: str, *, merge: bool, allow_auto_rename: bool
    ) -> str:
        """Pull an entire hierarchy rooted at *obj* into the scene.

        The node is tracked by UUID — every rename/reparent below
        invalidates the *obj* name string.
        """
        uuid = _HierarchySyncInternal._uuid_of(obj)
        try:
            why = self._put_in_place(obj, merge, whole=True)
            if why:
                return why

            # The cleanup deletes whatever is left in the import's namespace.
            self._ensure_subtree_out_of_namespace(
                uuid, allow_auto_rename=allow_auto_rename
            )

            if merge:
                self._take_name(uuid, clean_name)
        except Exception as e:
            return self._place_at_root(uuid, clean_name, e)
        return ""

    # -- single object (pull_children=False) ---------------------------

    def _integrate_single(
        self, obj, clean_name: str, *, merge: bool, allow_auto_rename: bool
    ) -> str:
        """Pull a single object (no children) into the scene."""
        uuid = _HierarchySyncInternal._uuid_of(obj)
        try:
            why = self._put_in_place(obj, merge, whole=False)
            if why:
                return why

            # Single objects don't carry a subtree, but may still have a
            # namespace prefix that needs stripping.
            node = _HierarchySyncInternal._node_from_uuid(uuid) or str(obj)
            self._force_rename_out_of_namespace(
                node, allow_auto_rename=allow_auto_rename
            )
            if merge:
                self._take_name(uuid, clean_name)
        except Exception as e:
            return self._place_at_root(uuid, clean_name, e)
        return ""

    # -- namespace guards ----------------------------------------------

    def _is_imported(self, path: str) -> bool:
        """Whether the node at *path* is the import's by its name: one the scene had
        keeps its own namespace, under a pulled object too."""
        return path.rsplit("|", 1)[-1].startswith(f"{self._space}:")

    def _force_rename_out_of_namespace(
        self, path: str, allow_auto_rename: bool = False
    ) -> None:
        """Rename the node at *path* out of the import's namespace, locked or not. A
        warning says that it could not leave it: it goes with the import then."""
        if not cmds.objExists(path) or not self._is_imported(path):
            return
        uuid = _HierarchySyncInternal._uuid_of(path)
        with self._unlocked(path):
            _HierarchySyncInternal._rename_node_removing_namespace(
                path, allow_maya_auto_rename=allow_auto_rename, logger=self.logger
            )
        node = _HierarchySyncInternal._node_from_uuid(uuid)
        if node and self._is_imported(node):
            self.logger.warning(
                f"Pulled node is still in an import namespace — namespace "
                f"cleanup may delete it: {node}"
            )

    def _ensure_subtree_out_of_namespace(
        self, uuid: Optional[str], allow_auto_rename: bool = False
    ) -> None:
        """Rename the node with *uuid*, and what is the import's under it, out of the
        import's namespace (deepest first, so that the paths above stay valid)."""
        node = _HierarchySyncInternal._node_from_uuid(uuid)
        if not node:
            return
        below = cmds.listRelatives(node, allDescendents=True, fullPath=True) or []
        for path in sorted([node, *below], key=lambda p: p.count("|"), reverse=True):
            self._force_rename_out_of_namespace(
                path, allow_auto_rename=allow_auto_rename
            )

    # -- shared helpers ------------------------------------------------

    def _take_name(self, uuid: Optional[str], clean_name: str) -> None:
        """Name the node with *uuid*, out of its import, *clean_name*, which the object it
        replaced had until now. Maya numbers it where another has that name."""
        node = _HierarchySyncInternal._node_from_uuid(uuid)
        if (
            node
            and not self._is_imported(node)
            and _HierarchySyncInternal._node_name(node) != clean_name
        ):
            with self._unlocked(node), contextlib.suppress(RuntimeError):
                cmds.rename(node, clean_name)

    def _build_parent_chain_and_reparent(self, obj):
        """Build the parent hierarchy for *obj* in the current scene, then reparent it.

        Reads the object's full DAG path, strips namespaces from each
        component, and rebuilds the ancestor chain via the parent-relative
        ``_ensure_parent_chain`` walk — a global name lookup could match an
        unrelated same-named node anywhere in the scene and parent the pull
        under the wrong node (or error on an ambiguous name).  Finally
        parents *obj* under the deepest ancestor (or at world).
        """
        original_path = cmds.ls(str(obj), l=True)[0]
        cleaned = HierarchySync.clean_hierarchy_path(original_path.lstrip("|"))

        target_parent = "|" in cleaned and HierarchySync._ensure_parent_chain(
            cleaned, tag_stubs=False
        )
        if target_parent:
            HierarchySync._unlock_if_stub(target_parent)
            self._move_under(str(obj), str(target_parent))
            HierarchySync._relock_if_stub(target_parent)
        else:
            self._move_under(str(obj))

    def _place_at_root(self, uuid: str, clean_name: str, error: Exception) -> str:
        """Put the node with *uuid*, which *error* kept from its place, at the
        scene's root, where the cleanup leaves it: what to say of it. Where it cannot be
        put there either, it goes with the import."""
        self.logger.debug(f"Full traceback: {traceback.format_exc()}")
        why = str(error).strip()
        node = _HierarchySyncInternal._node_from_uuid(uuid)
        if not node:
            return why
        try:
            self._move_under(node)
        except RuntimeError:
            return why
        if self.pull_children:
            self._ensure_subtree_out_of_namespace(uuid, allow_auto_rename=True)
        node = _HierarchySyncInternal._node_from_uuid(uuid)
        with self._unlocked(node):
            name = _HierarchySyncInternal._rename(node, clean_name)
        return f"it is at the scene's root, as '{name}': {why}"


# Export the main classes and key functions
__all__ = [
    "HierarchySync",
    "ObjectSwapper",
    "MayaObjectMatcher",
    "HierarchyMapBuilder",
    "MAYA_DEFAULT_CAMERAS",
]
# --------------------------------------------------------------------------------------------

if __name__ == "__main__":
    ...

# --------------------------------------------------------------------------------------------
# Notes
# --------------------------------------------------------------------------------------------
