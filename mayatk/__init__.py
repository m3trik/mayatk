# !/usr/bin/python
# coding=utf-8
from pythontk.core_utils.module_resolver import bootstrap_package


__package__ = "mayatk"
__version__ = "0.42.0"

"""Dynamic Attribute Resolver for Module-based Packages

``bootstrap_package`` wires a :class:`ModuleAttributeResolver` into this package so classes,
methods, and helper APIs (``configure_resolver``, ``build_dictionaries``, ``export_all``,
``import_module``) remain available while keeping this module lean.
"""

# Unified include dictionary supporting both simple modules and nested module paths
DEFAULT_INCLUDE = {
    # Namespace main modules (full dotted path, wildcard-scanned). The "*" is
    # deliberate, not legacy laxness: the resolver's wildcard AST scan also
    # publishes each class's public methods as package attributes (e.g.
    # ``mtk.get_parent`` -> ``NodeUtils.get_parent``) — a surface an explicit
    # name list cannot express (explicit entries resolve module-level names
    # only). Prefer explicit full-path + name-list entries for NEW modules.
    "anim_utils._anim_utils": "*",
    "cam_utils._cam_utils": "*",
    "cam_utils.camera_visibility": ["CameraVisibility"],
    "core_utils._core_utils": "*",
    "display_utils._display_utils": "*",
    "edit_utils._edit_utils": "*",
    "edit_utils.target_weld": "TargetWeld",
    "env_utils._env_utils": "*",
    "mat_utils._mat_utils": "*",
    "node_utils._node_utils": "*",
    "node_utils.data_nodes": "*",
    "rig_utils._rig_utils": "*",
    "ui_utils._ui_utils": "*",
    "uv_utils._uv_utils": "*",
    # A tool tried over awkward scenes (development only): mtk.Trial(tool).run().
    "testing.trial": ["Trial"],
    "testing.trial_host": ["MayaTrialHost"],
    "uv_utils.texture_transfer": "TextureTransfer",
    # Texture Combine engine (its panel is tentacle's shared Texture Combine tool).
    "uv_utils.texture_combine.texture_combine": ["TextureCombine"],
    "xform_utils._xform_utils": "*",
    "nurbs_utils._nurbs_utils": "*",
    "light_utils._light_utils": "*",
    # Animation utilities
    "anim_utils.scale_keys": "*",
    "anim_utils.stagger_keys": "*",
    "anim_utils.segment_keys": "SegmentKeys",
    "anim_utils.smart_bake._smart_bake": "SmartBake",
    "anim_utils.world_fit_bake": "WorldFitBake",
    "anim_utils.deformation": "Deformation",
    "anim_utils.ma_settling": "MaSettling",
    "anim_utils.smart_bake.bake_session": "RestoreResult",
    "anim_utils.shots.shot_sequencer._shot_sequencer": ["ShotSequencer", "ShotBlock"],
    "anim_utils.shots.shot_sequencer.sequencer_host": "SequencerHost",
    # The one store (``ptk.ShotStore``, re-exported) and the Maya half it is
    # injected with.
    "anim_utils.shots._shots": ["ShotStore", "MayaShotsHost"],
    "anim_utils.shots._detection": "Detection",
    "anim_utils.shots.shot_manifest.manifest_host": "ManifestHost",
    # Key stash — key clips parked out of the working animation (Maya adapter
    # over ``ptk.KeyStash``); its panel is tentacle's shared Key Stash tool.
    "anim_utils.key_stash._key_stash": "KeyStash",
    "anim_utils.blendshape_animator._blendshape_animator": "BlendshapeAnimator",
    # Playblast exporter engine + its result records (its panel is tentacle's).
    "anim_utils.playblast_exporter": [
        "PlayblastExporter",
        "ExportTarget",
        "CaptureResult",
        "ExportResult",
    ],
    # Attribute utils
    "node_utils.attributes._attributes": ["Attributes"],
    # The Channels table's API (its panel is tentacle's shared Channels tool).
    "node_utils.attributes.channels._channels": "Channels",
    "audio_utils.audio_clips._audio_clips": "AudioClips",
    # Audio utils
    "audio_utils._audio_utils": "AudioUtils",
    "audio_utils.compositor": "Compositor",
    "audio_utils.segments": "AudioSegment",
    # Core utils - specific classes
    "core_utils.components": "Components",
    "core_utils.auto_instancer._auto_instancer": "AutoInstancer",
    "core_utils.mash->Mash": "*",
    # Every plug-in load goes through one door, by name.
    "core_utils.plugins._plugins": "Plugins",
    "core_utils.preview": "Preview",
    "core_utils.script_job_manager": "ScriptJobManager",
    # OpenMaya edits as one ordinary undo step (Maya's own ufeCmd carries them).
    "core_utils.undo_recorder": "UndoRecorder",
    # Lengths and angles by the kind of query that read them (internal vs working).
    "core_utils.units": "Units",
    # Rays through the scene's meshes (a ptk.ProbeRays), for what any tool asks by sight.
    "core_utils.mesh_rays": "MeshRays",
    "core_utils.diagnostics->Diagnostics": "*",
    "core_utils.diagnostics.scene_diag": "SceneDiagnostics",
    "core_utils.diagnostics.mesh_diag": "MeshDiagnostics",
    "core_utils.diagnostics.transform_diag": "TransformDiagnostics",
    "core_utils.diagnostics.scene_audit": "SceneAnalyzer",
    "core_utils.diagnostics.audit_records": [
        "SceneInfoSection",
        "SceneReport",
        "AnalysisManifest",
        "SummaryStats",
        "BudgetStats",
        "TextureStats",
        "PipelineStats",
        "OffenderLists",
        "AssetRecord",
        "MeshRecord",
        "MaterialRecord",
        "Finding",
        "FixAction",
        "BudgetDelta",
        "ParetoEntry",
        "TextureFile",
        "MissingTexture",
        "SharedTexture",
        "MaterialSplit",
        "MaterialAudit",
        "SceneOverview",
        "SlotStats",
        "InstanceStats",
        "AuditProfile",
    ],
    # Edit utils - specific classes
    "edit_utils.selection": "Selection",
    "edit_utils.naming._naming": "Naming",
    "edit_utils.primitives": "Primitives",
    "edit_utils.snap": "Snap",
    "edit_utils.lods": "LodUtils",
    "edit_utils.macros._macros": "Macros",
    "edit_utils.bevel": "Bevel",
    "edit_utils.bridge": "Bridge",
    "edit_utils.cut_on_axis": "CutOnAxis",
    "edit_utils.duplicate_grid": "DuplicateGrid",
    "edit_utils.duplicate_linear": "DuplicateLinear",
    "edit_utils.duplicate_radial": "DuplicateRadial",
    "edit_utils.dynamic_pipe": "DynamicPipe",
    # Curtain: the tool's API (``Curtain``, what the shared panel calls) and its
    # wire rig (``btk.Curtain`` / ``btk.CurtainRig`` twins). The drape engine,
    # ``Rail`` + ``CurtainMesh`` (same names in blendertk), stays unregistered.
    "edit_utils.curtain._curtain": ["Curtain", "CurtainRig"],
    "edit_utils.rack_builder": [
        "RackBuilder",
        "RackSpec",
        "BaySpec",
        "OccupantSpec",
        "EIA310",
    ],
    # Display utils
    "display_utils.color_id": "ColorId",
    "display_utils.exploded_view": "ExplodedView",
    # Environment utilities
    "env_utils.devtools": "*",
    "env_utils.command_ports": "CommandPorts",
    "env_utils.maya_scene_files": ["MayaSceneFiles", "MayaWindowSceneFiles"],
    "env_utils.workspace_manager": "WorkspaceManager",
    "env_utils.workspace_map": "WorkspaceMap",
    "env_utils.namespace_sandbox": "NamespaceSandbox",
    "env_utils.reference_manager._reference_manager": ["ReferenceManager"],
    # ``ScriptConsole`` is the class this module DEFINES; the previous
    # "ScriptOutput" entry named uitk's widget, which the module merely imports
    # — so ``mtk.ScriptOutput`` resolved to a uitk class leaking through this
    # namespace while ``mtk.ScriptConsole`` (what the editors slot calls) did
    # not resolve at all. Mirrors blendertk's ``env_utils.script_output`` entry.
    "env_utils.script_output": "ScriptConsole",
    "env_utils.hierarchy_sync._hierarchy_sync": [
        "HierarchySync",
        "ObjectSwapper",
    ],
    # What the shared Hierarchy Sync panel asks of the scene (its panel is tentacle's).
    "env_utils.hierarchy_sync.hierarchy_sync_session": "HierarchySyncSession",
    "env_utils.hierarchy_sync.scene_data_sidecar": "SceneDataSidecar",
    # The open scene's census in pythontk's shape, held against itself after a trip.
    "env_utils.scene_census": "SceneCensus",
    "env_utils.fbx_utils": "FbxUtils",
    # USD import/export over the native mayaUsd runtime — the USD sibling of
    # FbxUtils (mirrored by blendertk's ``env_utils.usd``: mtk.UsdUtils ↔
    # btk.UsdUtils). Zero-dep USDZ packaging composes pythontk's UsdzPackager.
    "env_utils.usd": "UsdUtils",
    "env_utils.scene_import": "SceneImport",
    # Blender bridge engine — one-way send of the selection to a fresh Blender (its panel
    # is tentacle's DCC Bridge, the Blender Bridge in Maya).
    # Counterpart of blendertk's ``MayaBridge``.
    "env_utils.blender_bridge._blender_bridge": ["BlenderBridge", "ForeignSceneBridge"],
    # Maya's half of a lightmap bake run in Blender: the tool the bake's script names.
    "env_utils.blender_bridge.blender_lightmap_bake": "BlenderLightmapBake",
    # Pull direction — import a .blend into the CURRENT Maya scene via a headless
    # Blender FBX round-trip. Counterpart of blendertk's ``MayaSceneImport`` /
    # ``btk.import_maya_scene``.
    "env_utils.blender_bridge._scene_import": "BlenderSceneImport",
    # Maya's halves of a send: whether a scope holds rig logic, and the scene saved as a
    # ``.ma`` for Blender to read.
    "env_utils.rig_census": "RigCensus",
    "env_utils.ma_saving": "MaSaving",
    # Live browser / WebXR preview — a hand-off bridge whose target is a loopback
    # PreviewServer rather than an app. Counterpart of blendertk's ``WebXrPreview``.
    "env_utils.webxr_preview": "WebXrPreview",
    # The Unity hand-off's Maya half (``btk.UnityBridge`` twin); its panel is extapps'
    # Unity Scripts app, opened by tentacle with this engine injected.
    "env_utils.unity_bridge._unity_bridge": "UnityBridge",
    # What every bridge panel asks of the host: scope, closure, package install.
    "env_utils.handoff_export": "BridgeHost",
    # Material utils
    "mat_utils.game_shader": "GameShader",
    "light_utils.hdr_manager": "HdrManager",
    "mat_utils.arnold_bridge": "ArnoldBridge",
    "mat_utils.render_opacity.render_effects": "RenderEffects",
    "mat_utils.render_opacity.attribute_mode": "OpacityAttributeMode",
    "mat_utils.image_to_plane._image_to_plane": "ImageToPlane",
    "mat_utils.mat_converter": "MatConverter",
    # Texture Path Editor's engine (its panel is tentacle's shared tool).
    "mat_utils.texture_path_editor": "TexturePathEditor",
    # ``shader_templates`` is a PACKAGE whose ``__init__`` is docstring-only, so the
    # class has to be named through its inner module, exactly as its
    # ``render_opacity`` / ``image_to_plane`` siblings above do.
    "mat_utils.shader_templates._shader_templates": "ShaderTemplates",
    "mat_utils.mat_manifest": "MatManifest",
    # The ``materials`` record's producer (``FbxUtils.PRODUCERS``): every
    # exported material stated as glTF states it. Mirror of blendertk's.
    "env_utils.material_records": "MaterialRecords",
    "mat_utils.mat_snapshot": "MatSnapshot",
    "mat_utils.shader_converter": "ShaderConverter",
    # Marmoset Bridge
    "mat_utils.marmoset_bridge._marmoset_bridge": "MarmosetBridge",
    # Substance Bridge
    "mat_utils.substance_bridge._substance_bridge": "SubstanceBridge",
    # Texture baking (bake an object's shaded surface to a texture)
    "mat_utils.texture_baker": "TextureBaker",
    # Emissive groups: the API, pythontk's model over the Maya half (its panel is
    # tentacle's).
    "mat_utils.emissive_groups": "EmissiveGroups",
    # Render utils
    "render_utils._render_utils": "RenderUtils",
    # Light utils. Lightmap Baker's and Light Rigs' panels are tentacle's tools
    # (Light Rigs is Maya-only: tentacle's slots/tools HOSTS).
    "light_utils.lightmap_baker.lightmap_baker": "LightmapBaker",
    # The bake's Exclude / Isolate sets (the shared panel's rows read them).
    "mat_utils.bake_sets": ["BakeSourceSet", "LightmapExcludeSet", "LightmapIsolateSet"],
    "light_utils.lightmap_baker.lightmap_records": "LightmapRecords",
    "light_utils.light_rig": "LightRig",
    # Maya's light read and build, in UsdLux's terms (pythontk.LightStatement).
    "light_utils.light_statements": "LightStatements",
    "light_utils.light_layer_baker": "LightLayerBaker",
    # UI utils
    "ui_utils.calculator": "CalculatorController",
    "ui_utils.cancel_provider": "MayaCancelProvider",
    "ui_utils.channel_box": "ChannelBox",
    "ui_utils.hotkey_collisions": "HotkeyCollisions",
    "ui_utils.maya_native_menus": "MayaNativeMenus",
    "ui_utils.maya_ui_handler": "MayaUiHandler",
    # What a uitk marking menu needs from Maya (uitk.MarkingMenuHost); tentacle's
    # launcher builds its menu with it. Mirror of btk.BlenderMarkingMenuHost.
    "ui_utils.maya_marking_menu_host": "MayaMarkingMenuHost",
    "ui_utils.node_icons": "NodeIcons",
    "ui_utils.style_setter._style_setter": "StyleSetter",
    # Transform utils
    "xform_utils.matrices": "Matrices",
    "xform_utils.pivot_watcher": "PivotWatcher",
    # NURBS utils
    "nurbs_utils.image_tracer": "ImageTracer",
    "nurbs_utils.curve_to_tube": "CurveToTube",
    # Rig utils
    "rig_utils.controls": ["Controls", "ControlNodes"],
    "rig_utils.shadow_rig._shadow_rig": "ShadowRig",
    "rig_utils.shadow_rig.shadow_preview": "ShadowPreview",
    "rig_utils.telescope_rig": "TelescopeRig",
    "rig_utils.wheel_rig": "WheelRig",
    "rig_utils.tube_rig._tube_rig": "TubeRig",
    "rig_utils.articulated_rig._articulated_rig": "ArticulatedRig",
    "rig_utils.articulated_rig.grab_tool": "ArticulatedRigGrab",
    "rig_utils.tube_rig.strategies": ["TubeStrategy", "TubeRigBundle"],
    "rig_utils.tube_rig.tube_path": "TubePath",
    "rig_utils.skinning": ["SkinUtils", "CurveWeights"],
    # UV utils
    "uv_utils.rizom_bridge._rizom_bridge": "RizomUVBridge",
    # Scene exporter
    "env_utils.scene_exporter._scene_exporter": "SceneExporter",
    "env_utils.scene_exporter.task_manager": "TaskManager",
}

#: Public names that left this package (CODE_STANDARD section 5): no alias, so a
#: read raises MovedNameError naming the new home. ``{name: (new home, version)}``;
#: a move adds its names here in the same change set.
MOVED_NAMES = {
    # A placement is read whole, and a sandbox names its own namespace (2026-12-31).
    "MaterialRecords.UNSTATED_PLACEMENT": ("mayatk.MaterialRecords.PLACED_BY", "0.42.0"),
    "NamespaceSandbox.DRY_RUN_NAMESPACE": ("(removed: each sandbox makes a namespace of its own)", "0.42.0"),
    # What a reference may be baked from is the converter's to say (2026-12-29).
    "env_utils.blender_bridge.BAKE_SOURCE_EXTENSIONS": ("mayatk.BlenderSceneImport.SCENE_EXTENSIONS and DIRECT_EXTENSIONS", "0.42.0"),
    # Every app starts through one runner; what was Maya's alone is its ports (2026-12-26).
    "MayaConnection": ("mayatk.MayaSceneFiles.operation_host (a script in a Maya of its own; MayaWindowSceneFiles for one with its window), mayatk.CommandPorts (this session's ports)", "0.42.0"),
    "MayaConnection.MAYA_DISCOVERY": ("mayatk.MayaSceneFiles.APP", "0.42.0"),
    "MayaConnection.open_command_ports": ("mayatk.CommandPorts.open", "0.42.0"),
    "MayaConnection.close_command_ports": ("mayatk.CommandPorts.close", "0.42.0"),
    "MayaConnection.toggle_command_ports": ("mayatk.CommandPorts.toggle", "0.42.0"),
    "MayaConnection.reload_modules": ("pythontk.ModuleReloader", "0.42.0"),
    # The Graph view is one class for both hosts, over what `SequencerHost` answers (2026-12-26).
    "anim_utils.shots.shot_sequencer.GraphSync": ("tentacle.slots.tools._shot_sequencer.graph_sync.GraphSync", "0.42.0"),
    "SequencerHost.graph_sync_cls": ("tentacle.slots.tools._shot_sequencer.graph_sync.GraphSync", "0.42.0"),
    # Which keys a panel row draws is decided in pythontk (2026-12-25).
    "KEY_PROXIMITY_EPS": ("removed: a detail of pythontk.core_utils.engines.shots.segment_collector.SegmentCollector", "0.42.0"),
    # The sandbox imports a small part cut out of a file, whatever its format (2026-12-25).
    "env_utils.MayaImporter": ("mayatk.NamespaceSandbox.import_with_namespace", "0.42.0"),
    "env_utils.FBXImporter": ("mayatk.NamespaceSandbox.import_with_namespace (or mayatk.FbxUtils.import_scene)", "0.42.0"),
    "env_utils.BlenderImporter": ("mayatk.NamespaceSandbox.import_with_namespace (or mayatk.BlenderSceneImport.convert_file)", "0.42.0"),
    "env_utils.CameraTracker": ("removed: an import brings none of Maya's own cameras", "0.42.0"),
    "NamespaceSandbox.import_for_analysis": ("mayatk.NamespaceSandbox.import_with_namespace", "0.42.0"),
    "NamespaceSandbox.import_objects_for_swapping": ("mayatk.NamespaceSandbox.import_with_namespace", "0.42.0"),
    "NamespaceSandbox.import_to_target_scene": ("removed: with the target open, mayatk.HierarchySyncSession.pull", "0.42.0"),
    "NamespaceSandbox.export_objects_to_temp": ("mayatk.CoreUtils.export_selected (to a pythontk.TempArtifacts path)", "0.42.0"),
    "NamespaceSandbox.get_supported_formats": ("mayatk.HierarchySyncSession.reference_formats", "0.42.0"),
    "NamespaceSandbox.find_objects_in_namespace": ("mayatk.env_utils.hierarchy_sync._hierarchy_sync.MayaObjectMatcher.find_matches", "0.42.0"),
    "NamespaceSandbox.find_objects_with_hierarchy_matching": ("mayatk.env_utils.hierarchy_sync._hierarchy_sync.MayaObjectMatcher.find_matches", "0.42.0"),
    "NamespaceSandbox.get_namespace_hierarchy": ("removed: import_with_namespace answers the full paths of what it brought", "0.42.0"),
    "NamespaceSandbox.cleanup_namespace": ("mayatk.NamespaceSandbox.cleanup_import", "0.42.0"),
    "NamespaceSandbox.cleanup_analysis_namespace": ("mayatk.NamespaceSandbox.cleanup_import", "0.42.0"),
    "NamespaceSandbox.get_imported_cameras": ("removed: an import brings none of Maya's own cameras", "0.42.0"),
    "NamespaceSandbox.cleanup_imported_cameras": ("removed: an import brings none of Maya's own cameras", "0.42.0"),
    # A combine's inputs are pythontk's, shared by both hosts (2026-12-23).
    "CombineInputs": ("pythontk.CombineInputs", "0.42.0"),
    # The Marmoset bake is a tool its script names, not the bridge's own code (2026-12-24).
    "MarmosetBridge.source_material_name": ("mayatk.mat_utils.marmoset_bridge.marmoset_bake.MarmosetBake.source_material_name", "0.42.0"),
    "MarmosetBridge.baked_material_name": ("mayatk.mat_utils.marmoset_bridge.marmoset_bake.MarmosetBake.baked_material_name", "0.42.0"),
    "MarmosetBridge.texture_set_aliases": ("mayatk.mat_utils.marmoset_bridge.marmoset_bake.MarmosetBake.texture_set_aliases", "0.42.0"),
    "MarmosetBridge.BAKED_SUFFIX": ("mayatk.mat_utils.marmoset_bridge.marmoset_bake.MarmosetBake.BAKED_SUFFIX", "0.42.0"),
    "MarmosetBridge.COINCIDENT_FRACTION": ("mayatk.mat_utils.marmoset_bridge.marmoset_bake.MarmosetBake.COINCIDENT_FRACTION", "0.42.0"),
    "MarmosetBridge.build_bake_pairs_manifest": ("mayatk.mat_utils.marmoset_bridge.marmoset_bake.MarmosetBake.pairs (over HOST.meshes)", "0.42.0"),
    "MarmosetBridge.baked_texture_dir": ("mayatk.mat_utils.marmoset_bridge.marmoset_bake.MarmosetBake.HOST.texture_dir", "0.42.0"),
    "MarmosetBridge.BAKED_TEXTURE_SUBDIR": ("mayatk.mat_utils.marmoset_bridge.marmoset_bake.MarmosetBake.HOST.TEXTURE_SUBDIR", "0.42.0"),
    "MarmosetBridge.source_model_path_for": ("mayatk.mat_utils.bake_sets.BakeSourceSet.companion_path", "0.42.0"),
    # The Blendshape Animator is one model over a host adapter, shared with blendertk (2026-12-23).
    "anim_utils.blendshape_animator.Creator": ("pythontk.BlendshapeAnimatorBase (edit_weight_based, edit_frame_based)", "0.42.0"),
    "anim_utils.blendshape_animator.Applicator": ("pythontk.BlendshapeAnimatorBase.apply_tweens", "0.42.0"),
    "anim_utils.blendshape_animator.ApplyStatus": ("pythontk.TweenStatus", "0.42.0"),
    "anim_utils.blendshape_animator.Target": ("pythontk.BlendshapeTween", "0.42.0"),
    "anim_utils.blendshape_animator.Targets": ("pythontk.BlendshapeAnimatorBase.tween_topology (a setup's own tweens)", "0.42.0"),
    "anim_utils.blendshape_animator.Validator": ("pythontk.BlendshapeAnimatorBase (has_setup, diagnose_topology_issues)", "0.42.0"),
    "anim_utils.blendshape_animator.Keyframes": ("mayatk.anim_utils.blendshape_animator.blendshape_host.MayaBlendshapeHost (keys, set_keys, try_weight)", "0.42.0"),
    "anim_utils.blendshape_animator.BlendshapeHistory": ("removed: MayaBlendshapeHost.blendshape_of finds a mesh's blendShape", "0.42.0"),
    "anim_utils.blendshape_animator.Recovery.recover_with_targets": ("mayatk.BlendshapeAnimator.recover_setup", "0.42.0"),
    # The embedding is one pass of the ones a written FBX takes; nothing ran it alone (2026-12-23).
    "FbxUtils.embed_dependencies": ("mayatk.FbxUtils.finish_deliverable (or pythontk.FbxMedia.embed_dependencies)", "0.42.0"),
    # Pure pxr, identical in mayatk and blendertk: written once in pythontk,
    # over the host's own USD (2026-12-02).
    "UsdUtils.author_lod_variants": ("pythontk.UsdLayers.author_lod_variants", "0.37.0"),
    "UsdUtils.expand_lod_variants": ("pythontk.UsdLayers.expand_lod_variants", "0.37.0"),
    "UsdUtils.skinning_methods": ("pythontk.UsdLayers.skinning_methods", "0.37.0"),
    # A light crosses the bridge as one statement in UsdLux's terms (sidecar
    # version 5, 2026-12-05): the factor table replaces the wattage anchor, and
    # the lights a statement holds are the table's.
    "BlenderBridge.WATTS_PER_INTENSITY": ("pythontk.LightFactors", "0.38.0"),
    "BlenderBridge.LIGHT_TYPES": ("mayatk.LightStatements", "0.38.0"),
    # The light rig is version 2 (2026-12-05): a light is its statement in
    # UsdLux's terms, read and built by mayatk.LightStatements.
    "MayaLightRigHost.defaults": ("pythontk.LightStatement.fallback (a key left out is UsdLux's fallback)", "0.38.0"),
    "MayaLightRigHost.gobo_filter": ("pythontk.LightRigPayload.upgrade (a version 2 light holds no gobo; the upgrade names one)", "0.38.0"),
    "LightRig.HOST_TYPES": ("pythontk.LightStatement.TYPES (a version 2 light's type)", "0.38.0"),
    "LightRig.KELVIN_ATTRS": ("pythontk.LightStatement (enableColorTemperature, colorTemperature)", "0.38.0"),
    # Lightmaps version 4 (2026-12-05): the record carries no light; the
    # export hands its lights to the highlight pass, which draws the strongest.
    "LightmapRecords.SPECULAR_LIGHT_LIMIT": ("pythontk.MeshConvert.HIGHLIGHT_MAX_LIGHTS", "0.38.0"),
    # Shadows version 4 states meters (2026-12-05): the quad's lift is the
    # record's, which every reader lifts by, in the rig's unit.
    "ShadowRig.GROUND_OFFSET": ("pythontk.ShadowRecord.GROUND_LIFT (meters)", "0.38.0"),
    # An alias of the manifest's own name that nothing read (2026-12-03).
    "BlenderSceneImport.SHOTS_SECTION": ("pythontk.HandoffManifest.SHOTS", "0.37.0"),
    # A hand-off carries each hand-set curve whole where its carrier states no
    # keys (USD, 2026-12-14); an FBX states its steps itself.
    "MayaExportMixin.stepped_keys": ("removed: a .ma carries each curve whole, its steps included", "0.41.0"),
    # A pull and an export keep every joint at its own level (2026-12-16).
    "SkinUtils.flatten_influences": ("removed: a skeleton crosses at its own levels (mayatk.SmartBake(keep_chains=True))", "0.41.0"),
    # The bakes a project keeps are the shared base's, one for both hosts (2026-12-16).
    "BAKE_CACHE_KIND": ("pythontk.ForeignSceneImport.BAKE_CACHE_KIND", "0.41.0"),
    "BAKE_SOURCE_SUFFIX": ("pythontk.ForeignSceneImport.BAKE_SOURCE_SUFFIX", "0.41.0"),
    # A bake's return is one document, declared once where both apps reach it (2026-12-17).
    "BlenderBridge.RETURN_MANIFEST_SUFFIX": ("pythontk.LightmapReturn.SUFFIX", "0.41.0"),
    "BlenderBridge.RETURN_MANIFEST_VERSION": ("pythontk.LightmapReturn.VERSION", "0.41.0"),
    # The lightmap bake is the tool its script names, apart from the bridge (2026-12-17).
    "BlenderBridge.bake_lightmaps": ("mayatk.BlenderLightmapBake.bake", "0.41.0"),
    "BlenderBridge.reassemble_lightmaps": ("mayatk.BlenderLightmapBake.reassemble", "0.41.0"),
    "BlenderBridge.LIGHTMAP_SECTION": ("pythontk.LightmapReturn.SPEC (its request section)", "0.41.0"),
    # The bridge to the other app is the toolkit's own name, ranked with the bridges;
    # EnvUtils, a library below them, no longer names it (2026-12-18).
    "EnvUtils.foreign_scene_bridge": ("mayatk.ForeignSceneBridge (the class itself)", "0.42.0"),
    "EnvUtils.foreign_scene_import": ("mayatk.ForeignSceneBridge.importer()", "0.42.0"),
    # What each shader calls a channel is pythontk's table, read with no Maya (2026-12-17).
    "LOBE_CHANNELS": ("mayatk.ShaderAttributeMap.LOBE_CHANNELS", "0.41.0"),
    # A rig from Blender is written as Maya's own text (2026-12-16).
    "RigGraphExtractor": (
        "mayatk.RigCensus (machinery, has_rig_logic); a rig is read from its saved scene, pythontk.MaReading.graph",
        "0.41.0",
    ),
    "RigGraphBuilder": ("pythontk.MaRigBuilder (writes the rig into a .ma, with no Maya)", "0.41.0"),
    # An assembly refuses a skin and the rigs here, and the Reference Manager no
    # longer lists what became one (2026-12-16).
    "AssemblyManager": (
        "removed: reference the file (mayatk.ReferenceManager.add_reference), or import it to rig it (import_references)",
        "0.41.0",
    ),
    # A shader template is a ``ptk.MaterialGraph`` document (2026-12-02): the
    # collector and the restorer are classmethods over it, each in its own
    # module, and the store reads and writes the file.
    "GraphSaver": ("mayatk.ShaderTemplates.save_template", "0.37.0"),
    "GraphCollector.collect_graph": (
        "mayatk.mat_utils.shader_templates.graph_collector.GraphCollector.collect",
        "0.37.0",
    ),
    "GraphRestorer.load_yaml": ("mayatk.ShaderTemplates.load_template", "0.37.0"),
    "GraphRestorer.restore_graph": (
        "mayatk.mat_utils.shader_templates.graph_restorer.GraphRestorer.restore",
        "0.37.0",
    ),
    "GraphRestorer.restore_connections": (
        "mayatk.mat_utils.shader_templates.graph_restorer.GraphRestorer.restore",
        "0.37.0",
    ),
    # The Scene Exporter's informational LOD listing retired with its row
    # (2026-11-10): every export reads the LOD groups, and the LODs row
    # decides what ships.
    "TaskManager.check_geometry_lod_suffix": ("mayatk.TaskManager.prepare_lods", "0.33.0"),
    # The Substance bridge runs scripts in Painter and finds a Painter by its
    # instance record (2026-11-05): the Painter row's values, no fixed port, no
    # code-evaluating op, no render template.
    "TARGET_AUTO": ("mayatk.mat_utils.substance_bridge.PAINTER_AUTO", "0.31.0"),
    "TARGET_NEW": ("mayatk.mat_utils.substance_bridge.PAINTER_NEW", "0.31.0"),
    "TARGET_CURRENT": ("mayatk.mat_utils.substance_bridge.PAINTER_AUTO (a script on a project runs where it is open)", "0.31.0"),
    "SubstanceEngine.ensure_rpc_plugin": ("mayatk.mat_utils.substance_bridge.SubstanceBridge.refresh_rpc_plugin", "0.31.0"),
    "SubstanceEngine.find_live_managed": ("mayatk.mat_utils.substance_bridge.SubstanceBridge.pick_painter", "0.31.0"),
    "Parameters.render_cli_context": ("mayatk.mat_utils.substance_bridge.SubstanceBridge.script_args", "0.31.0"),
    "Parameters.render_js_context": ("mayatk.mat_utils.substance_bridge.SubstanceBridge.script_args", "0.31.0"),
    "DEFAULT_RPC_PORT": ("mayatk.mat_utils.substance_bridge.substance_rpc.PainterRpcClient.painters", "0.31.0"),
    "PainterRpcClient.eval_js": ("mayatk.mat_utils.substance_bridge.substance_rpc.PainterRpcClient.run_script", "0.31.0"),
    "PainterRpcClient.eval_py": ("mayatk.mat_utils.substance_bridge.substance_rpc.PainterRpcClient.run_script", "0.31.0"),
    "eval_python": ("mayatk.mat_utils.substance_bridge.substance_rpc.PainterRpcClient.run_script", "0.31.0"),
    "js_evaluate": ("mayatk.mat_utils.substance_bridge.substance_rpc.PainterRpcClient.run_script", "0.31.0"),
    # Moved beside the one plug-in door (2026-10-03); their window closed. The
    # bare rows answer the flat names the wildcard ``EnvUtils`` exposed.
    "EnvUtils.is_plugin_loaded": ("mayatk.Plugins.is_loaded", "0.31.0"),
    "EnvUtils.load_plugin": ("mayatk.Plugins.load", "0.31.0"),
    "is_plugin_loaded": ("mayatk.Plugins.is_loaded", "0.31.0"),
    "load_plugin": ("mayatk.Plugins.load", "0.31.0"),
    # The constant-attribute table, its window closed (2026-11-03): read it
    # through ShaderAttributeMap.read_constant.
    "TextureCombine.SOURCE_UV_SET": ("removed: the combined picture knows its sources, no mesh keeps a set", "0.42.0"),
    "TextureTransfer.CONSTANT_ATTRS": (
        "mayatk.mat_utils.shader_attribute_map.ShaderAttributeMap.CONSTANT_ATTRS",
        "0.31.0",
    ),
    # The lightmap tier alias and the Get Scene Info section key, their
    # deprecation windows closed (2026-11-01): a tier name is looked up as
    # given, and the removed key's table is the Materials section.
    "LightmapBaker.preset_name": ("mayatk.LightmapBaker.from_preset", "0.30.0"),
    "SceneInfoSection.CATEGORIES": ("mayatk.SceneInfoSection.MATERIALS", "0.30.0"),
    # Removed with no caller left (2026-11-01): Maya's own MQtUtil.findControl
    # (with shiboken6.wrapInstance) embeds a native control.
    "wrap_control": ("maya.OpenMayaUI.MQtUtil.findControl", "0.30.0"),
    # The sections of live-scene state a GLB took beside its FBX: the FBX's
    # materials record states every material (removed 2026-10-31).
    "SceneState": ("mayatk.MaterialRecords", "0.30.0"),
    # The host seam's one convention: a model's host adapter is its HOST (2026-11-01).
    "EmissiveGroups.adapter": ("mayatk.EmissiveGroups.HOST", "0.30.0"),
    # The curtain drape, written once for both hosts (CurtainMesh subclasses it).
    "CurtainDrape": ("pythontk.CurtainDrape", "0.30.0"),
    "DuplicateRadialSlots": (
        "tentacle.slots.tools.duplicate_radial.DuplicateRadialSlots",
        "0.30.0",
    ),
    "EmissiveGroupsSlots": (
        "tentacle.slots.tools.emissive_groups.EmissiveGroupsSlots",
        "0.30.0",
    ),
    # The Shot Manifest panel: tentacle's slots/tools/shot_manifest.py and its
    # private _shot_manifest/ package (the .ui in ui/tools/).
    "ShotManifestSlots": (
        "tentacle.slots.tools.shot_manifest.ShotManifestSlots",
        "0.30.0",
    ),
    "ShotManifestController": (
        "tentacle.slots.tools._shot_manifest.controller.ShotManifestController",
        "0.30.0",
    ),
    "ExportPreviewMixin": (
        "tentacle.slots.tools._shot_manifest.export_preview.ExportPreviewMixin",
        "0.30.0",
    ),
    "HeaderMenuMixin": (
        "tentacle.slots.tools._shot_manifest.header_menu.HeaderMenuMixin",
        "0.30.0",
    ),
    "ManifestEditor": (
        "tentacle.slots.tools._shot_manifest.manifest_editor.ManifestEditor",
        "0.30.0",
    ),
    "ManifestSourceMixin": (
        "tentacle.slots.tools._shot_manifest.manifest_source.ManifestSourceMixin",
        "0.30.0",
    ),
    "MappingPickerMixin": (
        "tentacle.slots.tools._shot_manifest.mapping_picker.MappingPickerMixin",
        "0.30.0",
    ),
    "RangeColumnMixin": (
        "tentacle.slots.tools._shot_manifest.range_column.RangeColumnMixin",
        "0.30.0",
    ),
    "RowMenusMixin": (
        "tentacle.slots.tools._shot_manifest.row_menus.RowMenusMixin",
        "0.30.0",
    ),
    "StoreFollowMixin": (
        "tentacle.slots.tools._shot_manifest.store_follow.StoreFollowMixin",
        "0.30.0",
    ),
    "ManifestTableMixin": (
        "tentacle.slots.tools._shot_manifest.table_presenter.ManifestTableMixin",
        "0.30.0",
    ),
    "ViewCombosMixin": (
        "tentacle.slots.tools._shot_manifest.view_combos.ViewCombosMixin",
        "0.30.0",
    ),
    "ManifestData": (
        "tentacle.slots.tools._shot_manifest.manifest_data.ManifestData",
        "0.30.0",
    ),
    "SETTINGS_NS": (
        "tentacle.slots.tools._shot_manifest.manifest_data.SETTINGS_NS",
        "0.30.0",
    ),
    "HEADERS": (
        "tentacle.slots.tools._shot_manifest.manifest_data.HEADERS",
        "0.30.0",
    ),
    "COL_STEP": (
        "tentacle.slots.tools._shot_manifest.manifest_data.COL_STEP",
        "0.30.0",
    ),
    "COL_SECTION": (
        "tentacle.slots.tools._shot_manifest.manifest_data.COL_SECTION",
        "0.30.0",
    ),
    "COL_DESC": (
        "tentacle.slots.tools._shot_manifest.manifest_data.COL_DESC",
        "0.30.0",
    ),
    "COL_BEHAVIORS": (
        "tentacle.slots.tools._shot_manifest.manifest_data.COL_BEHAVIORS",
        "0.30.0",
    ),
    "COL_START": (
        "tentacle.slots.tools._shot_manifest.manifest_data.COL_START",
        "0.30.0",
    ),
    "COL_END": (
        "tentacle.slots.tools._shot_manifest.manifest_data.COL_END",
        "0.30.0",
    ),
    "STEP_ICON_COLOR": (
        "tentacle.slots.tools._shot_manifest.manifest_data.STEP_ICON_COLOR",
        "0.30.0",
    ),
    "PASTEL_STATUS": (
        "tentacle.slots.tools._shot_manifest.manifest_data.PASTEL_STATUS",
        "0.30.0",
    ),
    "ERROR_COLOR": (
        "tentacle.slots.tools._shot_manifest.manifest_data.ERROR_COLOR",
        "0.30.0",
    ),
    # Small shared tools (tentacle's slots/tools/<tool>.py, the .ui in ui/tools/).
    "BevelSlots": (
        "tentacle.slots.tools.bevel.BevelSlots",
        "0.30.0",
    ),
    "DuplicateLinearSlots": (
        "tentacle.slots.tools.duplicate_linear.DuplicateLinearSlots",
        "0.30.0",
    ),
    "DuplicateGridSlots": (
        "tentacle.slots.tools.duplicate_grid.DuplicateGridSlots",
        "0.30.0",
    ),
    "ExplodedViewSlots": (
        "tentacle.slots.tools.exploded_view.ExplodedViewSlots",
        "0.30.0",
    ),
    "DynamicPipeSlots": (
        "tentacle.slots.tools.dynamic_pipe.DynamicPipeSlots",
        "0.30.0",
    ),
    "CalculatorSlots": (
        "tentacle.slots.tools.calculator.CalculatorSlots",
        "0.30.0",
    ),
    "SnapSlots": (
        "tentacle.slots.tools.snap.SnapSlots",
        "0.30.0",
    ),
    "CutOnAxisSlots": (
        "tentacle.slots.tools.cut_on_axis.CutOnAxisSlots",
        "0.30.0",
    ),
    "MirrorSlots": (
        "tentacle.slots.tools.mirror.MirrorSlots",
        "0.30.0",
    ),
    "ImageTracerSlots": (
        "tentacle.slots.tools.image_tracer.ImageTracerSlots",
        "0.30.0",
    ),
    "CurveToTubeSlots": (
        "tentacle.slots.tools.curve_to_tube.CurveToTubeSlots",
        "0.30.0",
    ),
    "TelescopeRigSlots": (
        "tentacle.slots.tools.telescope_rig.TelescopeRigSlots",
        "0.30.0",
    ),
    "WheelRigSlots": (
        "tentacle.slots.tools.wheel_rig.WheelRigSlots",
        "0.30.0",
    ),
    "BridgeSlots": (
        "tentacle.slots.tools.bridge.BridgeSlots",
        "0.30.0",
    ),
    "ShellXformSlots": (
        "tentacle.slots.tools.shell_xform.ShellXformSlots",
        "0.30.0",
    ),
    "ColorIdSlots": (
        "tentacle.slots.tools.color_id.ColorIdSlots",
        "0.30.0",
    ),
    "ImageToPlaneSlots": (
        "tentacle.slots.tools.image_to_plane.ImageToPlaneSlots",
        "0.30.0",
    ),
    "KeyStashSlots": (
        "tentacle.slots.tools.key_stash.KeyStashSlots",
        "0.30.0",
    ),
    "SmartBakeSlots": (
        "tentacle.slots.tools.smart_bake.SmartBakeSlots",
        "0.30.0",
    ),
    "GameShaderSlots": (
        "tentacle.slots.tools.game_shader.GameShaderSlots",
        "0.30.0",
    ),
    "MatUpdaterSlots": (
        "tentacle.slots.tools.mat_converter.MatConverterSlots",
        "0.30.0",
    ),
    "HdrManagerSlots": (
        "tentacle.slots.tools.hdr_manager.HdrManagerSlots",
        "0.30.0",
    ),
    "ShaderTemplatesSlots": (
        "tentacle.slots.tools.shader_templates.ShaderTemplatesSlots",
        "0.30.0",
    ),
    "ArticulatedRigSlots": (
        "tentacle.slots.tools.articulated_rig.ArticulatedRigSlots",
        "0.30.0",
    ),
    "ShadowRigSlots": (
        "tentacle.slots.tools.shadow_rig.ShadowRigSlots",
        "0.30.0",
    ),
    "CurtainSlots": (
        "tentacle.slots.tools.curtain.CurtainSlots",
        "0.30.0",
    ),
    "NamingSlots": (
        "tentacle.slots.tools.naming.NamingSlots",
        "0.30.0",
    ),
    "TubeRigSlots": (
        "tentacle.slots.tools.tube_rig.TubeRigSlots",
        "0.30.0",
    ),
    # The panel's mode table stayed in the library, beside the strategies it names.
    "RIG_MODES": ("mayatk.rig_utils.tube_rig.strategies.RIG_MODES", "0.30.0"),
    "BlendshapeAnimatorSlots": (
        "tentacle.slots.tools.blendshape_animator.BlendshapeAnimatorSlots",
        "0.30.0",
    ),
    "COL_FRAME": (
        "tentacle.slots.tools.blendshape_animator.COL_FRAME",
        "0.30.0",
    ),
    "COL_NAME": (
        "tentacle.slots.tools.blendshape_animator.COL_NAME",
        "0.30.0",
    ),
    "COL_STATUS": (
        "tentacle.slots.tools.blendshape_animator.COL_STATUS",
        "0.30.0",
    ),
    "COL_TOPOLOGY": (
        "tentacle.slots.tools.blendshape_animator.COL_TOPOLOGY",
        "0.30.0",
    ),
    "COL_WEIGHT": (
        "tentacle.slots.tools.blendshape_animator.COL_WEIGHT",
        "0.30.0",
    ),
    "MODE_FRAME": (
        "tentacle.slots.tools.blendshape_animator.MODE_FRAME",
        "0.30.0",
    ),
    "MODE_WEIGHT": (
        "tentacle.slots.tools.blendshape_animator.MODE_WEIGHT",
        "0.30.0",
    ),
    "LightmapBakerSlots": (
        "tentacle.slots.tools.lightmap_baker.LightmapBakerSlots",
        "0.30.0",
    ),
    "RenderEffectsSlots": (
        "tentacle.slots.tools.render_effects.RenderEffectsSlots",
        "0.30.0",
    ),
    "AudioClipsSlots": (
        "tentacle.slots.tools.audio_clips.AudioClipsSlots",
        "0.30.0",
    ),
    # The Audio Clips panel's two mixins: their scene work is AudioClips' API now
    # (watch, key_all, export_tracks, ...).
    "CallbacksMixin": ("mayatk.AudioClips", "0.30.0"),
    "ExportMixin": ("mayatk.AudioClips", "0.30.0"),
    "SceneExporterSlots": (
        "tentacle.slots.tools.scene_exporter.SceneExporterSlots",
        "0.30.0",
    ),
    "TextureCombineSlots": (
        "tentacle.slots.tools.texture_combine.TextureCombineSlots",
        "0.30.0",
    ),
    "ChannelsSlots": (
        "tentacle.slots.tools.channels.ChannelsSlots",
        "0.30.0",
    ),
    "HierarchySyncSlots": (
        "tentacle.slots.tools.hierarchy_sync.HierarchySyncSlots",
        "0.30.0",
    ),
    # Hierarchy Sync's panel helpers: tentacle's private _hierarchy_sync package.
    "HierarchySyncController": (
        "tentacle.slots.tools._hierarchy_sync.controller.HierarchySyncController",
        "0.30.0",
    ),
    "HierarchyTreeRenderer": (
        "tentacle.slots.tools._hierarchy_sync.tree_renderer.HierarchyTreeRenderer",
        "0.30.0",
    ),
    "TreePathMatcher": (
        "tentacle.slots.tools._hierarchy_sync.tree_matcher.TreePathMatcher",
        "0.30.0",
    ),
    # The Unity panel: tentacle's for a while, now the one Unity app, extapps' Unity
    # Workflow, which tentacle opens with ``UnityBridge`` as its engine.
    "UnityBridgeSlots": ("extapps.UnityScriptsSlots", "0.30.0"),
    "UnityPanelMixin": ("extapps.UnityScriptsSlots", "0.30.0"),
    # The delivery is the app's, over pythontk's file bridge and its modes.
    "UnityBridge.list_template_modes": (
        "pythontk.FileDeliveryBridge.list_template_modes",
        "0.30.0",
    ),
    "UnityBridge.list_delivery_modes": (
        "pythontk.FolderDeliverer.DELIVERY_MODES",
        "0.30.0",
    ),
    # Removed with no caller left: the Unity Scripts app installs nothing into
    # the host; a Unity project installs its packages with Unity's Package Manager.
    "UnityBridge.install_package": ("Unity's Package Manager", "0.32.0"),
    "ShotsSlots": (
        "tentacle.slots.tools.shots.ShotsSlots",
        "0.30.0",
    ),
    "ShotsController": (
        "tentacle.slots.tools._shots.controller.ShotsController",
        "0.30.0",
    ),
    "ReferenceManagerSlots": (
        "tentacle.slots.tools.reference_manager.ReferenceManagerSlots",
        "0.30.0",
    ),
    "ReferenceManagerController": (
        "tentacle.slots.tools._reference_manager.controller.ReferenceManagerController",
        "0.30.0",
    ),
    "TexturePathEditorSlots": (
        "tentacle.slots.tools.texture_path_editor.TexturePathEditorSlots",
        "0.30.0",
    ),
    # The panel went (2026-11-11): an Arnold render bridges what it needs itself.
    "ArnoldBridgeSlots": (
        "removed: an Arnold render bridges the game shaders itself (mayatk.RenderUtils.prepare_arnold_preview)",
        "0.30.0",
    ),
    "LightRigSlots": (
        "tentacle.slots.tools.light_rig.LightRigSlots",
        "0.30.0",
    ),
    "WorkspaceMapSlots": (
        "tentacle.slots.tools.workspaces.WorkspacesSlots",
        "0.30.0",
    ),
    # The Workspace Map's tree controller folded into the shared panel.
    "WorkspaceMapController": (
        "tentacle.slots.tools.workspaces.WorkspacesSlots",
        "0.30.0",
    ),
    # WorkspaceMap became pythontk's WorkspaceMapBase bound to Maya: the
    # Reference Manager's file cache it inherited stays WorkspaceManager's.
    "WorkspaceMap.workspace_files": ("mayatk.WorkspaceManager.workspace_files", "0.30.0"),
    "WorkspaceMap.invalidate_workspace_files": (
        "mayatk.WorkspaceManager.invalidate_workspace_files",
        "0.30.0",
    ),
    "WorkspaceMap.ignore_empty_workspaces": (
        "mayatk.WorkspaceManager.ignore_empty_workspaces",
        "0.30.0",
    ),
    "WorkspaceMap.resolve_file_path": (
        "mayatk.WorkspaceManager.resolve_file_path",
        "0.30.0",
    ),
    "WorkspaceMap.SCENE_FILE_TYPES": ("mayatk.WorkspaceManager.SCENE_FILE_TYPES", "0.30.0"),
    "MarmosetBridgeSlots": (
        "tentacle.slots.tools.marmoset_bridge.MarmosetBridgeSlots",
        "0.30.0",
    ),
    "SubstanceBridgeSlots": (
        "tentacle.slots.tools.substance_bridge.SubstanceBridgeSlots",
        "0.30.0",
    ),
    "RizomBridgeSlots": (
        "tentacle.slots.tools.rizom_bridge.RizomBridgeSlots",
        "0.30.0",
    ),
    "BlenderBridgeSlots": (
        "tentacle.slots.tools.dcc_bridge.DccBridgeSlots",
        "0.30.0",
    ),
    "curves_for_attr": ("mayatk.SequencerHost.curves_for_attr", "0.30.0"),
    "scale_attribute_keys": ("mayatk.SequencerHost.scale_attribute_keys", "0.30.0"),
    "ShotSequencerSlots": (
        "tentacle.slots.tools.shot_sequencer.ShotSequencerSlots",
        "0.30.0",
    ),
    "ShotEditDialog": (
        "tentacle.slots.tools._shot_sequencer.shot_edit_dialog.ShotEditDialog",
        "0.30.0",
    ),
    "ShotSequencerController": (
        "tentacle.slots.tools._shot_sequencer.controller.ShotSequencerController",
        "0.30.0",
    ),
    "ClipMenuMixin": (
        "tentacle.slots.tools._shot_sequencer.clip_menu.ClipMenuMixin",
        "0.30.0",
    ),
    "ClipMotionMixin": (
        "tentacle.slots.tools._shot_sequencer.clip_motion.ClipMotionMixin",
        "0.30.0",
    ),
    "GapManagerMixin": (
        "tentacle.slots.tools._shot_sequencer.gap_manager.GapManagerMixin",
        "0.30.0",
    ),
    "KeyMenuMixin": (
        "tentacle.slots.tools._shot_sequencer.key_menu.KeyMenuMixin",
        "0.30.0",
    ),
    "MarkerManagerMixin": (
        "tentacle.slots.tools._shot_sequencer.marker_manager.MarkerManagerMixin",
        "0.30.0",
    ),
    "SceneCallbacksMixin": (
        "tentacle.slots.tools._shot_sequencer.scene_callbacks.SceneCallbacksMixin",
        "0.30.0",
    ),
    "SceneSelectionMixin": (
        "tentacle.slots.tools._shot_sequencer.scene_selection.SceneSelectionMixin",
        "0.30.0",
    ),
    "ShotLaneMixin": (
        "tentacle.slots.tools._shot_sequencer.shot_lane.ShotLaneMixin",
        "0.30.0",
    ),
    "ShotNavMixin": (
        "tentacle.slots.tools._shot_sequencer.shot_nav.ShotNavMixin",
        "0.30.0",
    ),
    "TransportMixin": (
        "tentacle.slots.tools._shot_sequencer.transport.TransportMixin",
        "0.30.0",
    ),
    "UndoLedgerMixin": (
        "tentacle.slots.tools._shot_sequencer.undo_ledger.UndoLedgerMixin",
        "0.30.0",
    ),
    "WidgetSyncMixin": (
        "tentacle.slots.tools._shot_sequencer.widget_sync.WidgetSyncMixin",
        "0.30.0",
    ),
    "FLOAT_ZERO_EPS": (
        "tentacle.slots.tools._shot_sequencer.clip_motion.FLOAT_ZERO_EPS",
        "0.30.0",
    ),
    "TIME_SNAP_EPS": (
        "tentacle.slots.tools._shot_sequencer.gap_manager.TIME_SNAP_EPS",
        "0.30.0",
    ),
    "MayaBridgeSlotsBase": (
        "tentacle.slots.tools._app_bridge.host_bridge.HostBridge",
        "0.30.0",
    ),
    # The library answers the color; the Materials panel paints the icon.
    "get_mat_swatch_icon": ("mayatk.MatUtils.get_mat_swatch_color", "0.30.0"),
    # The render-effect channel resolver became its class's own classmethod.
    "spec_for": (
        "mayatk.mat_utils.render_opacity.channels.ChannelSpec.resolve",
        "0.30.0",
    ),
    # ``ShotStore`` is pythontk's one store; its Maya-only member went to the
    # host adapter the store is injected with.
    "ShotStore.undo_queue_top": ("mayatk.MayaShotsHost.undo_queue_top", "0.30.0"),
    # Preview is uitk's PreviewController bound to MayaPreviewSession; the
    # controller keeps one name per answer, and the session holds the capture
    # (a preview's ``preview.session.captured_objects``; its len() the count).
    "Preview.enabled": ("mayatk.Preview.is_enabled", "0.30.0"),
    "Preview.cleanup_all_previews": ("mayatk.Preview.cleanup_all_instances", "0.30.0"),
    "Preview.operated_object_count": (
        "mayatk.core_utils.preview.MayaPreviewSession.captured_objects",
        "0.30.0",
    ),
    "Preview.get_operated_objects": (
        "mayatk.core_utils.preview.MayaPreviewSession.captured_objects",
        "0.30.0",
    ),
    # Emissive groups become materials (2026-11-07): the masks, slots and
    # emissive_groups record retire (pythontk's rows name the model's).
    "EmissiveGroups.set_default": ("mayatk.EmissiveGroups.set_weight", "0.32.0"),
    "EmissiveGroups.make_weights_keyable": ("mayatk.EmissiveGroups.key_weight", "0.32.0"),
    "EmissiveGroups.remove_keyable_weights": ("mayatk.EmissiveGroups.remove_keys", "0.32.0"),
    "EmissiveGroups.weight_attrs": ("mayatk.EmissiveGroups.list_groups", "0.32.0"),
    "EmissiveGroups.compact_slots": ("mayatk.EmissiveGroups.convert_legacy", "0.32.0"),
    "EmissiveGroups.bake_vertex_colors": ("mayatk.EmissiveGroups.convert_legacy", "0.32.0"),
    "EmissiveGroups.bake_mask": ("mayatk.EmissiveGroups.convert_legacy", "0.32.0"),
    "EmissiveGroups.export_record": ("mayatk.EmissiveGroups.render_effect_materials", "0.32.0"),
    "EmissiveGroups.refresh_export_metadata": ("mayatk.EmissiveGroups.render_effect_materials", "0.32.0"),
    "EmissiveGroups.merge_carrier": ("mayatk.EmissiveGroups.transfer_in", "0.32.0"),
    "EmissiveGroups.discard_carrier": ("mayatk.EmissiveGroups.transfer_in", "0.32.0"),
    # The Maya half of the old host seam (pythontk's EmissiveGroupsHost rows).
    "MayaEmissiveGroups.add_members": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.assign", "0.32.0"),
    "MayaEmissiveGroups.remove_members": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.delete_material", "0.32.0"),
    "MayaEmissiveGroups.members": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.material_faces", "0.32.0"),
    "MayaEmissiveGroups.membership_stores": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.legacy_store_names", "0.32.0"),
    "MayaEmissiveGroups.carrier_weights": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.copies", "0.32.0"),
    "MayaEmissiveGroups.weight_exists": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.copies", "0.32.0"),
    "MayaEmissiveGroups.ensure_weight": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.set_emission", "0.32.0"),
    "MayaEmissiveGroups.delete_weight": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.clear_emission_keys", "0.32.0"),
    "MayaEmissiveGroups.sync_weight": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.set_emission", "0.32.0"),
    "MayaEmissiveGroups.key_weight": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.key_emission", "0.32.0"),
    "MayaEmissiveGroups.foreign_color_sets": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.remove_legacy", "0.32.0"),
    "MayaEmissiveGroups.write_colors": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.remove_legacy", "0.32.0"),
    "MayaEmissiveGroups.uv_triangles": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.remove_legacy", "0.32.0"),
    "MayaEmissiveGroups.mask_path": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.remove_legacy", "0.32.0"),
    "MayaEmissiveGroups.object_names": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.faces", "0.32.0"),
    "MayaEmissiveGroups.face_count": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.material_faces", "0.32.0"),
    "MayaEmissiveGroups.mesh": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.material", "0.32.0"),
    "MayaEmissiveGroups.merge_stores": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.copies", "0.32.0"),
    "MayaEmissiveGroups.discard_stores": ("mayatk.mat_utils.emissive_groups.MayaEmissiveGroups.remove_legacy", "0.32.0"),
    "MayaEmissiveGroups.publish": ("pythontk.EmissiveGroupsModel.render_effect_materials", "0.32.0"),
    # Retired aliases whose window closed (2026-11-26). The flat name
    # ``mtk.get_bounding_box`` reaches the owner still.
    "CoreUtils.get_bounding_box": ("mayatk.XformUtils.get_bounding_box (its 'box' value)", "0.35.0"),
    "EnvUtils.set_scene_source": ("mayatk.DataNodes.set_scene_source", "0.35.0"),
    "EnvUtils.twin_save_target": ("mayatk.DataNodes.twin_save_target", "0.35.0"),
    "EnvUtils.scene_source": ("mayatk.DataNodes.scene_source", "0.35.0"),
    "EnvUtils.scene_project_root": ("mayatk.DataNodes.scene_project_root", "0.35.0"),
    "EnvUtils.scene_workspace": ("mayatk.DataNodes.scene_workspace", "0.35.0"),
    "EnvUtils.scene_source_images_dir": ("mayatk.DataNodes.scene_source_images_dir", "0.35.0"),
    # An export takes an old shadow rig as it stands (2026-12-24).
    "ShadowRig.stage_v2_fade": ("removed: an old rig's fade keys ship beside the shadows record (mayatk.ShadowRig.unbake_planes clears them)", "0.42.0"),
    "ShadowRig.stage_preview_fade": ("removed: an old rig ships as it stands (mayatk.ShadowRig.rebuild moves its fade onto its material)", "0.42.0"),
    "ShadowRig.retire_v2_fade": ("mayatk.ShadowRig.unbake_planes", "0.42.0"),
    "ShadowRig.retire_preview_fade": ("mayatk.ShadowRig.rebuild", "0.42.0"),
    "FbxUtils.write_context": ("removed: no stager reads the write's context any more", "0.42.0"),
    # What an auto-instancing run finds is pythontk's, one for both hosts (2026-12-24).
    "core_utils.auto_instancer.InstanceCandidate": ("pythontk.core_utils.engines.instancing.auto_instancer.InstanceCandidate (transform is node)", "0.42.0"),
    "core_utils.auto_instancer.InstanceGroup": ("pythontk.core_utils.engines.instancing.auto_instancer.InstanceGroup", "0.42.0"),
    # How the matcher reads a Maya mesh is its host adapter's.
    "core_utils.auto_instancer.GeometryMatcher.mesh_points": ("mayatk.core_utils.auto_instancer.geometry_matcher.GeometryMatcher.HOST.points (world_points for the world's)", "0.42.0"),
    "core_utils.auto_instancer.GeometryMatcher.mesh_get_uvs": ("mayatk.core_utils.auto_instancer.geometry_matcher.GeometryMatcher.HOST.uvs", "0.42.0"),
    "core_utils.auto_instancer.GeometryMatcher.mesh_num_uvs": ("mayatk.core_utils.auto_instancer.geometry_matcher.GeometryMatcher.HOST.uvs (a UV for each face corner, no count)", "0.42.0"),
    "core_utils.auto_instancer.GeometryMatcher.mesh_uv_set_names": ("mayatk.core_utils.auto_instancer.geometry_matcher.GeometryMatcher.HOST.uv_sets", "0.42.0"),
    "core_utils.auto_instancer.GeometryMatcher.mesh_triangles": ("removed: only calculate_mesh_volume read it", "0.42.0"),
    "core_utils.auto_instancer.GeometryMatcher.calculate_mesh_volume": ("removed: nothing read it", "0.42.0"),
    "core_utils.auto_instancer.ShellInfo": ("removed: nothing read it", "0.42.0"),
    # The scene's source and project are its store's, inherited (2026-12-23).
    "set_scene_source": ("mayatk.DataNodes.set_scene_source", "0.42.0"),
    "twin_save_target": ("mayatk.DataNodes.twin_save_target", "0.42.0"),
    "scene_source": ("mayatk.DataNodes.scene_source", "0.42.0"),
    "scene_project_root": ("mayatk.DataNodes.scene_project_root", "0.42.0"),
    "scene_workspace": ("mayatk.DataNodes.scene_workspace", "0.42.0"),
    "scene_source_images_dir": ("mayatk.DataNodes.scene_source_images_dir", "0.42.0"),
    # A record's key and version are its declaration's.
    "DataNodes.SHOT_METADATA": ("pythontk.SceneRecords.SHOTS.key", "0.35.0"),
    "DataNodes.FBX_TAKES": ("pythontk.SceneRecords.SHOTS (each shot's range rides its clip)", "0.35.0"),
    "ShadowRig.SHADOW_METADATA": ("pythontk.SceneRecords.SHADOWS.key", "0.35.0"),
    "LightmapBaker.LIGHTMAP_METADATA": ("pythontk.SceneRecords.LIGHTMAPS.key", "0.35.0"),
    "LightmapBaker.LIGHTMAP_METADATA_VERSION": ("pythontk.SceneRecords.LIGHTMAPS.version", "0.35.0"),
    "LightmapRecords.LIGHTMAP_METADATA": ("pythontk.SceneRecords.LIGHTMAPS.key", "0.35.0"),
    "LightmapRecords.LIGHTMAP_METADATA_VERSION": ("pythontk.SceneRecords.LIGHTMAPS.version", "0.35.0"),
    # The Lightmap Baker saves no Bake Set (2026-10-22).
    "LightmapBakeSet": ("mayatk.LightmapBaker (its Manage page selects and re-bakes each map's objects)", "0.35.0"),
    # Each effect is declared once, in pythontk's recipe (2026-11-28): the
    # channel it keys is ``EffectRecipe.channel_of``.
    "RenderEffects.EFFECT_CHANNELS": ("pythontk.EffectRecipe.channel_of", "0.36.0"),
    # Removed with no caller left (2026-12-03): a wrapper that named and
    # parented the locator ``RigUtils.create_pole_vector`` makes.
    "TubeRig.create_pole_vector": ("mayatk.RigUtils.create_pole_vector", "0.37.0"),
    # render_effects is version 3 (2026-12-06): the record states each curve
    # per take (RenderEffects.export_record), so an export stages no curve
    # proxy and a still hand-off states the take it plays.
    "RenderEffects.stage_export_proxies": ("mayatk.RenderEffects.export_record", "0.39.0"),
    "RenderEffects.scope_export": ("mayatk.RenderEffects.export_record", "0.39.0"),
    "RenderEffects.remove_export_proxies": ("mayatk.RenderEffects.export_record (no proxy is staged)", "0.39.0"),
    "RenderEffects.prepare_for_export": ("mayatk.RenderEffects.export_record (no proxy is staged)", "0.39.0"),
    "OpacityAttributeMode.fade_windows": (
        "pythontk.FbxMedia.state_presence (a delivery's presence is stated from its record)",
        "0.39.0",
    ),
    "RenderEffects.finish_export": ("mayatk.RenderEffects.export_record (no proxy is staged)", "0.39.0"),
    "RenderEffects.PROXY_MARKER": ("mayatk.RenderEffects.export_record (no proxy is staged)", "0.39.0"),
    "RenderEffects.PROXY_SEPARATOR": ("mayatk.RenderEffects.export_record (no proxy is staged)", "0.39.0"),
    "MayaEmissiveGroups.stage_emission_proxy": (
        "pythontk.EmissiveGroupsModel.render_effect_materials (no proxy is staged)",
        "0.39.0",
    ),
    "MayaEmissiveGroups.emission_proxies": (
        "pythontk.EmissiveGroupsModel.render_effect_materials (no proxy is staged)",
        "0.39.0",
    ),
    "MayaEmissiveGroups.remove_emission_proxies": (
        "pythontk.EmissiveGroupsModel.render_effect_materials (no proxy is staged)",
        "0.39.0",
    ),
    # The Units row is retired: an export keeps the scene's own working unit.
    "TaskManager.set_linear_unit": (
        "removed: an export keeps the scene's working unit (pythontk.ExportProfile.RETIRED_UNITS_ROW)",
        "0.39.0",
    ),
    # The Material Updater is the Material Converter (2026-12-12): it converts a
    # scene's materials to a target workflow's layout; "update" said none of it.
    "MatUpdater": ("mayatk.MatConverter (update_materials is convert_materials)", "0.40.0"),
    "LightmapRecords.withheld": ("removed: a producer refuses its own record (pythontk.ExportContext.withhold)", "0.42.0"),
    "DataNodes.discard_if_empty": ("removed: a write makes no carrier in the scene", "0.42.0"),
}

bootstrap_package(
    globals(),
    include=DEFAULT_INCLUDE,
    moved=MOVED_NAMES,
)

