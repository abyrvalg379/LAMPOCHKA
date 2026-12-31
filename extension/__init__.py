"""LAMPOCHKA — manage all lights in the scene."""

# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Maksim Kovalev

import json
import math
import os
import re
import shutil
import sys
import zipfile
import tempfile
import uuid
import time
from functools import lru_cache
import bpy
from mathutils import Vector, Matrix
from bpy.props import (
    StringProperty,
    IntProperty,
    BoolProperty,
    FloatProperty,
    FloatVectorProperty,
    EnumProperty,
    PointerProperty,
    CollectionProperty,
)
from bpy.types import AddonPreferences, PropertyGroup
from bpy.app.handlers import persistent
from bpy_extras.io_utils import ImportHelper

try:
    from . import update_checker
except ImportError:  # loaded as a bare module (mock tests)
    try:
        import update_checker
    except ImportError:
        update_checker = None


def _addon_version():
    """Version for the panel header, from blender_manifest.toml."""
    try:
        import tomllib
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "blender_manifest.toml"), "rb") as fh:
            return str(tomllib.load(fh).get("version", "?"))
    except Exception:
        return "?"


_ADDON_VERSION = _addon_version()


# ---------------------------------------------------------------------------
#  Sync handler — viewport → panel
# ---------------------------------------------------------------------------

_last_active_light = None
_settings_were_open = False


_light_stamp = None
_light_names = ()
_light_positions = {}
_scene_key = None
_next_verify = 0.0


def _scene_stamp(scene):
    return (scene.as_pointer(), len(bpy.data.lights), len(bpy.data.collections))


@persistent
def _reset_light_cache(*args):
    global _light_stamp, _scene_key
    _light_stamp = _scene_key = None


def _needs_sync(scene, depsgraph, active):
    if (_light_stamp != _scene_stamp(scene)
            or len(scene.lm_settings.lights_slots) != len(_light_names)):
        return True
    if active and active.type == 'LIGHT' and active.name not in _light_positions:
        return True
    if depsgraph is not None:
        if depsgraph.id_type_updated('COLLECTION'):
            return True
        for change in depsgraph.updates:
            obj = change.id
            if isinstance(obj, bpy.types.Object):
                if (obj.type == 'LIGHT') != (obj.name in _light_positions):
                    return True
            elif isinstance(obj, bpy.types.Scene) and change.is_updated_geometry:
                return True
    return False


@persistent
def sync_handler(scene, depsgraph=None):
    """Use a name-only mirror between structural changes, never retain RNA objects."""
    global _light_stamp, _light_names, _light_positions, _last_active_light
    try:
        context = bpy.context
        scene = getattr(context, "scene", None)
        if scene is None or not hasattr(scene, "lm_settings"):
            return
        settings = scene.lm_settings
        active = context.active_object
        if not _needs_sync(scene, depsgraph, active):
            if active and active.type == 'LIGHT':
                idx = _light_positions.get(active.name)
                if idx is not None and settings.selected_index != idx:
                    settings.selected_index = idx
                    if settings.settings_light:
                        settings.settings_light = active.name
                _last_active_light = active.name
            return
        lights = get_scene_lights(context)
        if (len(settings.lights_slots) != len(lights) or settings.solo_pending):
            if not any(ob.get("lm_solo_active") for ob in lights):
                _restore_solo(lights)
                if settings.solo_pending:
                    settings.solo_pending = False
        _sync_light_slots(settings, lights)
        _light_names = tuple(ob.name for ob in lights)
        _light_positions = {name: i for i, name in enumerate(_light_names)}
        _light_stamp = _scene_stamp(scene)
        if active and active.type == 'LIGHT' and active.name in _light_positions:
            idx = _light_positions[active.name]
            if settings.selected_index != idx:
                settings.selected_index = idx
                if settings.settings_light:
                    settings.settings_light = active.name
            _last_active_light = active.name
    except (AttributeError, RuntimeError, ReferenceError):
        _light_stamp = None


def _batch_lights(context):
    """Objects currently in the batch group (marked with lm_batch)."""
    if _light_stamp is not None and _light_stamp == _scene_stamp(context.scene):
        objects = context.view_layer.objects
        batch = []
        for name in _light_names:
            ob = objects.get(name)
            if ob is None:
                ob = context.scene.objects.get(name)
            if ob and ob.type == 'LIGHT' and ob.get("lm_batch"):
                batch.append(ob)
        return batch
    return [ob for ob in get_scene_lights(context) if ob.get("lm_batch")]


def update_batch_power(self, context):
    """Batch power: scale every batch light relative to its base —
    the base is captured when the light joins the group."""
    factor = self.batch_power
    for ob in _batch_lights(context):
        data = ob.data
        if data is None:
            continue
        base = data.get("lm_batch_base")
        if base is None:
            base = data.energy
            data["lm_batch_base"] = base
        data.energy = base * factor


def _sync_light_slots(settings, lights):
    """Mirror the scene's light list into settings.lights_slots. Rewrites
    the collection only when the names actually differ, so depsgraph
    updates from moving/animating lights cost nothing."""
    names = [ob.name for ob in lights]
    slots = settings.lights_slots
    if [s.name for s in slots] == names:
        return False
    slots.clear()
    for ob in lights:
        slot = slots.add()
        slot.name = ob.name
        slot.runtime_id = str(getattr(ob, "session_uid", ""))
    return True


# ---------------------------------------------------------------------------
#  Properties
# ---------------------------------------------------------------------------

class LM_LightSlot(PropertyGroup):
    """Mirror entry of one scene light for the template_list; the built-in
    .name holds the light object name."""
    runtime_id: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

class LM_FavoriteSlot(PropertyGroup):
    """Favorite preset entry; the built-in .name holds the key
    '<blend file name>::<collection name>' (no absolute paths)."""


class LM_SceneSettings(PropertyGroup):
    solo_pending: BoolProperty(default=False, options={'HIDDEN'})
    manual_order: BoolProperty(default=False, options={'HIDDEN'})
    selected_index: IntProperty(name="Selected Index", default=-1)
    lights_open: BoolProperty(
        name="Lights",
        default=True,
        description="Show the light list section",
    )
    filter_name: StringProperty(name="Filter", default="", description="Filter lights by name")
    settings_light: StringProperty(name="Settings Light", default="", description="Name of light with open settings")
    transform_open: BoolProperty(name="Transform Open", default=False)
    lights_slots: CollectionProperty(
        type=LM_LightSlot,
        name="Light Slots",
        description="Mirror of the scene's light list (fixed-height list)",
    )
    batch_mode: BoolProperty(
        name="Batch",
        default=False,
        description="Batch mode: click light names to add/remove them "
                    "from the batch group, then edit them together",
    )
    batch_power: FloatProperty(
        name="Batch Power",
        description="Power multiplier for the batch group "
                    "(relative to their energies at collection time)",
        default=1.0, min=0.0, max=10.0, soft_max=4.0,
        update=update_batch_power,
    )


# ---------------------------------------------------------------------------
#  HDRI — environment browser
# ---------------------------------------------------------------------------

HDRI_EXTENSIONS = ('.exr', '.hdr')
_hdri_pcoll = None        # preview collection, created in register()
_hdri_enum_cache = []     # dynamic enum items must outlive the callback
_hdri_cache_folder = None
_hdri_km = None           # addon keymap for Shift+RMB rotation
_hdri_kmi = None


HDRI_PREVIEW_LIMIT = 30 * 1024 * 1024  # skip previews for huge files


def hdri_enum_items(self, context):
    return _browser("hdri", self.hdri_folder)


def _owned(nodes, role):
    return next((n for n in nodes if n.get("lm_role") == role), None)


def _mark(node, role):
    node["lm_role"] = role
    node.name = role


def hdri_find_mapping_node(world):
    return _owned(world.node_tree.nodes, "HDRI Mapping")


def update_hdri_rotation(self, context):
    try:
        world = context.scene.world
        if world and world.use_nodes:
            node = hdri_find_mapping_node(world)
            if node:
                node.inputs['Rotation'].default_value = self.rotation
    except Exception:
        pass


def update_hdri_power(self, context):
    try:
        world = context.scene.world
        if world and world.use_nodes:
            node = _owned(world.node_tree.nodes, "LM Background")
            if node:
                node.inputs['Strength'].default_value = self.power
    except Exception:
        pass


LM_CAM_MIX = 'LM Cam Mix'
LM_CAM_PATH = 'LM Cam Path'


def _find_node(nodes, ntype):
    return next((n for n in nodes if n.type == ntype), None)


def update_hdri_hide_from_camera(self, context):
    _hdri_ensure_camera_mix(context.scene.world, self.hide_from_camera,
                            self.camera_color)


def update_hdri_camera_color(self, context):
    _hdri_ensure_camera_mix(context.scene.world, True, self.camera_color)


def _hdri_ensure_camera_mix(world, enabled, color):
    """Insert/remove the Is Camera Ray mix between env and background."""
    if world is None or not world.use_nodes or world.node_tree is None:
        return
    nodes = world.node_tree.nodes
    links = world.node_tree.links
    env = _owned(nodes, "LM Environment")
    background = _owned(nodes, "LM Background")
    mix = _owned(nodes, LM_CAM_MIX)

    if not enabled:
        if mix is not None and background is not None:
            original = mix.inputs['Color1']
            target = background.inputs['Color']
            if (original.is_linked and target.is_linked
                    and target.links[0].from_node == mix):
                links.new(original.links[0].from_socket, target)
        for marker in (LM_CAM_MIX, LM_CAM_PATH):
            node = _owned(nodes, marker)
            if node is not None:
                nodes.remove(node)
        return

    if env is None or background is None:
        return

    if mix is None or mix.type != 'MIX_RGB':
        if mix is not None:
            nodes.remove(mix)
        mix = nodes.new('ShaderNodeMixRGB')
        _mark(mix, LM_CAM_MIX)
        mix.label = LM_CAM_MIX
        mix.blend_type = 'MIX'
        mix.location = (env.location.x + 200, env.location.y - 200)
        path = nodes.new('ShaderNodeLightPath')
        _mark(path, LM_CAM_PATH)
        path.label = LM_CAM_PATH
        path.location = (mix.location.x - 200, mix.location.y - 200)
        current = background.inputs['Color']
        source = current.links[0].from_socket if current.is_linked else env.outputs['Color']
        links.new(source, mix.inputs['Color1'])
        links.new(mix.outputs['Color'], background.inputs['Color'])
        links.new(path.outputs['Is Camera Ray'], mix.inputs['Fac'])
    mix.inputs['Color2'].default_value = (color[0], color[1], color[2], 1.0)


def _hdri_apply_image(context, filepath):
    """Keep the original World surface connected to input 1 of a bypass."""
    image = bpy.data.images.load(filepath, check_existing=True)
    world = context.scene.world
    if world is None:
        world = bpy.data.worlds.new("World")
        context.scene.world = world
    elif world.users > 1 or world.library:
        world = world.copy()
        context.scene.world = world
    was_nodes = world.use_nodes
    world.use_nodes = True
    nodes = world.node_tree.nodes
    links = world.node_tree.links
    env = _owned(nodes, "LM Environment")
    background = _owned(nodes, "LM Background")
    if env is not None and background is not None:
        env.image = image
    else:
        node_texcoord = nodes.new('ShaderNodeTexCoord')
        node_mapping = nodes.new('ShaderNodeMapping')
        env = nodes.new('ShaderNodeTexEnvironment')
        background = nodes.new('ShaderNodeBackground')
        _mark(env, "LM Environment")
        _mark(background, "LM Background")
        _mark(node_texcoord, "LM Coordinates")
        background["lm_was_nodes"] = was_nodes
        node_output = next((n for n in nodes if n.type == 'OUTPUT_WORLD'
                            and n.is_active_output), None)
        if node_output is None:
            node_output = nodes.new('ShaderNodeOutputWorld')
            background["lm_empty_world"] = True

        _mark(node_mapping, 'HDRI Mapping')
        node_mapping.label = 'HDRI Mapping'

        node_texcoord.location = (-800, 0)
        node_mapping.location = (-600, 0)
        env.location = (-400, 0)
        background.location = (-200, 0)


        env.image = image

        links.new(node_texcoord.outputs['Generated'], node_mapping.inputs['Vector'])
        links.new(node_mapping.outputs['Vector'], env.inputs['Vector'])
        links.new(env.outputs['Color'], background.inputs['Color'])
        surface = node_output.inputs['Surface']
        if surface.is_linked:
            bypass = nodes.new("ShaderNodeMixShader")
            _mark(bypass, "LM World Switch")
            bypass.inputs[0].default_value = 1.0
            links.new(surface.links[0].from_socket, bypass.inputs[1])
            links.new(background.outputs['Background'], bypass.inputs[2])
            links.new(bypass.outputs[0], surface)
        else:
            links.new(background.outputs['Background'], surface)

    hdri = context.scene.lm_hdri
    mapping = hdri_find_mapping_node(world)
    if mapping:
        mapping.inputs['Rotation'].default_value = hdri.rotation
    background.inputs['Strength'].default_value = hdri.power

    _hdri_ensure_camera_mix(world, getattr(hdri, "hide_from_camera", False),
                            getattr(hdri, "camera_color", (0.0, 0.0, 0.0)))
    return {'FINISHED'}


def update_hdri_selected(self, context):
    """Auto-apply when a thumbnail is clicked in the browser grid."""
    filepath = self.selected_hdri
    if filepath and os.path.isfile(filepath):
        try:
            _hdri_apply_image(context, filepath)
        except Exception:
            pass


def _hdri_cycle(context, step):
    """Move the HDRI selection by step entries (update applies it)."""
    hdri = context.scene.lm_hdri
    if not _hdri_enum_cache:
        return {'CANCELLED'}
    ids = [item[0] for item in _hdri_enum_cache]
    try:
        idx = ids.index(hdri.selected_hdri)
    except ValueError:
        # Unknown selection: next starts from the first, prev from the last
        hdri.selected_hdri = ids[0] if step > 0 else ids[-1]
        return {'FINISHED'}
    hdri.selected_hdri = ids[(idx + step) % len(ids)]
    return {'FINISHED'}


def register_shift_rmb_keymap():
    """Register the Shift+RMB viewport keymap (operator poll gates the toggle)."""
    global _hdri_km, _hdri_kmi
    if _hdri_kmi is not None:
        return
    try:
        wm = getattr(bpy.context, "window_manager", None)
        kc = wm.keyconfigs.addon if wm is not None else None
        if kc is None:
            return
        km = kc.keymaps.new(name="3D View", space_type='VIEW_3D')
        _hdri_kmi = km.keymap_items.new(
            "light_manager.hdri_shift_rmb", 'RIGHTMOUSE', 'PRESS', shift=True)
        _hdri_km = km
    except Exception:
        pass


def unregister_shift_rmb_keymap():
    global _hdri_km, _hdri_kmi
    if _hdri_km is not None and _hdri_kmi is not None:
        try:
            _hdri_km.keymap_items.remove(_hdri_kmi)
        except Exception:
            pass
    _hdri_kmi = None
    _hdri_km = None


# ---------------------------------------------------------------------------
#  Remembered library folders — shared config outside Blender
# ---------------------------------------------------------------------------

def get_lm_prefs(context):
    """Add-on preferences (remembered HDRI/IES folders) or None."""
    try:
        return context.preferences.addons[__package__].preferences
    except KeyError:
        return None


def _config_path():
    """Path of the shared config file. Deliberately OUTSIDE Blender's
    preferences: userpref.blend is per Blender version, so remembered
    library folders would be lost on every version upgrade — this file
    survives upgrades and is shared by all installed versions."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "LAMPOCHKA", "config.json")
    if sys.platform == "darwin":
        return os.path.expanduser(
            "~/Library/Application Support/LAMPOCHKA/config.json")
    return os.path.expanduser("~/.config/lampochka/config.json")


_config_cache = None   # {"hdri": path, ...} — loaded from disk on first use


def _config_folders():
    """Last-used library folders from the shared config ({} on any problem).
    Kept in a module cache: the folder resolve helper runs on every
    depsgraph update and must not touch the disk."""
    global _config_cache
    if _config_cache is None:
        folders = {}
        try:
            with open(_config_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            raw = data.get("last_folders") if isinstance(data, dict) else None
            if isinstance(raw, dict):
                folders = {k: raw[k] for k in
                           ("hdri", "ies", "gobos", "presets")
                           if isinstance(raw.get(k), str)}
        except Exception:
            pass
        _config_cache = folders
    return _config_cache


def _config_store_folder(key, folder):
    """Persist one last-used folder to the shared config (best effort)."""
    global _config_cache
    path = _config_path()
    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, exist_ok=True)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (FileNotFoundError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        folders = data.get("last_folders")
        if not isinstance(folders, dict):
            folders = {}
        folders[key] = folder
        data["last_folders"] = folders
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            staged = os.path.join(tmp, "config.json")
            with open(staged, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(staged, path)
        _config_cache = None
    except OSError as exc:
        print("[LAMPOCHKA] Cannot remember library folder:", exc)


_folder_sync_lock = False   # suppresses echo: seeding a scene must not
                            # rewrite the config or the prefs defaults


# where each library key lives in the preferences
_FOLDER_PREFS_ATTR = {
    "hdri": "hdri_folder",
    "ies": "ies_folder",
    "gobos": "gobo_folder",
    "presets": "presets_folder",
}


def _remember_folder(key, folder):
    """A library folder was set by the user (folder picker or typed into
    the panel field): remember it in the shared config and in the
    preferences. Alive folders only — typing a not-yet-mounted path must
    not rewrite the defaults nor trigger a folder repair."""
    global _folder_sync_lock
    if _folder_sync_lock or not folder:
        return
    if not os.path.isdir(folder):
        return
    _config_store_folder(key, folder)
    prefs = get_lm_prefs(bpy.context)
    if prefs is None:
        return
    prefs_attr = _FOLDER_PREFS_ATTR[key]
    if getattr(prefs, prefs_attr, "") == folder:
        return
    _folder_sync_lock = True
    try:
        setattr(prefs, prefs_attr, folder)  # _on_pref_* -> resolve (guarded)
    finally:
        _folder_sync_lock = False


def _on_scene_hdri_folder(self, context):
    _remember_folder("hdri", self.hdri_folder)


def _on_scene_ies_folder(self, context):
    _remember_folder("ies", self.ies_folder)


def _on_scene_gobo_folder(self, context):
    _remember_folder("gobos", self.gobo_folder)


def _on_scene_preset_folder(self, context):
    _remember_folder("presets", self.preset_folder)


class LM_HDRISettings(PropertyGroup):
    hdri_folder: StringProperty(
        name="HDRI Folder",
        subtype='DIR_PATH',
        update=_on_scene_hdri_folder,
        description="Folder containing .exr / .hdr files",
    )
    selected_hdri: EnumProperty(
        name="HDRI",
        items=hdri_enum_items,
        update=update_hdri_selected,
        description="HDRI files found in the folder",
    )
    rotation: FloatVectorProperty(
        name="Rotation",
        subtype='EULER',
        size=3,
        default=(0.0, 0.0, 0.0),
        update=update_hdri_rotation,
        description="Rotation of the environment mapping",
    )
    power: FloatProperty(
        name="Strength",
        default=1.0,
        min=0.0,
        soft_max=10.0,
        update=update_hdri_power,
        description="Strength of the environment background",
    )
    shift_rmb_rotate: BoolProperty(
        name="Rotate with Shift+RMB",
        description="Drag with Shift+Right Mouse in the viewport to rotate the HDRI",
        default=False,
    )
    hide_from_camera: BoolProperty(
        name="Hide from Camera",
        description="Show a flat color to the camera instead of the HDRI "
                    "(lighting and reflections keep the HDRI)",
        default=False,
        update=update_hdri_hide_from_camera,
    )
    camera_color: FloatVectorProperty(
        name="Camera Color",
        subtype='COLOR',
        size=3,
        min=0.0,
        max=1.0,
        default=(0.0, 0.0, 0.0),
        update=update_hdri_camera_color,
        description="Color visible to the camera when the HDRI is hidden",
    )


_FOLDER_CHAIN = (
    # (scene group, scene attr, prefs attr, bundled subfolder)
    ("lm_hdri", "hdri_folder", "hdri_folder", "hdri"),
    ("lm_ies", "ies_folder", "ies_folder", "ies"),
    ("lm_gobo", "gobo_folder", "gobo_folder", "gobos"),
    ("lm_presets", "preset_folder", "presets_folder", "presets"),
)


def _folder_label(folder):
    """Tail of a path for panel warnings — the picker field above already
    shows the full path."""
    name = os.path.basename(os.path.normpath(folder))
    return name or folder


def _resolve_scene_folders():
    """Scene library folders: a live saved folder always wins; an empty or
    dead one (library moved / deleted) falls back to preferences, then to
    the last folder remembered in the shared config file, then to the
    library bundled with team builds. A dead path is kept when nothing
    live is available — the panel then says 'Folder not found'. Seeding
    writes are guarded so that filling a scene from the config does not
    echo back into the config nor overwrite explicit defaults."""
    global _folder_sync_lock
    try:
        scene = getattr(bpy.context, "scene", None)
        if scene is None:
            return
        prefs = get_lm_prefs(bpy.context)
        folders = _config_folders()
        for group, scene_attr, prefs_attr, sub in _FOLDER_CHAIN:
            props = getattr(scene, group, None)
            if props is None:
                continue
            current = getattr(props, scene_attr, "")
            if current and os.path.isdir(current):
                continue
            pref_value = getattr(prefs, prefs_attr, "") if prefs is not None else ""
            _folder_sync_lock = True
            try:
                for candidate in (pref_value, folders.get(sub, ""),
                                  _bundled_dir(sub)):
                    if candidate and os.path.isdir(candidate):
                        setattr(props, scene_attr, candidate)
                        break
            finally:
                _folder_sync_lock = False
    except Exception:
        pass


def _on_pref_hdri(self, context):
    _resolve_scene_folders()


def _on_pref_ies(self, context):
    _resolve_scene_folders()


def _on_pref_gobo(self, context):
    _resolve_scene_folders()


def _on_pref_presets(self, context):
    _resolve_scene_folders()


class LM_AddonPreferences(AddonPreferences):
    bl_idname = __package__

    hdri_folder: StringProperty(
        name="Default HDRI Folder",
        subtype='DIR_PATH',
        update=_on_pref_hdri,
        description="Folder used when the current scene has no HDRI folder set",
    )
    ies_folder: StringProperty(
        name="Default IES Folder",
        subtype='DIR_PATH',
        update=_on_pref_ies,
        description="Folder used when the current scene has no IES folder set",
    )
    gobo_folder: StringProperty(
        name="Default Gobo Folder",
        subtype='DIR_PATH',
        update=_on_pref_gobo,
        description="Folder used when the current scene has no gobo folder set",
    )
    presets_folder: StringProperty(
        name="Default Presets Folder",
        subtype='DIR_PATH',
        update=_on_pref_presets,
        description="Folder used when the current scene has no presets "
                    "folder set",
    )
    favorites: CollectionProperty(
        type=LM_FavoriteSlot,
        name="Favorite Setups",
        description="Preset setups marked as favorites (global)",
    )
    # Update checker — state of the last manual check
    update_auto_check: BoolProperty(
        name="Check for updates daily", default=True,
        description="Silently compare the installed version with the latest "
                    "GitHub release once a day (one anonymous request)")
    update_checking: BoolProperty(name="Checking", default=False, options={'SKIP_SAVE'})
    update_result: StringProperty(name="Update Check Result", default="")
    update_url: StringProperty(name="Latest Release URL", default="")

    def draw(self, context):
        layout = self.layout

        box = layout.box()
        box.label(text="Updates", icon='WORLD')
        box.prop(self, "update_auto_check")
        row = box.row(align=True)
        row.operator("light_manager.check_updates",
                     text="Checking..." if self.update_checking else "Check for updates",
                     icon='FILE_REFRESH')
        if self.update_result:
            stale_update = (self.update_result.startswith("Update available")
                            and update_checker is not None
                            and not update_checker.result_is_valid())
            if self.update_result.startswith("Update available") and not stale_update:
                box.row(align=True).operator("light_manager.open_releases",
                                             text=self.update_result,
                                             icon='URL')
            else:
                hint = box.row()
                hint.enabled = False
                if stale_update:
                    hint.label(text="Up to date (%s)"
                               % self.update_result.rsplit(":", 1)[1].strip(),
                               icon='INFO')
                else:
                    hint.label(text=self.update_result, icon='INFO')

        layout.prop(self, "hdri_folder")
        layout.prop(self, "ies_folder")
        layout.prop(self, "gobo_folder")
        layout.prop(self, "presets_folder")
        if len(self.favorites):
            layout.label(text="Favorite setups: %d" % len(self.favorites))

        box = layout.box()
        box.label(text="Installed Preset Packages")
        base = _live_preset_base(context)
        packages = _package_rows(base) if base else []
        if not base:
            box.label(text="No presets folder", icon='INFO')
            return
        if not packages:
            box.label(text="No packages installed", icon='INFO')
            return
        box.label(text="Folder: " + base, icon='FILE_FOLDER')
        box.label(text="Removed packages stay in .lm-recovery-*")
        for name, count in packages:
            row = box.row(align=True)
            row.label(text="%s (%d)" % (name, count))
            row.operator("light_manager.preset_package_remove",
                         text="", icon='X').package = name
        box.operator("light_manager.preset_package_remove_all",
                     icon='TRASH')


@persistent
def load_post_handler(dummy):
    """Seed empty scene library folders from preferences / the shared
    config and repair saved folders that no longer exist on disk."""
    _reset_light_cache()
    _reset_browsers()
    try:
        context = bpy.context
        scene = getattr(context, "scene", None)
        if scene is None or not hasattr(scene, "lm_hdri"):
            return
        _resolve_scene_folders()
        # keep the fixed-height light list in sync with the loaded file
        if hasattr(scene, "lm_settings") and hasattr(scene.lm_settings,
                                                    "lights_slots"):
            _sync_light_slots(scene.lm_settings, get_scene_lights(context))
        # Rotate toggle is always off in a fresh session — otherwise users
        # forget Shift+RMB is hijacked and blame the default navigation
        if hasattr(scene, "lm_hdri"):
            scene.lm_hdri.shift_rmb_rotate = False
        # same for the G placement arming — never hijack G unexpectedly
        try:
            for ob in context.scene.objects:
                if getattr(ob, "lm_place_enable", False):
                    ob.lm_place_enable = False
        except Exception:
            pass
    except Exception:
        pass


# ---------------------------------------------------------------------------
#  Light temperature (Kelvin)
# ---------------------------------------------------------------------------

def kelvin_to_rgb(kelvin):
    """Blackbody temperature -> linear RGB (Tanner Helland approximation)."""
    t = max(1000.0, min(kelvin, 40000.0)) / 100.0

    if t <= 66:
        r = 255.0
        g = 99.4708025861 * math.log(t) - 161.1195681661
    else:
        r = 329.698727446 * ((t - 60) ** -0.1332047592)
        g = 288.1221695283 * ((t - 60) ** -0.0755148492)

    if t >= 66:
        b = 255.0
    elif t <= 19:
        b = 0.0
    else:
        b = 138.5177312231 * math.log(t - 10) - 305.0447927307

    srgb = [max(0.0, min(c, 255.0)) / 255.0 for c in (r, g, b)]
    # sRGB -> linear, light.color expects linear values
    return tuple((c / 12.92) if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
                 for c in srgb)


def get_obj_light(obj):
    return obj.data if obj.type == 'LIGHT' else None


LM_BB_NODE = 'LM Blackbody'

def _private_light(obj):
    """Do not edit other instances of a shared light shader."""
    light = get_obj_light(obj)
    if light is not None and (getattr(light, "users", 1) > 1
                              or getattr(light, "library", None)):
        obj.data = light.copy()
        light = obj.data
    return light
def _kelvin_targets(light):
    """Emission nodes whose Color input Kelvin may drive (unlinked only)."""
    if not light.use_nodes or light.node_tree is None:
        return []
    return [node for node in light.node_tree.nodes
            if node.type == 'EMISSION' and not node.inputs['Color'].is_linked]


def _lm_apply_kelvin(self, kelvin):
    """Write temperature to the light according to the mode stored on enable."""
    light = get_obj_light(self)
    if light is None:
        return
    if self.get("lm_kelvin_mode") == "nodes" and light.use_nodes and light.node_tree:
        for node in light.node_tree.nodes:
            if node.get('lm_role') == LM_BB_NODE:
                node.inputs[0].default_value = kelvin
    else:
        light.color = kelvin_to_rgb(kelvin)


def lm_temperature_get(self):
    return self.get("lm_temperature", 6500.0)


def lm_temperature_set(self, value):
    self["lm_temperature"] = value
    _lm_apply_kelvin(self, value)


def lm_use_temperature_update(self, context):
    light = _private_light(self)
    if light is None:
        return
    if self.lm_use_temperature:
        targets = _kelvin_targets(light)
        if targets:
            # Node light: remember emission colors, drive them via Blackbody
            self["lm_kelvin_mode"] = "nodes"
            saved = {node.name: list(node.inputs['Color'].default_value[:3])
                     for node in targets}
            self["lm_base_data"] = json.dumps({"emissions": saved})
            tree = light.node_tree
            bb = _owned(tree.nodes, LM_BB_NODE)
            if bb is None or bb.type != 'BLACKBODY':
                bb = tree.nodes.new('ShaderNodeBlackbody')
                _mark(bb, LM_BB_NODE)
                bb.label = LM_BB_NODE
                first = targets[0]
                bb.location = (first.location.x - 200, first.location.y)
            for node in targets:
                tree.links.new(bb.outputs[0], node.inputs['Color'])
            bb.inputs[0].default_value = lm_temperature_get(self)
        else:
            # Plain light: remember light.color and write it directly
            self["lm_kelvin_mode"] = "color"
            if "lm_base_data" not in self:
                self["lm_base_data"] = json.dumps({"color": list(light.color)})
            light.color = kelvin_to_rgb(lm_temperature_get(self))
    else:
        raw = self.get("lm_base_data")
        saved = None
        if raw:
            try:
                saved = json.loads(raw)
            except Exception:
                saved = None
        if saved and "emissions" in saved and light.use_nodes and light.node_tree:
            for name, color in saved["emissions"].items():
                node = light.node_tree.nodes.get(name)
                if node is None:
                    continue
                inp = node.inputs['Color']
                for link in list(inp.links):
                    if link.from_node.get('lm_role') == LM_BB_NODE:
                        light.node_tree.links.remove(link)
                inp.default_value = (list(color) + [1.0, 1.0])[:4]
            for node in list(light.node_tree.nodes):
                if node.type == 'BLACKBODY' and node.get("lm_role") == LM_BB_NODE:
                    light.node_tree.nodes.remove(node)
        elif saved and "color" in saved:
            light.color = saved["color"]
        for key in ("lm_base_data", "lm_kelvin_mode", "lm_temperature"):
            if key in self:
                del self[key]


# ---------------------------------------------------------------------------
#  IES — photometric profile browser
# ---------------------------------------------------------------------------

IES_EXTENSIONS = ('.ies',)
_ies_pcoll = None        # preview collection, created in register()
_ies_enum_cache = []     # dynamic enum items must outlive the callback
_ies_cache_folder = None


def ies_enum_items(self, context):
    return _browser("ies", self.ies_folder)


def _ies_thumbnail(folder, basename, paths=None):
    """Lumio-style optional thumbnail: <folder>/thumbnails/<name>.jpg|png."""
    paths = {} if paths is None else paths
    files = _thumbs(os.path.join(folder, "thumbnails"), paths)
    for ext in ('.jpg', '.jpeg', '.png'):
        candidate = files.get(os.path.normcase(basename + ext))
        if candidate:
            return candidate
    return None


class LM_IESSettings(PropertyGroup):
    ies_folder: StringProperty(
        name="IES Folder",
        subtype='DIR_PATH',
        update=_on_scene_ies_folder,
        description="Folder containing .ies files",
    )
    selected_ies: EnumProperty(
        name="IES",
        items=ies_enum_items,
        description="IES files found in the folder",
    )


# ---------------------------------------------------------------------------
#  Sun helper — aim a sun light by time & location (NOAA algorithm, public domain)
# ---------------------------------------------------------------------------

def _julian_day(year, month, day, hour_utc):
    a = (14 - month) // 12
    y = year + 4800 - a
    m = month + 12 * a - 3
    jdn = day + (153 * m + 2) // 5 + 365 * y + y // 4 - y // 100 + y // 400 - 32045
    return jdn + (hour_utc - 12.0) / 24.0


def sun_azimuth_elevation(year, month, day, hour_local, latitude, longitude, utc_offset):
    """Solar position (NOAA, public domain). hour_local = local clock time.
    Returns (azimuth_deg, elevation_deg); azimuth measured from north, clockwise."""
    jd = _julian_day(year, month, day, hour_local - utc_offset)
    n = jd - 2451545.0

    mean_lon = (280.460 + 0.9856474 * n) % 360.0
    mean_anom = math.radians((357.528 + 0.9856003 * n) % 360.0)
    ecl_lon = math.radians(mean_lon + 1.915 * math.sin(mean_anom)
                           + 0.020 * math.sin(2.0 * mean_anom))
    obliq = math.radians(23.439 - 0.0000004 * n)

    alpha = math.atan2(math.cos(obliq) * math.sin(ecl_lon), math.cos(ecl_lon))
    decl = math.asin(math.sin(obliq) * math.sin(ecl_lon))

    gmst = (280.46061837 + 360.98564736629 * n) % 360.0
    ha = math.radians(((gmst + longitude - math.degrees(alpha) + 180.0) % 360.0) - 180.0)

    lat = math.radians(latitude)
    cos_zen = (math.sin(lat) * math.sin(decl)
               + math.cos(lat) * math.cos(decl) * math.cos(ha))
    cos_zen = max(-1.0, min(1.0, cos_zen))
    elevation = 90.0 - math.degrees(math.acos(cos_zen))

    az = math.atan2(math.sin(ha),
                    math.cos(ha) * math.sin(lat) - math.tan(decl) * math.cos(lat))
    azimuth = (math.degrees(az) + 180.0) % 360.0
    return azimuth, elevation


def _day_declination(year, month, day):
    """Sun declination at local noon (radians) + equation of time (minutes)."""
    jd = _julian_day(year, month, day, 12.0)
    n = jd - 2451545.0
    mean_lon = (280.460 + 0.9856474 * n) % 360.0
    mean_anom = math.radians((357.528 + 0.9856003 * n) % 360.0)
    ecl_lon = math.radians(mean_lon + 1.915 * math.sin(mean_anom)
                           + 0.020 * math.sin(2.0 * mean_anom))
    obliq = math.radians(23.439 - 0.0000004 * n)
    alpha = math.degrees(math.atan2(math.cos(obliq) * math.sin(ecl_lon),
                                    math.cos(ecl_lon)))
    decl = math.asin(math.sin(obliq) * math.sin(ecl_lon))
    eq_time_min = 4.0 * ((mean_lon - alpha + 180.0) % 360.0 - 180.0)
    return decl, eq_time_min


def _sunrise_sunset(year, month, day, latitude, longitude, utc_offset):
    """Return (sunrise_hours, sunset_hours) in local clock time, or (None, None)."""
    decl, eq_time_min = _day_declination(year, month, day)
    lat = math.radians(latitude)
    cos_ha0 = ((math.cos(math.radians(90.833)) - math.sin(lat) * math.sin(decl))
               / (math.cos(lat) * math.cos(decl)))
    if not -1.0 <= cos_ha0 <= 1.0:
        return None, None  # polar day/night
    ha0_min = 4.0 * math.degrees(math.acos(cos_ha0))
    solar_noon_utc = 720.0 - 4.0 * longitude - eq_time_min
    rise = (solar_noon_utc - ha0_min) / 60.0 + utc_offset
    set_ = (solar_noon_utc + ha0_min) / 60.0 + utc_offset
    return rise % 24.0, set_ % 24.0


def _format_hours(hours):
    if hours is None or hours < 0:
        return "—"
    h = int(hours)
    m = int(round((hours - h) * 60))
    if m == 60:
        h, m = h + 1, 0
    return "%02d:%02d" % (h % 24, m)


def lm_sun_update(self, context):
    """Recompute position data and aim the sun object."""
    az, el, az_rad, el_rad = _lm_sun_dir(self)

    rise, set_ = _sunrise_sunset(self.year, self.month, self.day,
                                 self.latitude, self.longitude, self.utc_offset)
    self["sun_elevation"] = el
    self["sun_azimuth"] = az
    self["sunrise"] = rise if rise is not None else -1.0
    self["sunset"] = set_ if set_ is not None else -1.0

    if self.use_sky_sync:
        _sync_world_sky(az, el, self.id_data)

    obj = self.sun_object
    if obj is None or obj.type != 'LIGHT':
        return
    direction = Vector((math.sin(az_rad) * math.cos(el_rad),
                        math.cos(az_rad) * math.cos(el_rad),
                        math.sin(el_rad)))
    rot = (-direction).to_track_quat('-Z', 'Y').to_euler()
    if obj.data is not None and obj.data.type == 'SUN':
        # Sun light is directional — placement doesn't affect anything,
        # moving it would only confuse the user
        obj.rotation_euler = rot
    else:
        obj.location = direction * self.sun_distance
        obj.rotation_euler = rot

    if self.kelvin_from_elevation:
        if getattr(self, "kelvin_target", None) != obj:
            self.kelvin_target = obj
        _sun_kelvin_apply(obj, _sun_kelvin_for_elevation(el))


def _sun_kelvin_for_elevation(el):
    """Horizon (0°) = 2000K, rising to 6500K at 20° and above."""
    t = max(0.0, min(el / 20.0, 1.0))
    return 2000.0 + (6500.0 - 2000.0) * t


LM_SUN_BB_NODE = 'LM Sun Blackbody'


def _sun_kelvin_apply(obj, kelvin):
    """Drive the sun light color from elevation.  First call remembers the
    author color (plain light.color or unlinked emission colors) in an ID
    prop together with the branch choice — the branch must stay fixed for
    the whole run: once the blackbody is linked, _kelvin_targets() goes
    empty and would otherwise flip the next update into the color branch."""
    light = _private_light(obj)
    if light is None:
        return
    raw = obj.get("lm_sun_base_data")
    saved = None
    if raw:
        try:
            saved = json.loads(raw)
        except Exception:
            saved = None
    if not saved or "mode" not in saved:
        targets = _kelvin_targets(light)
        mode = "nodes" if targets else "color"
        if mode == "nodes":
            saved = {"mode": mode,
                     "emissions": {node.name: list(node.inputs['Color'].default_value[:3])
                                   for node in targets}}
        else:
            saved = {"mode": mode, "color": list(light.color)}
        obj["lm_sun_base_data"] = json.dumps(saved)
    if saved["mode"] == "nodes" and light.use_nodes and light.node_tree:
        tree = light.node_tree
        bb = _owned(tree.nodes, LM_SUN_BB_NODE)
        if bb is None or bb.type != 'BLACKBODY':
            bb = tree.nodes.new('ShaderNodeBlackbody')
            _mark(bb, LM_SUN_BB_NODE)
            bb.label = LM_SUN_BB_NODE
            emission = next((n for n in tree.nodes if n.type == 'EMISSION'), None)
            if emission is not None:
                bb.location = (emission.location.x - 200, emission.location.y)
        for node in tree.nodes:
            if node.type == 'EMISSION' and not node.inputs['Color'].is_linked:
                tree.links.new(bb.outputs[0], node.inputs['Color'])
        bb.inputs[0].default_value = kelvin
    else:
        light.color = kelvin_to_rgb(kelvin)


def _sun_kelvin_restore(obj):
    """Undo _sun_kelvin_apply: remove the blackbody node, restore colors."""
    light = obj.data
    raw = obj.get("lm_sun_base_data")
    if raw is None or light is None:
        return
    try:
        saved = json.loads(raw)
    except Exception:
        saved = None
    if saved and saved.get("mode") == "nodes" and light.use_nodes and light.node_tree:
        tree = light.node_tree
        for name, color in saved.get("emissions", {}).items():
            node = tree.nodes.get(name)
            if node is None:
                continue
            inp = node.inputs['Color']
            for link in list(inp.links):
                if link.from_node.get('lm_role') == LM_SUN_BB_NODE:
                    tree.links.remove(link)
            inp.default_value = (list(color) + [1.0, 1.0])[:4]
        for node in list(tree.nodes):
            if node.type == 'BLACKBODY' and node.get("lm_role") == LM_SUN_BB_NODE:
                tree.nodes.remove(node)
    elif saved and "color" in saved:
        light.color = saved["color"]
    if "lm_sun_base_data" in obj:
        del obj["lm_sun_base_data"]


def lm_kelvin_from_elevation_update(self, context):
    obj = self.sun_object
    if obj is None or obj.type != 'LIGHT':
        return
    if self.kelvin_from_elevation:
        lm_sun_update(self, context)
    else:
        _sun_kelvin_restore(obj)
        self.kelvin_target = None


LM_SKY_NODE = 'LM Sky'


def _sync_world_sky(az, el, scene=None):
    """Point the world's Sky Texture at the sun.  Uses the first TEX_SKY
    node in the world tree (our 'LM Sky' preferred); if none exists, creates
    a Nishita one and wires it into an unlinked Background."""
    try:
        scene = scene if scene is not None else bpy.context.scene
        world = scene.world
        if world and (getattr(world, "users", 1) > 1 or getattr(world, "library", None)):
            scene.world = world.copy()
            world = scene.world
        if world is None or not world.use_nodes or world.node_tree is None:
            return
        nt = world.node_tree
        sky = nt.nodes.get(LM_SKY_NODE)
        if sky is None or sky.type != 'TEX_SKY':
            sky = next((n for n in nt.nodes if n.type == 'TEX_SKY'), None)
        if sky is None:
            sky = nt.nodes.new('ShaderNodeTexSky')
            sky.name = LM_SKY_NODE
            sky.label = LM_SKY_NODE
            # keep the factory sky_type (NISHITA in 4.x, MULTIPLE_SCATTERING
            # in 5.x — both expose sun_elevation/sun_rotation); only kill the
            # disc: the scene already has a real sun lamp driving this sync
            try:
                sky.sun_disc = False
            except Exception:
                pass
            bg = next((n for n in nt.nodes if n.type == 'BACKGROUND'), None)
            if bg is not None and not bg.inputs['Color'].is_linked:
                nt.links.new(sky.outputs[0], bg.inputs['Color'])
        sky.sun_elevation = math.radians(el)
        sky.sun_rotation = math.radians(az)
    except Exception:
        pass


def _lm_sun_dir(props):
    az, el = sun_azimuth_elevation(
        props.year, props.month, props.day, props.time_hours,
        props.latitude, props.longitude, props.utc_offset)
    az = (az + math.degrees(props.north_offset)) % 360.0
    return az, el, math.radians(az), math.radians(el)


def _sun_elev_get(self):
    return self.get("sun_elevation", 0.0)


def _sun_target_changed(self, context):
    previous = self.kelvin_target
    if previous is not None and previous != self.sun_object:
        _sun_kelvin_restore(previous)
        self.kelvin_target = None
    lm_sun_update(self, context)


class LM_SunSettings(PropertyGroup):
    kelvin_target: PointerProperty(type=bpy.types.Object, options={'HIDDEN'})
    sun_object: PointerProperty(
        name="Sun",
        type=bpy.types.Object,
        description="Sun light to aim",
        update=_sun_target_changed,
    )
    time_hours: FloatProperty(
        name="Time (hours)", min=0.0, max=24.0, default=12.0,
        update=lm_sun_update,
        description="Local time of day — keyframe it to animate the day")
    day: IntProperty(name="Day", min=1, max=31, default=21, update=lm_sun_update)
    month: IntProperty(name="Month", min=1, max=12, default=6, update=lm_sun_update)
    year: IntProperty(name="Year", min=1900, max=2100, default=2026,
                      update=lm_sun_update)
    latitude: FloatProperty(name="Latitude", min=-90.0, max=90.0, default=55.75,
                            update=lm_sun_update,
                            description="Degrees; positive is north")
    longitude: FloatProperty(name="Longitude", min=-180.0, max=180.0, default=37.62,
                             update=lm_sun_update,
                             description="Degrees; positive is east")
    utc_offset: FloatProperty(name="UTC Offset", min=-12.0, max=14.0, default=3.0,
                              update=lm_sun_update,
                              description="Time zone offset from UTC in hours")
    north_offset: FloatProperty(
        name="North Offset", min=0.0, max=math.tau, default=0.0, subtype='ANGLE',
        update=lm_sun_update,
        description="Rotate the whole setup: where north is in the scene")
    sun_distance: FloatProperty(
        name="Distance", min=0.1, default=100.0, unit='LENGTH',
        update=lm_sun_update,
        description="Placement of non-sun lights; sun lamps only rotate")
    use_sky_sync: BoolProperty(
        name="Sky Texture Sync",
        default=False,
        update=lm_sun_update,
        description="Drive the world's Sky Texture (Nishita) from the sun "
                    "position — creates one if the world has none",
    )
    kelvin_from_elevation: BoolProperty(
        name="Kelvin from Elevation",
        default=False,
        update=lm_kelvin_from_elevation_update,
        description="Warm the sun light near the horizon (2000K at 0°) up "
                    "to 6500K at 20° and above; toggling off restores the "
                    "author color",
    )
    # read-only computed values (written by lm_sun_update)
    sun_elevation: FloatProperty(get=_sun_elev_get)
    sun_azimuth: FloatProperty(get=lambda self: self.get("sun_azimuth", 0.0))
    sunrise: FloatProperty(get=lambda self: self.get("sunrise", -1.0))
    sunset: FloatProperty(get=lambda self: self.get("sunset", -1.0))


@persistent
def sun_frame_handler(scene):
    """Re-aim the sun on frame changes — animates the day when Time is keyed."""
    try:
        if bpy.app.is_job_running("RENDER") or bpy.app.is_job_running("OBJECT_BAKE"):
            return
        props = scene.lm_sun
        if props.sun_object is not None:
            lm_sun_update(props, None)
    except Exception:
        pass


class LM_OT_sun_preset(bpy.types.Operator):
    """Set the time to a classic lighting moment."""
    bl_idname = "light_manager.sun_preset"
    bl_label = "Sun Preset"
    bl_options = {'REGISTER', 'UNDO'}

    preset: EnumProperty(
        name="Preset",
        items=[
            ('NOON', "Noon", "Solar noon — 12:00"),
            ('GOLDEN', "Golden Hour", "One hour before sunset"),
            ('SUNSET', "Sunset", "The sunset moment"),
        ],
        default='NOON',
    )

    def execute(self, context):
        props = context.scene.lm_sun
        if self.preset == 'NOON':
            props.time_hours = 12.0
        else:
            sunset = props.get("sunset", -1.0)
            if sunset < 0:
                self.report({'WARNING'}, "No sunset for this date/location")
                return {'CANCELLED'}
            props.time_hours = sunset if self.preset == 'SUNSET' else (sunset - 1.0) % 24.0
        return {'FINISHED'}


class LM_PT_SunPanel(bpy.types.Panel):
    bl_label = "Sun"
    bl_idname = "LM_PT_sun_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "LAMPOCHKA"
    bl_parent_id = "LM_PT_main_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        sun = context.scene.lm_sun

        col = layout.column(align=True)
        col.prop(sun, "sun_object")

        col = layout.column(align=True)
        col.prop(sun, "time_hours", text="Time (hours)")
        row = col.row(align=True)
        row.prop(sun, "day")
        row.prop(sun, "month")
        row.prop(sun, "year")
        row = col.row(align=True)
        row.prop(sun, "latitude")
        row.prop(sun, "longitude")
        row = col.row(align=True)
        row.prop(sun, "utc_offset")
        row.prop(sun, "north_offset")
        col.prop(sun, "sun_distance")

        row = layout.row(align=True)
        row.operator("light_manager.sun_preset", text="Noon").preset = 'NOON'
        row.operator("light_manager.sun_preset", text="Golden").preset = 'GOLDEN'
        row.operator("light_manager.sun_preset", text="Sunset").preset = 'SUNSET'

        col = layout.column(align=True)
        col.label(text="Elevation: %.1f°   Azimuth: %.1f°"
                  % (sun.sun_elevation, sun.sun_azimuth))
        col.label(text="Sunrise %s   Sunset %s"
                  % (_format_hours(sun.sunrise), _format_hours(sun.sunset)))

        col = layout.column(align=True)
        col.prop(sun, "use_sky_sync")
        col.prop(sun, "kelvin_from_elevation")

        box = layout.box()
        col = box.column(align=True)
        col.label(text="Animate: keyframe Time —", icon='ANIM')
        col.label(text="the sun follows every frame")


# ---------------------------------------------------------------------------
#  Gobo — texture projection for spot lights
# ---------------------------------------------------------------------------

GOBO_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.tif', '.tiff', '.bmp')
_gobo_pcoll = None        # preview collection, created in register()
_gobo_enum_cache = []     # dynamic enum items must outlive the callback
_gobo_cache_folder = None

LM_GOBO_TEXCOORD = 'LM Gobo TexCoord'
LM_GOBO_MAPPING = 'LM Gobo Mapping'
LM_GOBO_IMAGE = 'LM Gobo Image'
LM_GOBO_INVERT = 'LM Gobo Invert'
LM_GOBO_MIX = 'LM Gobo Mix'


def gobo_enum_items(self, context):
    return _browser("gobo", self.gobo_folder)


GOBO_PROP_DEFAULTS = {
    "lm_gobo_rot": 0.0, "lm_gobo_scale_x": 1.0, "lm_gobo_scale_y": 1.0,
    "lm_gobo_offset_x": 0.0, "lm_gobo_offset_y": 0.0,
    "lm_gobo_mix": 1.0, "lm_gobo_invert": False, "lm_gobo_flipx": False,
}


IES_PROP_DEFAULTS = {"lm_ies_power": 1.0, "lm_ies_mix": 1.0}


def _bundled_dir(subfolder):
    """Library folder shipped inside this build (team edition packages a
    libraries/ dir next to the code; the public build has none)."""
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "libraries")
    path = os.path.join(base, subfolder)
    return path if os.path.isdir(path) else ""


def _sock(collection, name):
    """First socket with this name and a VALUE type (ShaderNodeMix repeats
    the same names for its FLOAT/VECTOR/COLOR variants)."""
    return next(s for s in collection if s.name == name and s.type == 'VALUE')


def _gprop(light, name):
    """Per-light addon prop with a fallback default (mock/test safe)."""
    default = GOBO_PROP_DEFAULTS.get(name, IES_PROP_DEFAULTS.get(name))
    return getattr(light, name, default)


def _gobo_prop_update(self, context):
    _gobo_sync(self)


def _gobo_sync(light):
    """Write the per-light gobo props into the node chain (if present)."""
    if not light.use_nodes or light.node_tree is None:
        return
    nodes = light.node_tree.nodes
    links = light.node_tree.links
    image = _owned(nodes, LM_GOBO_IMAGE)
    mix = _owned(nodes, LM_GOBO_MIX)
    if image is None or mix is None or image.type != 'TEX_IMAGE':
        return
    invert = _owned(nodes, LM_GOBO_INVERT)
    if invert is None or invert.type != 'INVERT':
        invert = nodes.new('ShaderNodeInvert')
        _mark(invert, LM_GOBO_INVERT)
        invert.label = LM_GOBO_INVERT
        invert.location = (image.location.x + 100, image.location.y - 100)
        links.new(image.outputs['Color'], invert.inputs['Color'])
        links.new(invert.outputs['Color'], mix.inputs['Color2'])
    invert.inputs['Fac'].default_value = 1.0 if _gprop(light, "lm_gobo_invert") else 0.0
    mix.inputs['Fac'].default_value = float(_gprop(light, "lm_gobo_mix"))
    mapping = _owned(nodes, LM_GOBO_MAPPING)
    if mapping is not None and mapping.type == 'MAPPING':
        sx = float(_gprop(light, "lm_gobo_scale_x"))
        if _gprop(light, "lm_gobo_flipx"):
            sx = -sx
        mapping.inputs['Scale'].default_value = (
            sx, float(_gprop(light, "lm_gobo_scale_y")), 1.0)
        mapping.inputs['Location'].default_value = (
            float(_gprop(light, "lm_gobo_offset_x")),
            float(_gprop(light, "lm_gobo_offset_y")), 0.0)
        mapping.inputs['Rotation'].default_value[2] = math.radians(
            float(_gprop(light, "lm_gobo_rot")))


class LM_GoboSettings(PropertyGroup):
    gobo_folder: StringProperty(
        name="Gobo Folder",
        subtype='DIR_PATH',
        update=_on_scene_gobo_folder,
        description="Folder containing gobo textures",
    )
    selected_gobo: EnumProperty(
        name="Gobo",
        items=gobo_enum_items,
        description="Gobo textures found in the folder",
    )


def _gobo_light_nodes(light):
    """(nodes, links, emission, output) for a node light, or (None, ...)."""
    if not light.use_nodes or light.node_tree is None:
        return None, None, None, None
    nodes = light.node_tree.nodes
    links = light.node_tree.links
    emission = next((n for n in nodes if n.type == 'EMISSION'), None)
    output = next((n for n in nodes if n.type == 'OUTPUT_LIGHT'), None)
    return nodes, links, emission, output


def _gobo_cleanup_orphans(nodes):
    """Drop gobo texture-coordinate chains left without links."""
    for node in list(nodes):
        if (node.type == 'TEX_COORD'
                and not any(out.links for out in node.outputs)
                and node.get("lm_role") == LM_GOBO_TEXCOORD):
            nodes.remove(node)


def _lm_apply_gobo(obj, filepath):
    """Build or update the gobo projection chain on this light object."""
    light = _private_light(obj)
    if light is None:
        return {'CANCELLED'}

    image = bpy.data.images.load(filepath, check_existing=True)
    was_nodes = light.use_nodes
    light.use_nodes = True
    nodes, links, emission, output = _gobo_light_nodes(light)

    if emission is None or output is None:
        # No usable light chain — build a clean gobo setup
        light.use_nodes = True
        nodes = light.node_tree.nodes
        links = light.node_tree.links
        if len(nodes):
            light.use_nodes = was_nodes
            return {'CANCELLED'}
        texcoord = nodes.new('ShaderNodeTexCoord')
        _mark(texcoord, LM_GOBO_TEXCOORD)
        texcoord.label = LM_GOBO_TEXCOORD
        mapping = nodes.new('ShaderNodeMapping')
        _mark(mapping, LM_GOBO_MAPPING)
        mapping.label = LM_GOBO_MAPPING
        tex_image = nodes.new('ShaderNodeTexImage')
        _mark(tex_image, LM_GOBO_IMAGE)
        tex_image.label = LM_GOBO_IMAGE
        tex_image.image = image
        emission = nodes.new('ShaderNodeEmission')
        output = nodes.new('ShaderNodeOutputLight')

        texcoord.location = (-600, 0)
        mapping.location = (-400, 0)
        tex_image.location = (-200, 0)
        emission.location = (0, 0)
        output.location = (200, 0)

        invert = nodes.new('ShaderNodeInvert')
        _mark(invert, LM_GOBO_INVERT)
        invert.label = LM_GOBO_INVERT
        invert.location = (-100, 0)
        mix = nodes.new('ShaderNodeMixRGB')
        _mark(mix, LM_GOBO_MIX)
        mix.label = LM_GOBO_MIX
        mix.blend_type = 'MULTIPLY'
        mix.location = (100, 0)
        mix.inputs['Color1'].default_value = (1.0, 1.0, 1.0, 1.0)
        links.new(texcoord.outputs['Generated'], mapping.inputs['Vector'])
        links.new(mapping.outputs['Vector'], tex_image.inputs['Vector'])
        links.new(tex_image.outputs['Color'], invert.inputs['Color'])
        links.new(invert.outputs['Color'], mix.inputs['Color2'])
        links.new(mix.outputs['Color'], emission.inputs['Color'])
        links.new(emission.outputs['Emission'], output.inputs['Surface'])
    else:
        # Existing chain — insert (or update) the multiply mix before Emission Color
        tex_image = _owned(nodes, LM_GOBO_IMAGE)
        if tex_image is None or tex_image.type != 'TEX_IMAGE':
            texcoord = nodes.new('ShaderNodeTexCoord')
            _mark(texcoord, LM_GOBO_TEXCOORD)
            texcoord.label = LM_GOBO_TEXCOORD
            mapping = nodes.new('ShaderNodeMapping')
            _mark(mapping, LM_GOBO_MAPPING)
            mapping.label = LM_GOBO_MAPPING
            tex_image = nodes.new('ShaderNodeTexImage')
            _mark(tex_image, LM_GOBO_IMAGE)
            tex_image.label = LM_GOBO_IMAGE
            texcoord.location = (-600, emission.location.y)
            mapping.location = (-400, emission.location.y)
            tex_image.location = (-200, emission.location.y)
            links.new(texcoord.outputs['Generated'], mapping.inputs['Vector'])
            links.new(mapping.outputs['Vector'], tex_image.inputs['Vector'])
        tex_image.image = image

        mix = _owned(nodes, LM_GOBO_MIX)
        color_in = emission.inputs['Color']
        if mix is None or mix.type != 'MIX_RGB':
            if mix is not None:
                nodes.remove(mix)
            mix = nodes.new('ShaderNodeMixRGB')
            _mark(mix, LM_GOBO_MIX)
            mix.label = LM_GOBO_MIX
            mix.blend_type = 'MULTIPLY'
            mix.location = (color_in.links[0].from_node.location.x + 100,
                            emission.location.y - 200) if color_in.is_linked \
                else (emission.location.x - 100, emission.location.y - 200)
            if color_in.is_linked:
                src = color_in.links[0].from_socket
            else:
                src = None
                mix.inputs['Color1'].default_value = tuple(
                    color_in.default_value[:3]) + (1.0,)
            links.new(mix.outputs['Color'], color_in)
            if src is not None:
                links.new(src, mix.inputs['Color1'])

        # image -> invert -> mix: the invert lives in the chain so the
        # per-light toggle just flips its Fac
        invert = _owned(nodes, LM_GOBO_INVERT)
        if invert is None or invert.type != 'INVERT':
            invert = nodes.new('ShaderNodeInvert')
            _mark(invert, LM_GOBO_INVERT)
            invert.label = LM_GOBO_INVERT
            invert.location = (tex_image.location.x + 100,
                               tex_image.location.y - 100)
        links.new(tex_image.outputs['Color'], invert.inputs['Color'])
        links.new(invert.outputs['Color'], mix.inputs['Color2'])
    return {'FINISHED'}


def _gobo_apply_image(context, filepath):
    obj = context.active_object
    rv = _lm_apply_gobo(obj, filepath)
    if rv != {'FINISHED'}:
        return rv
    light = get_obj_light(obj)
    if light is None:
        return rv
    _gobo_sync(light)
    return rv


def _gobo_remove(context):
    obj = context.active_object
    light = _private_light(obj)
    if light is None or not light.use_nodes or light.node_tree is None:
        return {'FINISHED'}
    nodes = light.node_tree.nodes
    links = light.node_tree.links

    # Restore what fed the mix before removing it
    mix = _owned(nodes, LM_GOBO_MIX)
    src = None
    mix_color = None
    if mix is not None and mix.type == 'MIX_RGB':
        color1 = mix.inputs['Color1']
        if color1.is_linked:
            src = color1.links[0].from_socket
        else:
            mix_color = tuple(color1.default_value[:3])
        targets = [link.to_socket for link in mix.outputs['Color'].links]
        nodes.remove(mix)
        for target in targets:
            if src is not None:
                links.new(src, target)
            elif mix_color is not None:
                target.default_value = tuple(mix_color) + (1.0,)

    for node in list(nodes):
        if node.get("lm_role") in (LM_GOBO_IMAGE, LM_GOBO_MAPPING, LM_GOBO_TEXCOORD,
                         LM_GOBO_INVERT):
            nodes.remove(node)
    _gobo_cleanup_orphans(nodes)
    if light is not None:
        for attr, default in GOBO_PROP_DEFAULTS.items():
            try:
                setattr(light, attr, default)
            except Exception:
                pass
    return {'FINISHED'}


class LM_OT_gobo_pick_folder(bpy.types.Operator, ImportHelper):
    """Pick a folder containing gobo textures."""
    bl_idname = "light_manager.gobo_pick_folder"
    bl_label = "Pick Gobo Folder"
    bl_options = {'REGISTER'}

    filename_ext = ""
    use_filter_folder = True

    def execute(self, context):
        folder = os.path.dirname(self.filepath)
        context.scene.lm_gobo.gobo_folder = folder
        prefs = get_lm_prefs(context)
        if prefs is not None:
            prefs.gobo_folder = folder
        return {'FINISHED'}


class LM_OT_gobo_apply(bpy.types.Operator):
    """Project the selected gobo texture from the active light.
    Spots get a cone projection, areas a patterned plane; points are
    converted to spots (a gobo on an omni light does not exist)."""
    bl_idname = "light_manager.gobo_apply"
    bl_label = "Apply Gobo"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'LIGHT'

    def execute(self, context):
        gobo = context.scene.lm_gobo
        filepath = gobo.selected_gobo
        if not filepath or not os.path.isfile(filepath):
            self.report({'ERROR'}, "No valid gobo texture selected")
            return {'CANCELLED'}
        obj = context.active_object
        if obj.data.type == 'SUN':
            self.report({'ERROR'},
                        "Gobo needs a cone — a Sun light has no position")
            return {'CANCELLED'}
        rv = _gobo_apply_image(context, filepath)
        if rv == {'FINISHED'} and obj.data.type == 'POINT':
            obj.data.type = 'SPOT'
            self.report({'INFO'}, f"{obj.name}: Point converted to Spot for the gobo")
        if rv == {'CANCELLED'}:
            self.report({'WARNING'}, "Custom light shader kept. An Emission and Output are required")
        if rv == {'FINISHED'}:
            self.report({'INFO'},
                        "Gobo applied: " + os.path.basename(filepath))
        return rv


class LM_OT_gobo_remove(bpy.types.Operator):
    """Remove the gobo setup from the active light."""
    bl_idname = "light_manager.gobo_remove"
    bl_label = "Remove Gobo"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'LIGHT'

    def execute(self, context):
        return _gobo_remove(context)


class LM_PT_GoboPanel(bpy.types.Panel):
    bl_label = "Gobo"
    bl_idname = "LM_PT_gobo_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "LAMPOCHKA"
    bl_parent_id = "LM_PT_main_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        gobo = context.scene.lm_gobo

        row = layout.row(align=True)
        row.prop(gobo, "gobo_folder", text="")
        row.operator("light_manager.gobo_pick_folder", text="", icon='FILE_FOLDER')
        row.operator("light_manager.refresh_library", text="", icon="FILE_REFRESH").kind = "gobo"

        if not gobo.gobo_folder:
            layout.label(text="Pick a folder with gobo textures", icon='INFO')
            return
        if not _library_ready(layout, "gobo", gobo.gobo_folder):
            return
        if not _gobo_enum_cache:
            layout.label(text="No textures in folder", icon='INFO')
            return

        if context.engine != 'CYCLES':
            layout.label(text="Gobo works best in Cycles", icon='ERROR')

        obj = context.active_object
        light = get_obj_light(obj) if obj is not None else None
        if light is None or light.type == 'SUN':
            layout.label(text="Select a spot/area/point light for the gobo",
                         icon='INFO')
        elif light.type == 'POINT':
            layout.label(text="Point will be converted to Spot on Apply",
                         icon='INFO')
        elif light.type == 'AREA':
            layout.label(text="Area: planar gobo projection", icon='INFO')

        layout.template_icon_view(gobo, "selected_gobo", show_labels=True, scale=4)

        if gobo.selected_gobo:
            name = os.path.splitext(os.path.basename(gobo.selected_gobo))[0]
            layout.label(text=name, icon='TEXTURE')

        col = layout.column(align=True)
        col.operator("light_manager.gobo_apply", icon='TEXTURE')
        col.operator("light_manager.gobo_remove", text="Remove Gobo", icon='X')

        if light is not None and light.type != 'SUN':
            col = layout.column(align=True)
            col.label(text="Projection (per light):")
            col.prop(light, "lm_gobo_rot")
            row = col.row(align=True)
            row.prop(light, "lm_gobo_scale_x", text="Scale X")
            row.prop(light, "lm_gobo_scale_y", text="Scale Y")
            row = col.row(align=True)
            row.prop(light, "lm_gobo_offset_x", text="Offset X")
            row.prop(light, "lm_gobo_offset_y", text="Offset Y")
            col.prop(light, "lm_gobo_mix", text="Mix", slider=True)
            row = col.row(align=True)
            row.prop(light, "lm_gobo_invert", text="Invert", toggle=True)
            row.prop(light, "lm_gobo_flipx", text="Flip X", toggle=True)
        col.separator()
        col.prop(gobo, "rotation")
        col.prop(gobo, "scale")


# ---------------------------------------------------------------------------
#  Light setup presets — packages of .blend files installed from zip archives.
#  A setup is a named collection inside a package .blend; applying it appends
#  the collection, so empty hierarchies, node trees and world transforms
#  arrive 1:1 (the JSON engine they replace lost all three).
# ---------------------------------------------------------------------------

LM_PRESET_PROP = 'lm_preset'
PRESET_COLLECTION_NAME = "Presets"
PRESET_BLEND_EXT = '.blend'


def _preset_collection(context):
    """Only control the private rig of this scene, never infer ownership by name."""
    scene = context.scene
    coll = scene.lm_presets.rig
    if coll is None:
        return None
    token = coll.get("lm_rig_id")
    if (not token or coll.library or coll.users > 2 or len(coll.children)
            or scene.collection.children.get(coll.name) != coll):
        return None
    seen = set()
    for ob in coll.objects:
        key = ob.get("lm_member_id")
        if not key or key in seen:
            return None
        seen.add(key)
        if (ob.get(LM_PRESET_PROP) != token or ob.library
                or len(ob.users_collection) != 1
                or (ob.type == 'LIGHT' and ob.data.users > 1)):
            return None
    return coll


_DEPENDENCIES = ("lights", "meshes", "curves", "materials", "node_groups",
                 "textures", "images")


def _dependency_snapshot():
    """Short-lived identity sets used only around a synchronous append."""
    return {key: set(getattr(bpy.data, key)) for key in _DEPENDENCIES}


def _record_dependencies(coll, before):
    records = []
    for key in _DEPENDENCIES:
        for block in getattr(bpy.data, key):
            if block in before[key] or block.library or block.use_fake_user:
                continue
            block["lm_import_owner"] = coll["lm_rig_id"]
            records.append((key, block.name))
    coll["lm_imports"] = json.dumps(records)


def _discard_rig(scene, coll):
    """Remove only unreferenced data created by this import."""
    token = coll.get("lm_rig_id")
    try:
        records = json.loads(coll.get("lm_imports", "[]"))
    except (ValueError, TypeError):
        records = []
    objects = list(coll.objects)
    if any(ob.get("lm_solo_active") for ob in objects):
        _restore_solo([ob for ob in scene.objects if ob.type == 'LIGHT'])
    if scene.collection.children.get(coll.name) == coll:
        scene.collection.children.unlink(coll)
    bpy.data.collections.remove(coll)
    while objects:
        unused = [ob for ob in objects if not ob.users]
        if not unused:
            break
        for ob in unused:
            objects.remove(ob)
            bpy.data.objects.remove(ob, do_unlink=True)
    for record in records if isinstance(records, list) else ():
        if not isinstance(record, list) or len(record) != 2:
            continue
        key, name = record
        if key not in _DEPENDENCIES or not isinstance(name, str):
            continue
        pool = getattr(bpy.data, key)
        block = pool.get(name)
        if (block is not None and not block.library and not block.users
                and token and block.get("lm_import_owner") == token):
            pool.remove(block, do_unlink=True)


_presets_pcoll = None            # preview collection (module lifetime)
_presets_enum_cache = []         # enum items, must outlive the callback
_presets_cache_folder = None     # folder the catalog was built for
_presets_catalog = []            # [{"blend": path, "collection": name}, ...]


def _safe_filename(name):
    """Strip filesystem-hostile characters from a setup/package name."""
    cleaned = re.sub(r'[\\/:*?"<>|]', "_", name).strip()
    return cleaned or "setup"


def _blend_collection_names(filepath):
    """Names of all collections in a .blend — catalog-level scan that
    loads no datablocks, safe to run from the enum callback."""
    try:
        with bpy.data.libraries.load(filepath, link=False) as (data_from, _):
            return [n for n in data_from.collections if not n.startswith('.')]
    except Exception:
        return []


@lru_cache(maxsize=1024)
def _indexed_names(path, size, modified):
    """Cache strings only. File metadata participates in the key."""
    return tuple(_blend_collection_names(path))


def _signature(path):
    try:
        stat = os.stat(path)
        return stat.st_size, stat.st_mtime_ns
    except OSError:
        return None


def _catalog_steps(folder, catalog, watch):
    for root, dirs, files in os.walk(folder):
        watch[root] = _signature(root)
        dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
        yield
        for fn in sorted(files):
            if not fn.lower().endswith(PRESET_BLEND_EXT):
                continue
            path = os.path.join(root, fn)
            stamp = _signature(path)
            if stamp is not None:
                watch[path] = stamp
                for name in _indexed_names(path, *stamp):
                    catalog.append({"blend": path, "collection": name})
            yield


def _scan_presets_catalog(folder):
    """Blocking variant for package validation and background scripts."""
    catalog = []
    for _ in _catalog_steps(folder, catalog, {}):
        pass
    return catalog

def _preset_thumbnail(blend_folder, coll_name, paths=None):
    """Optional preview: <blend_folder>/thumbs|thumbnails/<name>.png|jpg.
    Names with spaces or underscores match either way (PLS uses spaces)."""
    paths = {} if paths is None else paths
    for sub in ("thumbs", "thumbnails"):
        files = _thumbs(os.path.join(blend_folder, sub), paths)
        for variant in (coll_name, coll_name.replace(" ", "_")):
            for ext in ('.png', '.jpg', '.jpeg'):
                candidate = files.get(os.path.normcase(variant + ext))
                if candidate:
                    return candidate
    return None


def _selected_setup(presets):
    """Catalog entry behind the current enum selection, or None."""
    if not _presets_catalog or not presets.selected_preset:
        return None
    try:
        idx = int(presets.selected_preset)
    except (TypeError, ValueError):
        return None
    if idx < 0 or idx >= len(_presets_catalog):
        return None
    entry = _presets_catalog[idx]

    return entry


def _load_collection_from_blend(filepath, coll_name):
    """Append one collection from a .blend; returns the loaded collection
    or None. Loaded objects stay unlinked in bpy.data — the caller decides
    where to link them."""
    try:
        with bpy.data.libraries.load(filepath, link=False) as (data_from, data_to):
            if coll_name not in data_from.collections:
                return None
            data_to.collections = [coll_name]
    except Exception:
        return None
    real_names = list(data_to.collections)
    if not real_names:
        return None
    real = real_names[0]
    if not isinstance(real, str):
        return real    # some Blender versions hand back the datablock itself
    return bpy.data.collections.get(real)


def _remove_collection_tree(coll):
    """Release appended containers only when no other owner needs them."""
    if coll.library or coll.users:
        return
    children = list(coll.children)
    bpy.data.collections.remove(coll, do_unlink=True)
    for child in children:
        _remove_collection_tree(child)


def _descendants(ob):
    """All children of an object, recursively (no .children_recursive
    back-compat concerns)."""
    out = []
    stack = list(ob.children)
    while stack:
        cur = stack.pop()
        out.append(cur)
        stack.extend(cur.children)
    return out


def _missing_preset_images(objects):
    """Filepaths of unpacked image textures the appended setup references
    but that can't be found on disk (e.g. a package installed without its
    textures/ folder)."""
    missing, seen_mats = [], set()
    for ob in objects:
        for slot in ob.material_slots:
            mat = slot.material
            if (mat is None or mat.node_tree is None
                    or mat.name in seen_mats):
                continue
            seen_mats.add(mat.name)
            for node in mat.node_tree.nodes:
                if node.type != 'TEX_IMAGE' or node.image is None:
                    continue
                img = node.image
                if (img.source == 'FILE' and img.packed_file is None
                        and not os.path.isfile(bpy.path.abspath(img.filepath))):
                    missing.append(os.path.basename(img.filepath))
    return sorted(set(missing))


def _extract_package(zip_path, dest):
    """Zip-slip-safe extraction of a preset package; flattens the PLS
    library/ layout (library/*.blend -> *.blend, library/thumbs -> thumbs)."""
    with zipfile.ZipFile(zip_path) as zf:
        dest_real = os.path.realpath(dest)
        for member in zf.namelist():
            target = os.path.realpath(os.path.join(dest, member))
            if target != dest_real and not target.startswith(dest_real + os.sep):
                raise ValueError("unsafe zip entry: " + member)
        zf.extractall(dest)
    lib = os.path.join(dest, "library")
    if os.path.isdir(lib):
        for entry in os.listdir(lib):
            src_entry = os.path.join(lib, entry)
            dst_entry = os.path.join(dest, entry)
            if os.path.exists(dst_entry):
                raise ValueError("Duplicate package entry: " + entry)
            shutil.move(src_entry, dst_entry)
        os.rmdir(lib)


def preset_enum_items(self, context):
    return _browser("presets", self.preset_folder)


# All Blender data access stays on the main thread. Only paths, file
# signatures, enum strings and icon numbers survive a timer iteration.
_BROWSERS = {
    "hdri": ("lm_hdri", "hdri_folder"),
    "ies": ("lm_ies", "ies_folder"),
    "gobo": ("lm_gobo", "gobo_folder"),
    "presets": ("lm_presets", "preset_folder"),
}
_jobs = {}
_snapshots = {}
_pending_watch = {}
_package_listing = {}
_next_watch = 0.0


def _interactive():
    return not getattr(bpy.app, "background", True)


def _reset_browsers():
    global _presets_catalog
    _jobs.clear()
    _pending_watch.clear()
    _snapshots.clear()
    _package_listing.clear()
    _presets_catalog = []
    for kind in _BROWSERS:
        globals()["_" + kind + "_cache_folder"] = None
        globals()["_" + kind + "_enum_cache"].clear()


def _thumbs(directory, paths):
    if directory not in paths:
        try:
            paths[directory] = {os.path.normcase(name): os.path.join(directory, name)
                                for name in os.listdir(directory)}
        except OSError:
            paths[directory] = {}
    return paths[directory]


def _library_steps(kind, folder, pcoll, state):
    global _presets_catalog
    items, catalog, files = [], [], []
    watch, thumbs, used = {}, {}, set()
    stamp = _signature(folder) if folder else None
    state["exists"] = bool(stamp and os.path.isdir(folder))
    if folder:
        watch[folder] = stamp
    if state["exists"] and pcoll is not None:
        if kind == "presets":
            yield from _catalog_steps(folder, catalog, watch)
        elif kind == "hdri":
            for directory, dirs, names in os.walk(folder):
                watch[directory] = _signature(directory)
                dirs.sort()
                files.extend(os.path.join(directory, n) for n in sorted(names)
                             if n.lower().endswith(HDRI_EXTENSIONS))
                yield
        else:
            extensions = IES_EXTENSIONS if kind == "ies" else GOBO_EXTENSIONS
            try:
                files = [os.path.join(folder, n) for n in sorted(os.listdir(folder))
                         if n.lower().endswith(extensions)]
            except OSError:
                files = []
            if kind == "ies":
                directory = os.path.join(folder, "thumbnails")
                watch[directory] = _signature(directory)
            yield

    counts = {}
    for entry in catalog:
        key = entry["collection"].lower()
        counts[key] = counts.get(key, 0) + 1

    # RNA stores the integer, not the identifier. Keep the integer attached
    # to the same asset when files are added ahead of it in sorted order.
    previous = state.get("ids", {})
    ids = {}
    serial = state.get("serial", 0)
    for idx, entry in enumerate(catalog if kind == "presets" else files):
        if kind == "presets":
            path, label = entry["blend"], entry["collection"]
            identity = (path, label)
            preview = _preset_thumbnail(os.path.dirname(path), label, thumbs)
            identifier, icon = str(idx), 'FILE'
            if counts[label.lower()] > 1:
                label += " [" + os.path.splitext(os.path.basename(path))[0] + "]"
        else:
            identifier = identity = path = entry
            label = os.path.splitext(os.path.relpath(path, folder))[0]
            if kind == "ies":
                preview, icon = _ies_thumbnail(folder, label, thumbs), 'LIGHT'
            else:
                preview, icon = path, (0 if kind == "hdri" else 'TEXTURE')
        if preview:
            sig = _signature(preview)
            if sig and (kind != "hdri" or sig[0] <= HDRI_PREVIEW_LIMIT):
                key = (preview, sig)
                used.add(key)
                icons = state["icons"]
                if key not in icons:
                    try:
                        handle = repr(key)
                        icons[key] = (handle, pcoll.load(handle, preview, 'IMAGE').icon_id)
                    except (AttributeError, KeyError, OSError, RuntimeError, ValueError):
                        pass
                if key in icons:
                    icon = icons[key][1]
        number = previous.get(identity)
        if number is None:
            number = serial
            serial += 1
        ids[identity] = number
        items.append((identifier, label, path, icon, number))
        yield

    for key in state["icons"].keys() - used:
        handle, _ = state["icons"].pop(key)
        if hasattr(pcoll, "__delitem__") and handle in pcoll:
            del pcoll[handle]
    if kind == "presets":
        _presets_catalog = catalog
    state.update(ids=ids, serial=serial, watch=watch, ready=True)
    state["items"][:] = items


def _browser(kind, folder):
    prefix = "_" + kind
    items = globals()[prefix + "_enum_cache"]
    pcoll = globals()[prefix + "_pcoll"]
    state = _snapshots.get(kind)
    if not state or state["folder"] != folder or state["pcoll"] is not pcoll:
        _jobs.pop(kind, None)
        _pending_watch.pop(kind, None)
        if pcoll is not None:
            pcoll.clear()
        items.clear()
        state = _snapshots[kind] = dict(folder=folder, pcoll=pcoll, items=items,
                                       icons={}, ready=False, watch={})
    state["requested"] = time.monotonic()
    if globals()[prefix + "_cache_folder"] != folder:
        state["ready"] = False
        globals()[prefix + "_cache_folder"] = folder
    if not state["ready"] and kind not in _jobs:
        steps = _library_steps(kind, folder, pcoll, state)
        if _interactive():
            _jobs[kind] = steps
        else:
            for _ in steps:
                pass
    return items


def _refresh(kind):
    _jobs.pop(kind, None)
    _pending_watch.pop(kind, None)
    globals()["_" + kind + "_cache_folder"] = None
    if kind == "presets":
        _package_listing.clear()


def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


def _step_jobs():
    deadline = time.perf_counter() + 0.005
    changed = False
    while _jobs and time.perf_counter() < deadline:
        for kind in list(_jobs):
            try:
                next(_jobs[kind])
            except StopIteration:
                _jobs.pop(kind, None)
                changed = True
            except Exception as exc:
                print("[LAMPOCHKA] Library scan failed:", kind, exc)
                _jobs.pop(kind, None)
                _snapshots[kind]["ready"] = True
                changed = True
            if time.perf_counter() >= deadline:
                break
    if changed:
        _redraw()


def _watch(now):
    global _next_watch
    if now >= _next_watch:
        _next_watch = now + 3.0
        for kind, state in _snapshots.items():
            if kind not in _jobs and now - state["requested"] <= 60:
                _pending_watch.setdefault(kind, iter(state["watch"].items()))
    deadline = time.perf_counter() + 0.002
    for kind in list(_pending_watch):
        for path, old in _pending_watch[kind]:
            if _signature(path) != old:
                folder = _snapshots[kind]["folder"]
                _refresh(kind)
                _browser(kind, folder)
                break
            if time.perf_counter() >= deadline:
                return
        else:
            _pending_watch.pop(kind, None)


def _maintain():
    global _scene_key, _next_verify, _light_stamp
    try:
        scene = getattr(bpy.context, "scene", None)
        if scene is None or not hasattr(scene, "lm_settings"):
            return 0.5
        now = time.monotonic()
        if _scene_key != scene.as_pointer():
            _scene_key = scene.as_pointer()
            _resolve_scene_folders()
            _next_verify = 0
        if now >= _next_verify:
            _next_verify = now + 3.0
            _light_stamp = None
            sync_handler(scene)
        if not bpy.app.is_job_running("RENDER"):
            _watch(now)
            _step_jobs()
    except Exception as exc:
        print("[LAMPOCHKA] Library maintenance:", exc)
    return 0.02 if _jobs or _pending_watch else 0.35


class LM_OT_refresh_library(bpy.types.Operator):
    """Refresh this library and keep the selected asset when possible"""
    bl_idname = "light_manager.refresh_library"
    bl_label = "Refresh Library"
    kind: EnumProperty(items=[(key, key.upper(), "") for key in _BROWSERS])

    def execute(self, context):
        group, prop = _BROWSERS[self.kind]
        if self.kind == "presets":
            _indexed_names.cache_clear()
        _refresh(self.kind)
        _browser(self.kind, getattr(getattr(context.scene, group), prop))
        return {'FINISHED'}


def _library_ready(layout, kind, folder):
    _browser(kind, folder)
    if kind in _jobs:
        layout.label(text="Scanning library…", icon='TIME')
        return False
    if not _snapshots[kind]["exists"]:
        layout.label(text="Folder not found: " + _folder_label(folder), icon='ERROR')
        return False
    return True


def _favorite_key(entry):
    """Stable favorite id: '<blend file name>::<collection name>' —
    survives moving the presets folder to another disk."""
    blend = os.path.splitext(os.path.basename(entry["blend"]))[0]
    return "%s::%s" % (blend, entry["collection"])


def _preset_favorites(context):
    prefs = get_lm_prefs(context)
    coll = getattr(prefs, "favorites", None) if prefs else None
    return {e.name for e in coll} if coll else set()


def _toggle_favorite(context, entry):
    """Add/remove the setup in favorites; returns the new state or None
    when preferences are unavailable."""
    prefs = get_lm_prefs(context)
    if prefs is None or not hasattr(prefs, "favorites"):
        return None
    key = _favorite_key(entry)
    coll = prefs.favorites
    idx = coll.find(key)
    if idx >= 0:
        coll.remove(idx)
        return False
    slot = coll.add()
    slot.name = key
    return True


def _visible_preset_items(context):
    """Enum cache entries the carousel should show: everything, or only
    favorites when the favorites toggle is on."""
    presets = context.scene.lm_presets
    cache = _presets_enum_cache
    if not getattr(presets, "show_favorites", False):
        return cache
    favs = _preset_favorites(context)
    return [it for it in cache
            if _favorite_key(_presets_catalog[int(it[0])]) in favs]


def _preset_cycle(context, step):
    """Move the preset selection by step setups among the visible ones
    (update applies it)."""
    visible = _visible_preset_items(context)
    if not visible:
        return {'CANCELLED'}
    presets = context.scene.lm_presets
    ids = [it[0] for it in visible]
    try:
        pos = ids.index(presets.selected_preset)
    except ValueError:
        # Unknown selection: next starts from the first, prev from the last
        presets.selected_preset = ids[0] if step > 0 else ids[-1]
        return {'FINISHED'}
    presets.selected_preset = ids[(pos + step) % len(ids)]
    return {'FINISHED'}


def _print_report(level, message):
    """Report shim for calls outside an operator (enum update callback)."""
    print("[LAMPOCHKA]", level, message)


def _apply_setup_collection(context, report):
    """Append the currently selected setup into the Presets collection.
    report: callable(level, message) — operator self.report or a print shim.
    Returns True on success."""
    presets = context.scene.lm_presets
    setup = _selected_setup(presets)
    if setup is None:
        report({'ERROR'}, "No valid setup selected")
        return False
    previous = _preset_collection(context)
    if presets.rig is not None and previous is None:
        report({'ERROR'}, "Preset is shared or modified. Keep it and detach before replacing")
        return False

    before = _dependency_snapshot()
    setup_coll = _load_collection_from_blend(
        setup["blend"], setup["collection"])
    if setup_coll is None:
        report({'ERROR'},
               "Could not load '%s' from %s"
               % (setup["collection"], os.path.basename(setup["blend"])))
        return False

    applied = list(setup_coll.all_objects)
    if not applied or setup_coll.library or any(
            ob.library or (ob.type == 'LIGHT' and ob.data.library) for ob in applied):
        report({'ERROR'}, "Empty or linked setup. Previous lights kept")
        return False
    coll = bpy.data.collections.new(PRESET_COLLECTION_NAME)
    token = uuid.uuid4().hex
    coll["lm_rig_id"] = token
    try:
        for ob in applied:
            coll.objects.link(ob)
            ob[LM_PRESET_PROP] = token
            ob["lm_member_id"] = uuid.uuid4().hex
            if ob.type == 'LIGHT' and ob.data.users > 1:
                ob.data = ob.data.copy()
        _record_dependencies(coll, before)
        _remove_collection_tree(setup_coll)
        context.scene.collection.children.link(coll)
        presets.rig = coll
        context.view_layer.update()

        # Place the setup on the active object's pivot: shift every root of the
        # appended hierarchy (the parent empty first) so the rig aims at what
        # the user is lighting. No active object — keep authored coordinates.
        active = getattr(context, "active_object", None)
        if active is not None:
            roots = [ob for ob in applied if ob.parent is None]
            if roots:
                delta = (active.matrix_world.translation
                         - roots[0].matrix_world.translation)
                for ob in roots:
                    ob.location = ob.location + delta
                context.view_layer.update()

        # Authored orientation + the current rotation slider angle. Appended
        # roots start clean, so the slider angle is the full rotation.
        if presets.preset_rotation_z:
            _apply_preset_rotation(context, presets.preset_rotation_z)

        # Master intensity: remember authored energies, apply the current
        # factor. A base already stored on the data (from an earlier save or a
        # LAMPOCHKA-authored package) wins — repeated applies never compound.
        factor = presets.preset_intensity
        for ob in applied:
            if ob.type == 'LIGHT':
                data = ob.data
                base = data.get("lm_base_energy")
                if base is None:
                    base = data.energy
                data["lm_base_energy"] = base
                data.energy = base * factor

        missing = _missing_preset_images(applied)
    except Exception as exc:
        presets.rig = previous
        _discard_rig(context.scene, coll)
        report({'ERROR'}, "Setup failed, previous lights kept: %s" % exc)
        return False
    if previous is not None:
        _discard_rig(context.scene, previous)
        coll.name = PRESET_COLLECTION_NAME
    if missing:
        report({'WARNING'},
               "Applied '%s' (%d objects); missing images: %s"
               % (setup["collection"], len(applied),
                  ", ".join(missing[:4])
                  + ("…" if len(missing) > 4 else "")))
    else:
        report({'INFO'},
               "Applied '%s' (%d objects)"
               % (setup["collection"], len(applied)))
    presets.last_setup = presets.selected_preset
    presets.load_error = ""
    return True


def update_preset_selected(self, context):
    """Enum update: switching presets applies them immediately — the
    carousel browses by lighting the scene, no separate Apply click."""
    if getattr(self, "restoring", False):
        return

    def report(level, message):
        _print_report(level, message)
        if 'ERROR' in level:
            self.load_error = message

    try:
        if _apply_setup_collection(context, report) or self is None:
            return
    except Exception as exc:
        report({'ERROR'}, str(exc))
    if self.last_setup and any(it[0] == self.last_setup for it in _presets_enum_cache):
        self.restoring = True
        try:
            self.selected_preset = self.last_setup
        finally:
            self.restoring = False


def update_preset_intensity(self, context):
    """Master intensity: scale every applied preset light relative to its
    stored base energy (no compounding on repeated updates)."""
    coll = _preset_collection(context)
    if coll is None:
        return
    factor = self.preset_intensity
    for ob in coll.objects:
        if ob.type != 'LIGHT':
            continue
        data = ob.data
        if data is None:
            continue
        base = data.get("lm_base_energy")
        if base is None:
            base = data.energy
        data["lm_base_energy"] = base
        data.energy = base * factor


def _apply_preset_rotation(context, angle):
    """Rotate the applied preset's root objects (the parent empty first)
    to the given Z angle. The angle already applied to the roots (stored
    on them as an ID prop) is subtracted, so repeated applies and slider
    moves never compound."""
    coll = _preset_collection(context)
    if coll is None:
        return
    roots = [ob for ob in coll.objects
             if getattr(ob, "parent", None) is None]
    if not roots:
        return
    try:
        old = float(roots[0].get("lm_rot_z", 0.0))
    except Exception:
        old = 0.0
    delta = float(angle) - old
    if abs(delta) < 1e-9:
        return
    context.view_layer.update()
    pivot = roots[0].matrix_world.translation.copy()
    rot = (Matrix.Translation(pivot) @ Matrix.Rotation(delta, 4, 'Z')
           @ Matrix.Translation(-pivot))
    for ob in roots:
        ob.matrix_world = rot @ ob.matrix_world
        ob["lm_rot_z"] = float(angle)
    context.view_layer.update()


def update_preset_rotation(self, context):
    """Rotation slider: spin the applied preset's parent empty around
    world Z to the new angle."""
    try:
        _apply_preset_rotation(context, self.preset_rotation_z)
    except Exception:
        pass


class LM_PresetSettings(PropertyGroup):
    restoring: BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    last_setup: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    load_error: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    rig: PointerProperty(type=bpy.types.Collection, options={'HIDDEN'})
    preset_folder: StringProperty(
        name="Presets Folder",
        subtype='DIR_PATH',
        update=_on_scene_preset_folder,
        description="Folder containing light setup packages "
                    "(.blend files, installed from zip)",
    )
    selected_preset: EnumProperty(
        name="Setup",
        items=preset_enum_items,
        update=update_preset_selected,
        description="Light setups found in the installed packages "
                    "(switching applies immediately)",
    )
    # Master intensity: scale the applied preset's lights against their
    # authored energies; survives save/load via the base stored on the data
    preset_intensity: FloatProperty(
        name="Intensity",
        description="Master intensity multiplier for the applied preset "
                    "(1.0 = authored values)",
        default=1.0, min=0.0, max=10.0, soft_max=4.0,
        update=update_preset_intensity,
    )
    preset_rotation_z: FloatProperty(
        name="Pivot Rotation Z",
        description="Rotate the applied preset around its parent empty "
                    "(world Z axis)",
        default=0.0, subtype='ANGLE',
        update=update_preset_rotation,
    )
    show_favorites: BoolProperty(
        name="Favorites Only",
        default=False,
        description="Show only favorite setups in the carousel",
    )
    preset_name: StringProperty(
        name="Name",
        description="Name of the setup to save (meaningful names only: "
                    "Key, Rim, Fill — not Point.001)",
    )


class LM_OT_preset_pick_folder(bpy.types.Operator, ImportHelper):
    """Pick a folder containing light setup packages."""
    bl_idname = "light_manager.preset_pick_folder"
    bl_label = "Pick Presets Folder"
    bl_options = {'REGISTER'}

    filename_ext = ""
    use_filter_folder = True

    def execute(self, context):
        folder = os.path.dirname(self.filepath)
        context.scene.lm_presets.preset_folder = folder
        prefs = get_lm_prefs(context)
        if prefs is not None:
            prefs.presets_folder = folder
        return {'FINISHED'}


class LM_OT_preset_save(bpy.types.Operator):
    """Save the scene's lights (with their parent empties) as a .blend
    setup in the presets folder."""
    bl_idname = "light_manager.preset_save"
    bl_label = "Save Setup"
    bl_options = {'REGISTER'}

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        props = context.scene.lm_presets
        self.layout.label(text="Save all scene lights and their rig hierarchies")
        self.layout.label(text="Children of parent empties may include geometry", icon='INFO')
        self.layout.label(text=props.preset_folder)
        self.layout.prop(props, "preset_name")
    @classmethod
    def poll(cls, context):
        return bool(context.scene.lm_settings.lights_slots)

    def execute(self, context):
        presets = context.scene.lm_presets
        name = (presets.preset_name or "").strip()
        if not name:
            self.report({'ERROR'}, "Give the setup a name first")
            return {'CANCELLED'}
        folder = presets.preset_folder
        if not folder or not os.path.isdir(folder):
            self.report({'ERROR'}, "Pick a preset folder first")
            return {'CANCELLED'}

        lights = [ob for ob in context.scene.objects if ob.type == 'LIGHT']
        if not lights:
            self.report({'ERROR'}, "No lights to save")
            return {'CANCELLED'}

        # lights + everything that holds them: parent chains, and the
        # full subtrees of any parent empties (user-built light rigs)
        keep = set(lights)
        for ob in lights:
            parent = ob.parent
            while parent is not None and parent not in keep:
                keep.add(parent)
                parent = parent.parent
        for ob in list(keep):
            if ob.type == 'EMPTY':
                keep.update(_descendants(ob))

        safe = _safe_filename(name)
        filepath = os.path.join(folder, safe + PRESET_BLEND_EXT)
        if (os.path.lexists(filepath) or
                (bpy.data.filepath and os.path.normcase(os.path.realpath(filepath)) ==
                 os.path.normcase(os.path.realpath(bpy.data.filepath)))):
            self.report({'ERROR'}, "File already exists. Choose a new setup name")
            return {'CANCELLED'}
        save_coll = bpy.data.collections.new(safe)
        try:
            # every kept object goes into the collection: children of a
            # parent empty are NOT dependencies of the parent, so only
            # collection membership guarantees they are written
            for ob in keep:
                save_coll.objects.link(ob)
            with tempfile.TemporaryDirectory(dir=folder, prefix=".lm-save-") as tmp:
                staged = os.path.join(tmp, "setup.blend")
                bpy.data.libraries.write(staged, {save_coll}, compress=True)
                # Atomic, no replacement even if another process won the race.
                if os.name == 'nt':
                    os.rename(staged, filepath)
                else:
                    os.link(staged, filepath)
        except Exception as ex:
            self.report({'ERROR'}, "Save failed: %s" % ex)
            return {'CANCELLED'}
        finally:
            try:
                bpy.data.collections.remove(save_coll)
            except Exception:
                pass
        presets.preset_name = ""
        _refresh("presets")
        self.report({'INFO'}, "Saved: " + os.path.basename(filepath))
        return {'FINISHED'}

class LM_OT_detach_preset(bpy.types.Operator):
    """Keep the current objects and release them from preset management"""
    bl_idname = "light_manager.detach_preset"
    bl_label = "Keep Lights and Detach"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        presets = context.scene.lm_presets
        presets.rig = None
        presets.last_setup = ""
        presets.load_error = ""
        return {'FINISHED'}
class LM_OT_clear_lights(bpy.types.Operator):
    """Remove the Presets collection with everything it holds."""
    bl_idname = "light_manager.clear_lights"
    bl_label = "Clear Lights"
    bl_description = "Remove all lights that came from a LAMPOCHKA preset"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        coll = _preset_collection(context)
        return coll is not None and len(coll.objects) > 0

    def execute(self, context):
        coll = _preset_collection(context)
        if coll is None or not len(coll.objects):
            self.report({'WARNING'}, "No lights from a LAMPOCHKA preset")
            return {'CANCELLED'}
        count = len(coll.objects)
        context.scene.lm_presets.rig = None
        context.scene.lm_presets.last_setup = ""
        _discard_rig(context.scene, coll)
        self.report({'INFO'}, f"Removed {count} preset object(s)")
        return {'FINISHED'}


class LM_OT_preset_install_zip(bpy.types.Operator, ImportHelper):
    """Install light setup package(s) from .zip archives. PLS-compatible
    layout (library/*.blend + library/thumbs) is flattened automatically."""
    bl_idname = "light_manager.preset_install_zip"
    bl_label = "Install from Zip"
    bl_options = {'REGISTER'}

    filename_ext = ".zip"
    filter_glob: StringProperty(
        default="*.zip",
        options={'HIDDEN'},
    )
    directory: StringProperty(subtype='DIR_PATH')
    files: CollectionProperty(type=bpy.types.OperatorFileListElement)

    @classmethod
    def poll(cls, context):
        folder = context.scene.lm_presets.preset_folder
        return bool(folder) and os.path.isdir(folder)

    def execute(self, context):
        base = context.scene.lm_presets.preset_folder
        installed, skipped = [], []
        for item in self.files:
            src = os.path.join(self.directory, item.name)
            if not item.name.lower().endswith('.zip') or not os.path.isfile(src):
                skipped.append(item.name)
                continue
            pack_name = _safe_filename(os.path.splitext(item.name)[0])
            try:
                _install_package(src, base, pack_name)
            except Exception as ex:
                skipped.append("%s (%s)" % (item.name, ex))
                continue
            installed.append(pack_name)

        _refresh("presets")

        if installed:
            msg = "Installed: " + ", ".join(installed)
            if skipped:
                msg += "; skipped: " + ", ".join(skipped)
                self.report({'WARNING'}, msg)
            else:
                self.report({'INFO'}, msg)
            return {'FINISHED'}
        self.report({'ERROR'}, "Nothing installed"
                    + (": " + ", ".join(skipped) if skipped else ""))
        return {'CANCELLED'}


def _live_preset_base(context):
    """Folder the package managers operate on: live scene folder if set,
    otherwise the preferences default."""
    presets = getattr(context.scene, "lm_presets", None)
    folder = presets.preset_folder if presets else ""
    if not folder or not os.path.isdir(folder):
        prefs = get_lm_prefs(context)
        folder = getattr(prefs, "presets_folder", "") if prefs else ""
    return folder if folder and os.path.isdir(folder) else ""


_PACKAGE_MARKER = ".lampochka-package-v1"


def _managed(folder, name):
    if (not folder or not name or name.startswith(".") or name != _safe_filename(name)
            or name.endswith(".") or os.path.basename(name) != name):
        return False
    path = os.path.join(folder, name)
    marker = os.path.join(path, _PACKAGE_MARKER)
    if os.path.realpath(path) != os.path.join(os.path.realpath(folder), name):
        return False
    try:
        if os.path.islink(marker):
            return False
        with open(marker, encoding="utf-8") as fh:
            return fh.read(512) == "LAMPOCHKA/1 " + name
    except (OSError, UnicodeError):
        return False


def _archive_package(folder, name):
    if not _managed(folder, name):
        raise ValueError("Not a managed package")
    backup = os.path.join(folder, ".lm-recovery-" + uuid.uuid4().hex)
    os.rename(os.path.join(folder, name), backup)
    return backup


def _install_package(src, base, name):
    if (not name or name.startswith(".") or name.endswith(".")
            or name != _safe_filename(name) or not os.path.isdir(base)):
        raise ValueError("Invalid package name or folder")
    dest = os.path.join(base, name)
    if os.path.lexists(dest) and not _managed(base, name):
        raise ValueError("Existing unmanaged folder kept")
    with tempfile.TemporaryDirectory(dir=base, prefix=".lm-install-") as tmp:
        stage = os.path.join(tmp, "payload")
        _extract_package(src, stage)
        if not _scan_presets_catalog(stage):
            raise ValueError("No readable setup collections")
        with open(os.path.join(stage, _PACKAGE_MARKER), "x", encoding="utf-8") as fh:
            fh.write("LAMPOCHKA/1 " + name)
        backup = _archive_package(base, name) if os.path.lexists(dest) else None
        try:
            os.rename(stage, dest)
        except OSError:
            if backup:
                os.rename(backup, dest)
            raise


def _installed_packages(folder):
    """Only installations explicitly marked by this package manager."""
    packages = []
    try:
        entries = sorted(os.listdir(folder))
    except OSError:
        return packages
    for name in entries:
        path = os.path.join(folder, name)
        if not _managed(folder, name):
            continue
        try:
            count = sum(1 for f in os.listdir(path)
                        if f.lower().endswith(PRESET_BLEND_EXT))
        except OSError:
            count = 0
        packages.append((name, count))
    return packages

def _package_rows(folder):
    now = time.monotonic()
    cached = _package_listing.get(folder)
    if cached is None or now - cached[0] > 3.0:
        _package_listing.clear()
        _package_listing[folder] = (now, _installed_packages(folder))
    return _package_listing[folder][1]
def _invalidate_preset_cache():
    """Force the presets enum to rescan its folder."""
    _refresh("presets")


class LM_OT_preset_package_remove(bpy.types.Operator):
    """Move this managed package to a recovery folder on disk."""
    bl_idname = "light_manager.preset_package_remove"
    bl_label = "Remove Package"
    bl_options = {'REGISTER'}

    package: StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return bool(_live_preset_base(context))

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        base = _live_preset_base(context)
        name = self.package
        try:
            _archive_package(base, name)
        except (ValueError, OSError) as ex:
            self.report({'ERROR'}, "Remove failed: %s" % ex)
            return {'CANCELLED'}
        _invalidate_preset_cache()
        self.report({'INFO'}, "Removed package: " + name)
        return {'FINISHED'}


class LM_OT_preset_package_remove_all(bpy.types.Operator):
    """Move all managed packages to recovery folders on disk."""
    bl_idname = "light_manager.preset_package_remove_all"
    bl_label = "Remove All Packages"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return bool(_package_rows(_live_preset_base(context)))

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=450)

    def draw(self, context):
        folder = _live_preset_base(context)
        self.layout.label(text="Move managed packages to recovery folders?")
        self.layout.label(text=folder)
        for name, count in _installed_packages(folder):
            self.layout.label(text=f"{name} ({count})")
    def execute(self, context):
        base = _live_preset_base(context)
        removed = 0
        for name, _ in _installed_packages(base):
            try:
                _archive_package(base, name)
                removed += 1
            except (OSError, ValueError) as ex:
                self.report({'WARNING'}, "Could not remove %s: %s"
                            % (name, ex))
        if not removed:
            return {'CANCELLED'}
        _invalidate_preset_cache()
        self.report({'INFO'}, "Removed %d package(s)" % removed)
        return {'FINISHED'}


class LM_OT_preset_flip(bpy.types.Operator):
    """Mirror the applied preset rig across the root's X or Y axis."""
    bl_idname = "light_manager.preset_flip"
    bl_label = "Flip Preset"
    bl_options = {'REGISTER', 'UNDO'}

    direction: EnumProperty(
        name="Axis",
        items=[('X', "X", "Mirror across the X axis"),
               ('Y', "Y", "Mirror across the Y axis")],
        default='X',
    )

    @classmethod
    def poll(cls, context):
        coll = _preset_collection(context)
        return (coll is not None
                and any(getattr(ob, "parent", None) is None
                        for ob in coll.objects))

    def execute(self, context):
        coll = _preset_collection(context)
        roots = [ob for ob in coll.objects
                 if getattr(ob, "parent", None) is None]
        if not roots:
            self.report({'WARNING'}, "No applied preset to flip")
            return {'CANCELLED'}
        context.view_layer.update()
        pivot = roots[0].matrix_world.translation.copy()
        sx = -1.0 if self.direction == 'X' else 1.0
        sy = -1.0 if self.direction == 'Y' else 1.0
        mirror = (Matrix.Translation(pivot)
                  @ Matrix.Diagonal(Vector((sx, sy, 1.0, 1.0)))
                  @ Matrix.Translation(-pivot))
        for ob in roots:
            ob.matrix_world = mirror @ ob.matrix_world
        context.view_layer.update()
        # the stored rotation angle stays valid: a mirror maps Z angles to
        # their negation, keep the prop in sync with reality
        return {'FINISHED'}


class LM_OT_batch_toggle(bpy.types.Operator):
    """Add the light to / remove it from the batch group."""
    bl_idname = "light_manager.batch_toggle"
    bl_label = "Toggle Batch"
    bl_options = {'REGISTER', 'UNDO'}

    light_name: StringProperty()

    def execute(self, context):
        ob = bpy.data.objects.get(self.light_name)
        if ob is None or ob.type != 'LIGHT':
            return {'CANCELLED'}
        if ob.get("lm_batch"):
            try:
                del ob["lm_batch"]
            except KeyError:
                pass
            try:
                del ob.data["lm_batch_base"]
            except KeyError:
                pass
            return {'FINISHED'}
        data = _private_light(ob)
        ob["lm_batch"] = 1
        factor = context.scene.lm_settings.batch_power
        base = data.energy
        data["lm_batch_base"] = base
        ob.data.energy = base * factor
        return {'FINISHED'}


class LM_OT_batch_visibility(bpy.types.Operator):
    """Show / hide every light in the batch group."""
    bl_idname = "light_manager.batch_visibility"
    bl_label = "Batch Visibility"
    bl_options = {'REGISTER', 'UNDO'}

    visible: BoolProperty(default=True)

    @classmethod
    def poll(cls, context):
        return bool(_batch_lights(context))

    def execute(self, context):
        for ob in _batch_lights(context):
            ob.hide_viewport = not self.visible
        return {'FINISHED'}


class LM_OT_batch_clear(bpy.types.Operator):
    """Empty the batch group (keeps the current energies)."""
    bl_idname = "light_manager.batch_clear"
    bl_label = "Clear Batch"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return bool(_batch_lights(context))

    def execute(self, context):
        for ob in _batch_lights(context):
            for owner, key in ((ob, "lm_batch"), (ob.data, "lm_batch_base")):
                if owner.get(key) is not None:
                    del owner[key]

        context.scene.lm_settings.batch_power = 1.0
        return {'FINISHED'}


class LM_OT_preset_favorite(bpy.types.Operator):
    """Toggle the current setup as a favorite (heart icon)."""
    bl_idname = "light_manager.preset_favorite"
    bl_label = "Favorite"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return _selected_setup(context.scene.lm_presets) is not None

    def execute(self, context):
        setup = _selected_setup(context.scene.lm_presets)
        state = _toggle_favorite(context, setup)
        if state is None:
            self.report({'ERROR'}, "Preferences unavailable")
            return {'CANCELLED'}
        self.report({'INFO'},
                    ("Added to favorites: " if state else "Removed from favorites: ")
                    + setup["collection"])
        return {'FINISHED'}


class LM_OT_preset_apply(bpy.types.Operator):
    """Append the selected setup collection from its package .blend —
    hierarchies, node trees and transforms arrive exactly as authored."""
    bl_idname = "light_manager.preset_apply"
    bl_label = "Apply Preset"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        presets = context.scene.lm_presets
        return bool(presets.selected_preset)

    def execute(self, context):
        return ({'FINISHED'}
                if _apply_setup_collection(context, self.report)
                else {'CANCELLED'})


class LM_OT_preset_card(bpy.types.Operator):
    """Apply this light setup (the carousel's clickable card)."""
    bl_idname = "light_manager.preset_card"
    bl_label = "Apply Setup"
    bl_options = {'REGISTER', 'UNDO'}

    index: IntProperty(default=-1)

    def execute(self, context):
        if 0 <= self.index < len(_presets_catalog):
            # the enum update callback applies the setup
            context.scene.lm_presets.selected_preset = str(self.index)
        return {'FINISHED'}


class LM_OT_preset_prev(bpy.types.Operator):
    """Apply the previous light setup from the catalog."""
    bl_idname = "light_manager.preset_prev"
    bl_label = "Previous Setup"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return bool(_presets_catalog)

    def execute(self, context):
        return _preset_cycle(context, -1)


class LM_OT_preset_next(bpy.types.Operator):
    """Apply the next light setup from the catalog."""
    bl_idname = "light_manager.preset_next"
    bl_label = "Next Setup"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return bool(_presets_catalog)

    def execute(self, context):
        return _preset_cycle(context, 1)


class LM_PT_PresetsPanel(bpy.types.Panel):
    bl_label = "Presets"
    bl_idname = "LM_PT_presets_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "LAMPOCHKA"
    bl_parent_id = "LM_PT_main_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        presets = context.scene.lm_presets
        if presets.load_error:
            layout.label(text=presets.load_error, icon='ERROR')
        if presets.rig is not None:
            layout.operator("light_manager.detach_preset", icon='UNLINKED')
        row = layout.row(align=True)
        row.prop(presets, "preset_folder", text="")
        row.operator("light_manager.preset_pick_folder", text="",
                     icon='FILE_FOLDER')
        row.operator("light_manager.refresh_library", text="", icon="FILE_REFRESH").kind = "presets"
        row.prop(presets, "show_favorites", text="", icon='HEART',
                 toggle=True)

        if not presets.preset_folder:
            layout.label(text="Pick a folder for preset packages",
                         icon='INFO')
            return
        if not _library_ready(layout, "presets", presets.preset_folder):
            return
        if not _presets_enum_cache:
            layout.label(text="No setups found — install a package zip",
                         icon='INFO')
            return
        visible = _visible_preset_items(context)
        if not visible:
            layout.label(text="No favorites yet — mark setups with the "
                              "heart", icon='INFO')
            return

        # Carousel: previous / active / next among the visible setups.
        # Switching applies immediately (enum update), like the HDRI
        # browser.
        total = len(visible)
        try:
            active = [it[0] for it in visible].index(presets.selected_preset)
        except ValueError:
            active = 0
        row = layout.row(align=True)
        for offset in (-1, 0, 1):
            item = visible[(active + offset) % total]
            name, icon = item[1], item[3]
            col = row.column(align=True)
            if isinstance(icon, int) and icon:
                try:
                    col.template_icon(icon_value=icon, scale=4.5)
                except Exception:
                    pass
            short = name if len(name) <= 12 else name[:11] + "…"
            op = col.operator("light_manager.preset_card", text=short,
                              depress=(offset == 0))
            op.index = int(item[0])

        row = layout.row(align=True)
        row.operator("light_manager.preset_prev", text="", icon='TRIA_LEFT')
        setup = _selected_setup(presets)
        is_fav = (setup is not None
                  and _favorite_key(setup) in _preset_favorites(context))
        row.operator("light_manager.preset_favorite", text="",
                     icon='HEART', depress=is_fav)
        row.label(text=setup["collection"] if setup else "—", icon='FILE')
        row.operator("light_manager.preset_next", text="", icon='TRIA_RIGHT')

        layout.prop(presets, "preset_intensity", slider=True)
        layout.prop(presets, "preset_rotation_z")
        row = layout.row(align=True)
        row.operator("light_manager.preset_flip", text="Flip X").direction = 'X'
        row.operator("light_manager.preset_flip", text="Flip Y").direction = 'Y'

        col = layout.column(align=True)
        col.prop(presets, "preset_name", text="")
        col.operator("light_manager.preset_save", text="Save Setup",
                     icon='EXPORT')
        col.operator("light_manager.preset_install_zip", icon='PACKAGE')
        col.operator("light_manager.clear_lights", icon='X')
        col.operator("light_manager.preset_apply", icon='CHECKMARK')


# ---------------------------------------------------------------------------
#  Light / shadow linking — pick receivers & blockers by clicking
# ---------------------------------------------------------------------------

def _viewport_ray(context, coord):
    """Cast a ray from the viewport through the mouse; returns
    (location, normal, object) or None."""
    from bpy_extras import view3d_utils
    region = getattr(context, "region", None)
    rv3d = getattr(context, "region_data", None)
    if region is None or rv3d is None:
        return None
    origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, coord)
    direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, coord)
    # context.depsgraph only exists in some handler contexts — ask for the
    # evaluated one explicitly (works from operators and modals)
    depsgraph = context.evaluated_depsgraph_get()
    result = context.scene.ray_cast(depsgraph, origin, direction)
    if not result[0]:
        return None
    return result[1], result[2], result[4]


def _has_light_linking(obj):
    """Capability check across Blender versions: 5.x keeps the collections
    on the object, 4.x on the light data (as a lazily-created pointer)."""
    try:
        if 'light_linking' in obj.bl_rna.properties:
            return True
    except Exception:
        pass
    try:
        return (obj.data is not None
                and 'light_linking' in obj.data.bl_rna.properties)
    except Exception:
        return False


def _linking_holder(obj):
    """Whatever holds receiver/blocker collections: Object.light_linking
    (5.x) or light data light_linking (4.x), or None."""
    holder = getattr(obj, "light_linking", None)
    if holder is not None and hasattr(holder, "receiver_collection"):
        return holder
    data = obj.data
    if data is not None:
        holder = getattr(data, "light_linking", None)
        if holder is not None and hasattr(holder, "receiver_collection"):
            return holder
    return None


def _link_collection(obj, which):
    """The receiver/blocker collection of the light object, creating the
    linking datablock and the collection itself if needed."""
    holder = _linking_holder(obj)
    if holder is None:
        if not _has_light_linking(obj):
            return None
        new_ll = getattr(bpy.data, "light_linkings", None)
        if new_ll is None:
            return None
        holder = new_ll.new("LM Linking " + obj.name)
        obj.data.light_linking = holder
    coll = getattr(holder, which + "_collection", None)
    if coll is None:
        coll = bpy.data.collections.new(
            "LM %s %s" % (which.capitalize(), obj.name))
        setattr(holder, which + "_collection", coll)
    return coll


def _link_toggle(obj, which, target):
    """Link/unlink an object as receiver or blocker of the light."""
    coll = _link_collection(obj, which)
    if coll is None:
        return False
    if coll.objects.get(target.name) is not None:
        coll.objects.unlink(target)
        return False
    coll.objects.link(target)
    return True


def _linking_snapshot(obj):
    holder = _linking_holder(obj)
    return {key: getattr(holder, key + "_collection", None)
            for key in ("receiver", "blocker")}


def _linking_restore(obj, snap):
    holder = _linking_holder(obj)
    if holder is None:
        return
    for key, original in snap.items():
        attr = key + "_collection"
        current = getattr(holder, attr)
        if current == original:
            continue
        setattr(holder, attr, original)
        if current and not current.users and current.get("lm_link_edit"):
            bpy.data.collections.remove(current)


def _linking_count(obj, which):
    holder = _linking_holder(obj)
    coll = getattr(holder, which + "_collection", None) if holder else None
    return len(coll.objects) if coll is not None else 0


def _count_suffix(count):
    """' (3)' for the linking pick buttons — nothing while nothing is
    linked (zero is the default state, a number means 'linked')."""
    return " (%d)" % count if count > 0 else ""


class LM_OT_link_pick(bpy.types.Operator):
    """Click objects in the viewport to link/unlink them as receivers or blockers."""
    bl_idname = "light_manager.link_pick"
    bl_label = "Pick Linking Targets"
    bl_options = {'REGISTER', 'UNDO'}

    mode: EnumProperty(
        name="Mode",
        items=[
            ('RECEIVER', "Receivers", "Objects lit by this light"),
            ('BLOCKER', "Blockers", "Objects casting shadows from this light"),
        ],
        default='RECEIVER',
    )
    light_name: StringProperty()

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if obj is None or obj.type != 'LIGHT':
            return False
        return _has_light_linking(obj)

    def invoke(self, context, event):
        name = getattr(self, "light_name", "")
        obj = context.scene.objects.get(name) if name else context.active_object
        if obj is None or obj.type != 'LIGHT' or getattr(obj, "library", None):
            return {'CANCELLED'}
        self._light = obj
        self._which = "receiver" if self.mode == 'RECEIVER' else "blocker"
        self._snapshot = _linking_snapshot(obj)
        self._set_status(context, "click objects to link / unlink")
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        light = self._light
        if (light is None or light.name not in context.scene.objects):
            self._set_status(context, None)
            return {'CANCELLED'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            ray = _viewport_ray(context, (event.mouse_region_x, event.mouse_region_y))
            if ray is None:
                return {'RUNNING_MODAL'}
            target = ray[2]
            if target is None or target.type == 'LIGHT' or target == light:
                return {'RUNNING_MODAL'}
            # Edit a private copy. Esc simply reinstates the exact original.
            holder = _linking_holder(light)
            attr = self._which + "_collection"
            original = self._snapshot[self._which]
            if holder and getattr(holder, attr) == original:
                draft = original.copy() if original else bpy.data.collections.new(
                    "LM " + self._which + " " + light.name)
                draft["lm_link_edit"] = True
                setattr(holder, attr, draft)
            linked = _link_toggle(light, self._which, target)
            word = "linked" if linked else "unlinked"
            self._set_status(context, "%s %s" % (target.name, word))
            return {'RUNNING_MODAL'}
        if event.type == 'RET' and event.value == 'PRESS':
            self._set_status(context, None)
            return {'FINISHED'}
        if ((event.type == 'RIGHTMOUSE' and event.value == 'PRESS')
                or event.type == 'ESC'):
            _linking_restore(light, self._snapshot)
            self._set_status(context, None)
            return {'CANCELLED'}
        if event.type in {'G', 'R', 'S'} and event.value == 'PRESS':
            # keep the picked links and let the transform tools through
            self._set_status(context, None)
            return {'FINISHED'}
        if event.type in {'MIDDLEMOUSE', 'TRACKPADPAN', 'TRACKPADZOOM'}:
            return {'PASS_THROUGH'}
        return {'RUNNING_MODAL'}  # picking: swallow so the scene stays still

    def _set_status(self, context, extra):
        if extra is None:
            text = None
        else:
            text = ("LAMPOCHKA %s: %s  |  Enter — done, Esc/RMB — cancel"
                    % (self.mode.capitalize(), extra))
        try:
            context.workspace.status_text_set(text)
        except Exception:
            pass
        try:
            context.area.header_text_set(text)
        except Exception:
            pass


class LM_OT_link_clear(bpy.types.Operator):
    """Unlink all receivers/blockers from the active light."""
    bl_idname = "light_manager.link_clear"
    bl_label = "Clear Linking"
    bl_options = {'REGISTER', 'UNDO'}
    light_name: StringProperty(options={'SKIP_SAVE'})
    mode: EnumProperty(
        name="Mode",
        items=[
            ('RECEIVER', "Receivers", "Clear light linking"),
            ('BLOCKER', "Blockers", "Clear shadow linking"),
            ('ALL', "All", "Clear both"),
        ],
        default='ALL',
    )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (obj is not None and obj.type == 'LIGHT'
                and _has_light_linking(obj))

    def execute(self, context):
        name = getattr(self, "light_name", "")
        obj = context.scene.objects.get(name) if name else context.active_object
        if obj is None or obj.type != 'LIGHT' or getattr(obj, "library", None):
            return {'CANCELLED'}
        whiches = ("receiver", "blocker") if self.mode == 'ALL' else (
            "receiver",) if self.mode == 'RECEIVER' else ("blocker",)
        for which in whiches:
            holder = _linking_holder(obj)
            coll = getattr(holder, which + "_collection", None) if holder else None
            if coll is None:
                continue
            setattr(holder, which + "_collection", None)
        return {'FINISHED'}


# ---------------------------------------------------------------------------
#  Interactive placement — move a light by clicking surfaces
# ---------------------------------------------------------------------------

def _light_size_key(light):
    """Name of the light data property holding the light's size/radius.
    Several candidates per type — the name changed across Blender versions."""
    ldata = light.data
    candidates = {
        'AREA': ("size",),
        'POINT': ("shadow_soft_size", "radius"),
        'SPOT': ("shadow_soft_size", "radius"),
        'SUN': ("angle",),
    }.get(ldata.type, ())
    for key in candidates:
        if hasattr(ldata, key):
            return key
    return None


class LM_OT_place_toggle(bpy.types.Operator):
    """Switch placement mode for this light: pressed — the light follows
    the cursor in the viewport; released — nothing runs."""
    bl_idname = "light_manager.place_toggle"
    bl_label = "Placement Mode"
    bl_options = {'REGISTER', 'UNDO'}

    light_name: StringProperty()

    def execute(self, context):
        obj = bpy.data.objects.get(self.light_name)
        if obj is None or obj.type != 'LIGHT':
            return {'CANCELLED'}
        if obj.lm_place_enable:
            # button released — the running session sees the flag and stops
            obj.lm_place_enable = False
            return {'FINISHED'}
        if not _selectable(context, obj) or not bpy.ops.object.select_all.poll():
            self.report({'WARNING'}, "Light is not selectable in this view layer")
            return {'CANCELLED'}
        obj.lm_place_enable = True
        bpy.ops.object.select_all(action='DESELECT')
        obj.select_set(True)
        context.view_layer.objects.active = obj
        bpy.ops.light_manager.place_light('INVOKE_DEFAULT')
        return {'FINISHED'}


class LM_OT_place_light(bpy.types.Operator):
    """Placement mode: while the cursor button is pressed the light follows
    the cursor freely (Alt — snap to surfaces). G applies / restarts like a
    transform operator. LMB/Enter applies, RMB/Esc resets the run."""
    bl_idname = "light_manager.place_light"
    bl_label = "Place Light"
    bl_options = {'REGISTER', 'UNDO'}

    def invoke(self, context, event):
        self._obj = context.active_object
        self._following = True
        self._remember_run()
        self._free_dist = self._initial_free_dist(context)
        self._set_status(context)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _remember_run(self):
        """Snapshot the transform at the start of every follow run."""
        self._run_location = tuple(self._obj.location)
        self._run_energy = self._obj.data.energy
        size_key = _light_size_key(self._obj)
        self._run_size = getattr(self._obj.data, size_key) if size_key else None

    def _initial_free_dist(self, context):
        from bpy_extras import view3d_utils
        region = getattr(context, "region", None)
        rv3d = getattr(context, "region_data", None)
        if region is None or rv3d is None:
            return 10.0
        origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, (0, 0))
        return max(1.0, (self._obj.matrix_world.translation - origin).length)

    def _set_world_position(self, position):
        matrix = self._obj.matrix_world.copy()
        matrix.translation = position
        self._obj.matrix_world = matrix

    def _move_to_ray(self, context, coord, snap=False, depth_factor=1.0):
        """Free flight along the view ray at the remembered depth.
        With snap=True (Alt held) the light sticks to the surface."""
        from bpy_extras import view3d_utils
        region = getattr(context, "region", None)
        rv3d = getattr(context, "region_data", None)
        if region is None or rv3d is None:
            return
        origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, coord)
        direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, coord)
        if snap:
            hit = context.scene.ray_cast(
                context.evaluated_depsgraph_get(), origin, direction)
            if hit[0]:
                location, normal = hit[1], hit[2]
                self._free_dist = max(0.1, (location - origin).length)
                # hold the light at its Place Offset from the surface
                # (0.001 minimum keeps it out of z-fighting with the wall)
                offset = max(0.001, getattr(self._obj, "lm_place_offset", 0.0))
                self._set_world_position(location + normal * offset)
                return
        self._free_dist = max(0.1, self._free_dist * depth_factor)
        self._set_world_position(origin + direction * self._free_dist)

    def modal(self, context, event):
        obj = self._obj
        if obj is None or obj.name not in context.scene.objects:
            self._set_status(context, False)
            return {'CANCELLED'}
        if obj.lm_place_enable is not True:
            # the cursor button is the only off switch — it was released
            self._set_status(context, False)
            return {'FINISHED'}

        if not self._following:
            # armed idle: only G restarts a run — every other event (UI
            # clicks, wheel zoom) passes through, nothing feels frozen
            if event.type == 'G' and event.value == 'PRESS':
                self._remember_run()
                self._following = True
                self._set_status(context)
                # consume the G: letting it through would also start the
                # native Grab on top of the follow run
                return {'RUNNING_MODAL'}
            return {'PASS_THROUGH'}

        if self._following and event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            self._move_to_ray(context, (event.mouse_region_x, event.mouse_region_y),
                              snap=event.alt)
            return {'RUNNING_MODAL'}

        wheel_up = event.type in {'WHEELUPMOUSE', 'WHEELINMOUSE'}
        wheel_down = event.type in {'WHEELDOWNMOUSE', 'WHEELOUTMOUSE'}
        if self._following and (wheel_up or wheel_down):
            factor = 1.25 if wheel_up else 1.0 / 1.25
            if event.ctrl:
                self._move_to_ray(context, (event.mouse_region_x,
                                            event.mouse_region_y),
                                  depth_factor=factor)
            elif event.shift:
                size_key = _light_size_key(obj)
                if size_key:
                    value = getattr(obj.data, size_key) * factor
                    if value < 1e-4:
                        # a zero size would stay zero forever — start it off
                        value = 0.01 if factor > 1.0 else 0.0
                    if obj.data.type == 'SUN':
                        value = max(0.0, min(value, math.pi))
                    else:
                        value = max(0.0, value)
                    setattr(obj.data, size_key, value)
            else:
                obj.data.energy = max(0.0, obj.data.energy * factor)
            self._set_status(context)
            return {'RUNNING_MODAL'}

        if event.type in {'LEFTMOUSE', 'RET', 'NUMPAD_ENTER', 'G'} and event.value == 'PRESS':
            self._set_status(context, False)
            self._following = False
            return {'RUNNING_MODAL'}

        if self._following and ((event.type == 'RIGHTMOUSE' and event.value == 'PRESS')
                or event.type == 'ESC'):
            obj.location = self._run_location
            obj.data.energy = self._run_energy
            size_key = _light_size_key(obj)
            if size_key and self._run_size is not None:
                setattr(obj.data, size_key, self._run_size)
            self._set_status(context, False)
            self._following = False
            return {'RUNNING_MODAL'}

        if event.type in {'MIDDLEMOUSE', 'TRACKPADPAN', 'TRACKPADZOOM'}:
            return {'PASS_THROUGH'}
        return {'RUNNING_MODAL'}  # following: swallow so UI doesn't react

    def _set_status(self, context, on=True):
        if not on:
            text = None
        else:
            size_key = _light_size_key(self._obj)
            size_val = getattr(self._obj.data, size_key, None) if size_key else None
            size_txt = (" (%.2f)" % size_val) if size_val is not None else " — n/a"
            offset = getattr(self._obj, "lm_place_offset", 0.0)
            snap_txt = "Alt — snap to surface"
            if offset:
                snap_txt += " (+%.2f m)" % offset
            if self._following:
                text = ("LAMPOCHKA place: LMB/G — apply  |  RMB/Esc — reset  |  "
                        "%s  |  Wheel — power (%.0f)  |  "
                        "Shift+Wheel — size%s  |  Ctrl+Wheel — depth (%.1f m)"
                        % (snap_txt, self._obj.data.energy, size_txt, self._free_dist))
            else:
                text = "LAMPOCHKA place [armed]: G — place the light again"
        try:
            context.window.cursor_modal_set(
                'PAINT_BRUSH' if on else 'DEFAULT')
        except Exception:
            pass
        try:
            context.workspace.status_text_set(text)
        except Exception:
            pass
        try:
            context.area.header_text_set(text)
        except Exception:
            pass


# ---------------------------------------------------------------------------
#  Helpers
# ---------------------------------------------------------------------------

def get_scene_lights(context):
    lights = [o for o in context.scene.objects if o.type == 'LIGHT']
    settings = getattr(context.scene, "lm_settings", None)
    if getattr(settings, "manual_order", False):
        slots = settings.lights_slots
        by_id = {s.runtime_id: i for i, s in enumerate(slots) if s.runtime_id}
        by_name = {s.name: i for i, s in enumerate(slots)}
        lights.sort(key=lambda ob: by_id.get(str(getattr(ob, "session_uid", "")),
                                             by_name.get(ob.name, len(slots))))
    return lights


def _selectable(context, obj):
    return (context.view_layer.objects.get(obj.name) == obj
            and not obj.hide_select and obj.visible_get(view_layer=context.view_layer))


def get_filtered_lights(context):
    lights = get_scene_lights(context)
    filter_text = context.scene.lm_settings.filter_name.lower()
    if filter_text:
        return [o for o in lights if filter_text in o.name.lower()]
    return lights


LIGHT_TYPE_ICONS = {
    'POINT': 'LIGHT_POINT',
    'SUN': 'LIGHT_SUN',
    'SPOT': 'LIGHT_SPOT',
    'AREA': 'LIGHT_AREA',
}


def get_light_icon(light):
    if light and light.type in LIGHT_TYPE_ICONS:
        return LIGHT_TYPE_ICONS[light.type]
    return 'LIGHT'


# ---------------------------------------------------------------------------
#  Panel
# ---------------------------------------------------------------------------

def _settings_light_pos(settings):
    """Index in lights_slots of the light whose settings are open, -1 when
    nothing is open (or the name went dead)."""
    name = settings.settings_light
    if not name:
        return -1
    for i, slot in enumerate(settings.lights_slots):
        if slot.name == name:
            return i
    return -1


def _draw_light_list_row(context, layout, data, item, index):
    """One row of the light list. A module function shared by the two list
    classes — UIList subclasses MUST NOT derive from each other here:
    registering a derived UIList corrupts the parent's RNA type (the rows
    then draw empty and bpy.types access raises 'subtype could not be
    generated')."""
    settings = data
    obj = (context.view_layer.objects.get(item.name) or context.scene.objects.get(item.name)) if item.name else None
    if obj is None or obj.type != 'LIGHT':
        layout.label(text=item.name or "?", icon='LIGHT')
        return
    light = obj.data
    is_selected = (index == settings.selected_index)
    settings_open = settings.settings_light == obj.name

    row = layout.row(align=True)

    # Name: click to select, or batch add/remove in batch mode
    sub = row.row(align=True)
    sub.active = is_selected or bool(obj.get("lm_batch"))
    if settings.batch_mode:
        op = sub.operator("light_manager.batch_toggle", text=obj.name,
                          icon=get_light_icon(light),
                          depress=bool(obj.get("lm_batch")))
        op.light_name = obj.name
    else:
        sub.enabled = _selectable(context, obj)
        sub.operator("light_manager.select_light", text=obj.name,
                     icon=get_light_icon(light)).index = index

    # Gear (click to open settings)
    op = row.operator("light_manager.toggle_settings", text="",
                      icon='PREFERENCES', depress=settings_open)
    op.light_name = obj.name

    # Placement mode: pressed — the light follows the cursor
    op = row.operator("light_manager.place_toggle", text="", icon='CURSOR',
                      depress=bool(getattr(obj, "lm_place_enable", False)))
    op.light_name = obj.name

    # Solo: isolate this light
    op = row.operator("light_manager.solo_light", text="",
                      icon='SOLO_ON',
                      depress=bool(obj.get("lm_solo_active")))
    op.light_name = obj.name

    # Visibility icons (operators)
    op = row.operator("light_manager.toggle_visibility", text="",
                      icon='HIDE_OFF' if not obj.hide_viewport else 'HIDE_ON')
    op.index = index
    op = row.operator("light_manager.toggle_render", text="",
                      icon='RESTRICT_RENDER_OFF' if not obj.hide_render
                      else 'RESTRICT_RENDER_ON')
    op.index = index
    # Delete this light (same trash button as in the settings)
    delete = row.operator("light_manager.delete_light_row", text="", icon='TRASH')
    delete.index = index
    delete.light_name = obj.name
    op.index = index


class LM_UL_Lights(bpy.types.UIList):
    """Fixed-height light list: rows never change with the scene, so the
    panel size stays stable while presets swap lights in and out."""

    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index=0, flt_flag=0):
        _draw_light_list_row(context, layout, data, item, index)

    def filter_items(self, context, data, propname):
        settings = data
        # bitflag set = item is SHOWN (0 hides it)
        flt = [self.bitflag_filter_item] * len(data.lights_slots)
        needle = settings.filter_name.strip().lower()
        if needle:
            for i, slot in enumerate(data.lights_slots):
                if needle not in slot.name.lower():
                    flt[i] = 0
        # while a settings block is open this list draws only the rows
        # ABOVE it — LM_UL_LightsBelow takes the rest
        split = _settings_light_pos(settings)
        if split >= 0:
            for i in range(split + 1, len(flt)):
                flt[i] = 0
        return flt, []


class LM_UL_LightsBelow(bpy.types.UIList):
    """The rows BELOW the open settings block of the split light list.
    Deliberately a SIBLING of LM_UL_Lights, not a subclass — see the
    RNA note in _draw_light_list_row."""

    def draw_item(self, context, layout, data, item, icon, active_data,
                  active_propname, index=0, flt_flag=0):
        _draw_light_list_row(context, layout, data, item, index)

    def filter_items(self, context, data, propname):
        settings = data
        flt = [0] * len(data.lights_slots)
        split = _settings_light_pos(settings)
        if split < 0:
            return flt, []
        needle = settings.filter_name.strip().lower()
        for i in range(split + 1, len(flt)):
            flt[i] = self.bitflag_filter_item
            if needle and needle not in data.lights_slots[i].name.lower():
                flt[i] = 0
        return flt, []


class LM_PT_MainPanel(bpy.types.Panel):
    # bl_label фиксируется при регистрации — версия всегда актуальна на
    # момент старта/перезагрузки файла.
    bl_label = "LAMPOCHKA v" + _ADDON_VERSION
    bl_idname = "LM_PT_main_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "LAMPOCHKA"

    def draw(self, context):
        layout = self.layout
        settings = context.scene.lm_settings

        # Update badge — only a result still newer than the installed version
        if update_checker is not None:
            try:
                prefs = context.preferences.addons[__package__].preferences
            except Exception:
                prefs = None
            if (prefs is not None
                    and getattr(prefs, "update_result", "").startswith("Update available")
                    and update_checker.result_is_valid()):
                layout.operator("light_manager.open_releases",
                                text=prefs.update_result, icon='WORLD')

        # --- Header ---
        row = layout.row(align=True)
        row.operator("light_manager.toggle_lights", text="",
                     icon='TRIA_DOWN' if settings.lights_open else 'TRIA_RIGHT',
                     emboss=False)
        row.prop(settings, "filter_name", text="", icon='VIEWZOOM')
        row.operator("light_manager.cycle_select", text="",
                     icon='TRIA_LEFT').direction = -1
        row.operator("light_manager.cycle_select", text="",
                     icon='TRIA_RIGHT').direction = 1
        row.separator()
        row.operator("light_manager.toggle_all_visibility", text="", icon='HIDE_OFF')
        row.operator("light_manager.toggle_all_render", text="", icon='RESTRICT_RENDER_OFF')
        row.separator()
        row.operator_menu_enum("light_manager.add_light", "light_type", text="", icon='ADD')
        row.operator_menu_enum("light_manager.add_surface_light", "light_type", text="", icon='FACESEL')
        row.prop(settings, "batch_mode", text="", icon='CHECKBOX_HLT', toggle=True)

        if not settings.lights_open:
            return

        # --- Light list: fixed height, internal scroll. The mirror lives
        # in settings.lights_slots and is synced by the depsgraph handler
        # and on file load — never from draw().
        if not settings.lights_slots:
            layout.label(text="No lights", icon='INFO')
            return
        split = _settings_light_pos(settings)
        if split >= 0:
            # settings open: the list splits around the settings block so
            # it drops down straight under the configured light's row.
            # Fresh list_ids for the halves: the widget remembers its
            # dragged height per list_id, and "lm_lights" carries the
            # weeks-old 8-row state that would punch an empty gap above
            # the settings block.
            above = split + 1
            above_rows = min(above, 8)
            layout.template_list("LM_UL_Lights", "lm_lights_above",
                                 settings, "lights_slots",
                                 settings, "selected_index",
                                 rows=above_rows, maxrows=above_rows)
            obj = bpy.data.objects.get(settings.settings_light)
            if obj is not None and obj.type == 'LIGHT':
                self._draw_settings(context, layout, obj)
            below = len(settings.lights_slots) - above
            if below > 0:
                below_rows = min(below, 8)
                layout.template_list("LM_UL_LightsBelow", "lm_lights_below",
                                     settings, "lights_slots",
                                     settings, "selected_index",
                                     rows=below_rows, maxrows=below_rows)
        else:
            layout.template_list("LM_UL_Lights", "lm_lights",
                                 settings, "lights_slots",
                                 settings, "selected_index",
                                 rows=8, maxrows=8)
            if settings.settings_light:
                # name not (yet) in the mirror — bottom draw like pre-3.4
                obj = bpy.data.objects.get(settings.settings_light)
                if obj is not None and obj.type == 'LIGHT':
                    self._draw_settings(context, layout, obj)

        # Batch group panel
        batch = _batch_lights(context)
        if settings.batch_mode or batch:
            box = layout.box()
            box.label(text="Batch: %d light(s)" % len(batch), icon='CHECKBOX_HLT')
            if batch:
                box.prop(settings, "batch_power", slider=True)
                row = box.row(align=True)
                row.operator("light_manager.batch_visibility",
                             text="Show").visible = True
                row.operator("light_manager.batch_visibility",
                             text="Hide").visible = False
                box.operator("light_manager.batch_clear",
                             text="Clear Batch", icon='X')

        # Settings of the light whose gear is pressed live INSIDE the list
        # (split template lists around the block) — see the draw() above.

    def _draw_settings(self, context, layout, obj):
        light = obj.data
        if not light:
            return

        layout.separator(factor=0.3)
        box = layout.box()

        # Action buttons
        row = box.row(align=True)
        row.operator("light_manager.duplicate_light", text="", icon='DUPLICATE').light_name = obj.name
        row.operator("light_manager.delete_light", text="", icon='TRASH').light_name = obj.name
        row.separator()
        for direction, icon in (('UP', 'TRIA_UP'), ('DOWN', 'TRIA_DOWN')):
            move = row.operator("light_manager.move_light", text="", icon=icon)
            move.direction = direction
            move.light_name = obj.name


        # Settings
        col = box.column(align=True)
        col.prop(light, "type", text="Type")
        col.prop(light, "color", text="Color")
        col.prop(light, "energy", text="Power")

        col.separator()
        col.prop(obj, "lm_use_temperature", text="Kelvin")
        if obj.lm_use_temperature:
            col.prop(obj, "lm_temperature", text="Temperature")

        col.separator()
        col.prop(obj, "lm_place_offset", text="Place Offset")

        # Light / shadow linking (Blender 4.x)
        if _has_light_linking(obj):
            col.separator()
            op = col.operator("light_manager.link_pick",
                              text="Light Linking: Pick"
                                   + _count_suffix(_linking_count(obj, "receiver")),
                              icon='EYEDROPPER')
            op.mode = 'RECEIVER'
            op.light_name = obj.name
            op = col.operator("light_manager.link_pick",
                              text="Shadow Linking: Pick"
                                   + _count_suffix(_linking_count(obj, "blocker")),
                              icon='EYEDROPPER')
            op.mode = 'BLOCKER'
            op.light_name = obj.name
            row = col.row(align=True)
            sub = row.row(align=True)
            sub.enabled = _linking_count(obj, "receiver") > 0
            op = sub.operator("light_manager.link_clear", text="Clear Receivers")
            op.mode = 'RECEIVER'
            op.light_name = obj.name
            sub = row.row(align=True)
            sub.enabled = _linking_count(obj, "blocker") > 0
            op = sub.operator("light_manager.link_clear", text="Clear Blockers")
            op.mode = 'BLOCKER'
            op.light_name = obj.name

        col.separator()
        col.prop(light, "use_shadow", text="Shadow")
        if light.use_shadow:
            col.prop(light, "shadow_soft_size", text="Shadow Size")

        # Type-specific
        if light.type == 'POINT':
            col.separator()
            col.prop(light, "shadow_soft_size", text="Radius")
        elif light.type == 'SUN':
            col.separator()
            col.prop(light, "angle", text="Angle")
        elif light.type == 'SPOT':
            col.separator()
            col.prop(light, "spot_size", text="Spot Size")
            col.prop(light, "spot_blend", text="Blend")
            col.prop(light, "show_cone", text="Show Cone")
        elif light.type == 'AREA':
            col.separator()
            col.prop(light, "shape", text="Shape")
            if light.shape in {'SQUARE', 'DISK'}:
                col.prop(light, "size", text="Size")
            else:
                col.prop(light, "size_x", text="Size X")
                col.prop(light, "size_y", text="Size Y")

        # Cycles
        if context.engine == 'CYCLES':
            col.separator()
            col.prop(light, "use_nodes", text="Use Nodes")
            if light.use_nodes and light.node_tree:
                for node in light.node_tree.nodes:
                    if node.type == 'EMISSION':
                        col.prop(node.inputs[1], "default_value", text="Emission Strength")

        # Contact shadow
        if hasattr(light, 'use_contact_shadow'):
            col.separator()
            col.prop(light, "use_contact_shadow", text="Contact Shadow")
            if light.use_contact_shadow:
                col.prop(light, "contact_shadow_distance", text="Distance")
                col.prop(light, "contact_shadow_bias", text="Bias")
                col.prop(light, "contact_shadow_thickness", text="Thickness")

        # Volume
        if hasattr(light, 'volume_factor'):
            col.separator()
            col.prop(light, "volume_factor", text="Volume")

        # Transform (collapsed)
        settings = context.scene.lm_settings
        transform_open = settings.transform_open

        row = box.row(align=True)
        toggle_icon = 'TRIA_DOWN' if transform_open else 'TRIA_RIGHT'
        op = row.operator("light_manager.toggle_transform", text="", icon=toggle_icon, emboss=False)
        row.label(text="Transform", icon='OBJECT_ORIGIN')

        if transform_open:
            col = box.column(align=True)
            col.prop(obj, "location", text="Loc")
            col.prop(obj, "rotation_euler", text="Rot")
            col.prop(obj, "scale", text="Scl")

        layout.separator(factor=0.3)


class LM_PT_HDRIPanel(bpy.types.Panel):
    bl_label = "HDRI"
    bl_idname = "LM_PT_hdri_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "LAMPOCHKA"
    bl_parent_id = "LM_PT_main_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        hdri = context.scene.lm_hdri

        row = layout.row(align=True)
        row.prop(hdri, "hdri_folder", text="")
        row.operator("light_manager.hdri_pick_folder", text="", icon='FILE_FOLDER')
        row.operator("light_manager.refresh_library", text="", icon="FILE_REFRESH").kind = "hdri"

        if not hdri.hdri_folder:
            layout.label(text="Pick a folder with .exr / .hdr", icon='INFO')
            return
        if not _library_ready(layout, "hdri", hdri.hdri_folder):
            return
        if not _hdri_enum_cache:
            layout.label(text="No .exr / .hdr files in folder", icon='INFO')
            return

        # Carousel: one row of three cards — previous / active / next.
        # The active card's button is drawn pressed; arrows below step through.
        selected = hdri.selected_hdri
        cache = _hdri_enum_cache
        try:
            active = [item[0] for item in cache].index(selected)
        except ValueError:
            active = 0
        total = len(cache)
        row = layout.row(align=True)
        for offset in (-1, 0, 1):
            item = cache[(active + offset) % total]
            filepath, name, _desc, icon = item[0], item[1], item[2], item[3]
            col = row.column(align=True)
            if isinstance(icon, int) and icon:
                try:
                    col.template_icon(icon_value=icon, scale=4.5)
                except Exception:
                    pass
            short = name if len(name) <= 12 else name[:11] + "…"
            op = col.operator("light_manager.hdri_pick", text=short,
                              depress=(offset == 0))
            op.index = cache.index(item)

        row = layout.row(align=True)
        row.operator("light_manager.hdri_prev", text="", icon='TRIA_LEFT')
        if hdri.selected_hdri:
            name = os.path.splitext(os.path.basename(hdri.selected_hdri))[0]
            row.label(text=name, icon='WORLD')
        else:
            row.label(text="—")
        row.operator("light_manager.hdri_next", text="", icon='TRIA_RIGHT')

        col = layout.column(align=True)
        col.operator("light_manager.hdri_apply", icon='WORLD')
        col.operator("light_manager.hdri_clear", text="Clear HDRI", icon='X')
        col.separator()
        col.prop(hdri, "hide_from_camera", text="Hide from Camera", icon='HIDE_ON')
        if hdri.hide_from_camera:
            col.prop(hdri, "camera_color", text="Camera Color")
        col.separator()
        col.prop(hdri, "shift_rmb_rotate", text="Rotate: Shift+RMB", icon='GESTURE_ROTATE')
        col.separator()
        col.prop(hdri, "rotation")
        col.prop(hdri, "power")


class LM_PT_IESPanel(bpy.types.Panel):
    bl_label = "IES"
    bl_idname = "LM_PT_ies_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "LAMPOCHKA"
    bl_parent_id = "LM_PT_main_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        ies = context.scene.lm_ies

        row = layout.row(align=True)
        row.prop(ies, "ies_folder", text="")
        row.operator("light_manager.ies_pick_folder", text="", icon='FILE_FOLDER')
        row.operator("light_manager.refresh_library", text="", icon="FILE_REFRESH").kind = "ies"

        if not ies.ies_folder:
            layout.label(text="Pick a folder with .ies", icon='INFO')
            return
        if not _library_ready(layout, "ies", ies.ies_folder):
            return
        if not _ies_enum_cache:
            layout.label(text="No .ies files in folder", icon='INFO')
            return

        if context.engine != 'CYCLES':
            layout.label(text="IES works in Cycles only", icon='ERROR')

        obj = context.active_object
        light = get_obj_light(obj) if obj is not None else None
        if light is None:
            layout.label(text="Select a light in the list above", icon='INFO')
        elif light.type not in ('POINT', 'SPOT'):
            layout.label(text="IES needs a Point or Spot light "
                              "(this one is %s)" % light.type.title(),
                         icon='INFO')

        layout.template_icon_view(ies, "selected_ies", show_labels=True, scale=4)

        if ies.selected_ies:
            name = os.path.splitext(os.path.basename(ies.selected_ies))[0]
            layout.label(text=name, icon='LIGHT')

        col = layout.column(align=True)
        col.operator("light_manager.ies_apply", icon='LIGHT')
        col.operator("light_manager.ies_remove", text="Remove IES", icon='X')

        if (light is not None and light.node_tree is not None
                and _owned(light.node_tree.nodes, 'LM IES') is not None):
            col = layout.column(align=True)
            col.label(text="IES settings (per light):")
            col.prop(light, "lm_ies_power")
            col.prop(light, "lm_ies_mix", text="Mix", slider=True)


# ---------------------------------------------------------------------------
#  Operators
# ---------------------------------------------------------------------------

class LM_OT_select_light(bpy.types.Operator):
    """Select a light in the scene."""
    bl_idname = "light_manager.select_light"
    bl_label = "Select Light"
    bl_options = {'REGISTER', 'UNDO'}

    index: IntProperty()

    def execute(self, context):
        lights = get_scene_lights(context)
        if 0 <= self.index < len(lights):
            obj = lights[self.index]
            if not _selectable(context, obj) or not bpy.ops.object.select_all.poll():
                self.report({'WARNING'}, "Light is not selectable in this view layer")
                return {'CANCELLED'}
            settings = context.scene.lm_settings
            # Remember if settings were open
            had_settings_open = bool(settings.settings_light)
            bpy.ops.object.select_all(action='DESELECT')
            obj.select_set(True)
            context.view_layer.objects.active = obj
            settings.selected_index = self.index
            # Transfer settings state to new light
            if had_settings_open:
                settings.settings_light = obj.name
            else:
                settings.settings_light = ""
            return {'FINISHED'}
        return {'CANCELLED'}


def _restore_solo(lights):
    """Restore every saved light even if the solo target was deleted externally."""
    for ob in lights:
        for key, attr in (("lm_solo_v", "hide_viewport"), ("lm_solo_r", "hide_render")):
            value = ob.get(key)
            if value is not None:
                setattr(ob, attr, bool(value))
                del ob[key]
        if ob.get("lm_solo_active"):
            del ob["lm_solo_active"]


class LM_OT_solo_light(bpy.types.Operator):
    """Solo this light: every other light is hidden (viewport + render)
    until toggled off. Toggling another light moves the solo there."""
    bl_idname = "light_manager.solo_light"
    bl_label = "Solo Light"
    bl_options = {'REGISTER', 'UNDO'}

    light_name: StringProperty()


    def execute(self, context):
        lights = get_scene_lights(context)
        target = bpy.data.objects.get(self.light_name)
        if target is None or target not in lights:
            self.report({'ERROR'}, "No such light: " + self.light_name)
            return {'CANCELLED'}
        was_solo = bool(target.get("lm_solo_active"))
        if any(getattr(ob, "library", None) for ob in lights):
            self.report({'WARNING'}, "Solo requires editable lights")
            return {'CANCELLED'}
        _restore_solo(lights)
        settings = getattr(context.scene, "lm_settings", None)
        if settings is not None:
            settings.solo_pending = not was_solo
        if not was_solo:
            for ob in lights:
                ob["lm_solo_v"] = ob.hide_viewport
                ob["lm_solo_r"] = ob.hide_render
                ob.hide_viewport = ob != target
                ob.hide_render = ob != target
            target["lm_solo_active"] = 1
            self.report({'INFO'}, "Solo: " + target.name)
        else:
            self.report({'INFO'}, "Solo off")
        return {'FINISHED'}


class LM_OT_cycle_select(bpy.types.Operator):
    """Select the next / previous light in the scene."""
    bl_idname = "light_manager.cycle_select"
    bl_label = "Cycle Light"
    bl_options = {'REGISTER', 'UNDO'}

    direction: IntProperty(default=1)

    @classmethod
    def poll(cls, context):
        return len(context.scene.lm_settings.lights_slots) > 1

    def execute(self, context):
        lights = get_scene_lights(context)
        if not lights:
            return {'CANCELLED'}
        settings = context.scene.lm_settings
        active = context.active_object
        try:
            idx = lights.index(active)
        except ValueError:
            idx = settings.selected_index
        for step in range(1, len(lights) + 1):
            new = (idx + step * self.direction) % len(lights)
            if _selectable(context, lights[new]):
                return bpy.ops.light_manager.select_light('EXEC_DEFAULT', index=new)
        return {'CANCELLED'}


def _aim_light(ob, location, normal):
    """Place a light at a surface point aimed along the surface normal
    (lights emit down their local -Z axis)."""
    ob.location = location
    direction = normal * -1.0
    ob.rotation_euler = direction.to_track_quat('-Z', 'Y').to_euler()


_SURFACE_LIGHT_DEFAULTS = {
    'POINT': {"energy": 100.0},
    'SUN': {"energy": 1.0},
    'SPOT': {"energy": 100.0, "spot_size": 0.785398},   # 45 deg
    'AREA': {"energy": 100.0, "size": 1.0},
}


class LM_OT_add_surface_light(bpy.types.Operator):
    """Add a light on the surface under the cursor: the light follows the
    mouse across surfaces, aimed along the normals. LMB/Enter places it,
    RMB/Esc cancels."""
    bl_idname = "light_manager.add_surface_light"
    bl_label = "Add Light on Surface"
    bl_options = {'REGISTER', 'UNDO'}

    light_type: EnumProperty(
        name="Type",
        items=[
            ('POINT', "Point", "Point light"),
            ('SUN', "Sun", "Sun light"),
            ('SPOT', "Spot", "Spot light"),
            ('AREA', "Area", "Area light"),
        ],
        default='AREA',
    )

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D'

    def _cleanup(self, context):
        try:
            context.window.cursor_modal_restore()
            context.area.header_text_set(None)
        except Exception:
            pass

    def execute(self, context):
        data = bpy.data.lights.new(name=self.light_type + "_Light",
                                   type=self.light_type)
        for attr, value in _SURFACE_LIGHT_DEFAULTS.get(
                self.light_type, {}).items():
            try:
                setattr(data, attr, value)
            except Exception:
                pass
        obj = bpy.data.objects.new(name=data.name, object_data=data)
        context.collection.objects.link(obj)
        bpy.ops.object.select_all(action='DESELECT')
        obj.select_set(True)
        context.view_layer.objects.active = obj
        self.report({'INFO'}, "Added %s on surface" % self.light_type)
        return {'FINISHED'}

    def invoke(self, context, event):
        if context.region is None or context.region_data is None:
            self.report({'WARNING'}, "Add on Surface needs a 3D viewport")
            return {'CANCELLED'}
        self._ob = None
        self._cancelled = False
        try:
            context.window.cursor_modal_set('CROSSHAIR')
            context.area.header_text_set(
                "Add %s on surface: LMB/Enter — place, RMB/Esc — cancel"
                % self.light_type)
        except Exception:
            pass
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            hit = _viewport_ray(context, (event.mouse_region_x,
                                          event.mouse_region_y))
            if hit is not None:
                location, normal, _ob = hit
                if self._ob is None:
                    data = bpy.data.lights.new(
                        name=self.light_type + "_Light",
                        type=self.light_type)
                    for attr, value in _SURFACE_LIGHT_DEFAULTS.get(
                            self.light_type, {}).items():
                        try:
                            setattr(data, attr, value)
                        except Exception:
                            pass
                    self._ob = bpy.data.objects.new(
                        name=data.name, object_data=data)
                    context.collection.objects.link(self._ob)
                    context.view_layer.objects.active = self._ob
                offset = 0.0 if self.light_type == 'SUN' else 0.05
                _aim_light(self._ob,
                           location + normal * offset,
                           normal)
            return {'RUNNING_MODAL'}

        if (event.type in {'LEFTMOUSE', 'RET', 'NUMPAD_ENTER'}
                and event.value == 'PRESS'):
            self._cleanup(context)
            if self._ob is None:
                # never touched a surface — add at the cursor-free default
                bpy.ops.light_manager.add_light(
                    'EXEC_DEFAULT', light_type=self.light_type)
            else:
                bpy.ops.object.select_all(action='DESELECT')
                self._ob.select_set(True)
                context.view_layer.objects.active = self._ob
            self.report({'INFO'}, "Added %s on surface" % self.light_type)
            return {'FINISHED'}

        if event.type in {'RIGHTMOUSE', 'ESC'} and event.value == 'PRESS':
            self._cleanup(context)
            if self._ob is not None:
                bpy.data.objects.remove(self._ob, do_unlink=True)
                self._ob = None
            self._cancelled = True
            return {'CANCELLED'}

        if event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE',
                          'WHEELINMOUSE', 'WHEELOUTMOUSE'}:
            return {'PASS_THROUGH'}

        return {'RUNNING_MODAL'}


class LM_OT_toggle_visibility(bpy.types.Operator):
    """Toggle viewport visibility."""
    bl_idname = "light_manager.toggle_visibility"
    bl_label = "Toggle Visibility"
    bl_options = {'REGISTER', 'UNDO'}

    index: IntProperty()

    def execute(self, context):
        lights = get_scene_lights(context)
        if 0 <= self.index < len(lights):
            lights[self.index].hide_viewport = not lights[self.index].hide_viewport
        return {'FINISHED'}


class LM_OT_toggle_render(bpy.types.Operator):
    """Toggle render visibility."""
    bl_idname = "light_manager.toggle_render"
    bl_label = "Toggle Render"
    bl_options = {'REGISTER', 'UNDO'}

    index: IntProperty()

    def execute(self, context):
        lights = get_scene_lights(context)
        if 0 <= self.index < len(lights):
            lights[self.index].hide_render = not lights[self.index].hide_render
        return {'FINISHED'}


class LM_OT_toggle_all_visibility(bpy.types.Operator):
    """Toggle all lights viewport visibility."""
    bl_idname = "light_manager.toggle_all_visibility"
    bl_label = "Toggle All"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        lights = get_scene_lights(context)
        if not lights:
            return {'CANCELLED'}
        any_visible = any(not l.hide_viewport for l in lights)
        for l in lights:
            l.hide_viewport = any_visible
        return {'FINISHED'}


class LM_OT_toggle_all_render(bpy.types.Operator):
    """Toggle all lights render visibility."""
    bl_idname = "light_manager.toggle_all_render"
    bl_label = "Toggle All Render"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        lights = get_scene_lights(context)
        if not lights:
            return {'CANCELLED'}
        any_visible = any(not l.hide_render for l in lights)
        for l in lights:
            l.hide_render = any_visible
        return {'FINISHED'}


class LM_OT_add_light(bpy.types.Operator):
    """Add a new light."""
    bl_idname = "light_manager.add_light"
    bl_label = "Add Light"
    bl_options = {'REGISTER', 'UNDO'}

    light_type: bpy.props.EnumProperty(
        name="Type",
        items=[
            ('POINT', "Point", "Point light"),
            ('SUN', "Sun", "Sun light"),
            ('SPOT', "Spot", "Spot light"),
            ('AREA', "Area", "Area light"),
        ],
        default='POINT',
    )

    def execute(self, context):
        light_data = bpy.data.lights.new(name=self.light_type + "_Light", type=self.light_type)
        obj = bpy.data.objects.new(name=light_data.name, object_data=light_data)
        context.collection.objects.link(obj)
        bpy.ops.object.select_all(action='DESELECT')
        obj.select_set(True)
        context.view_layer.objects.active = obj
        return {'FINISHED'}


class LM_OT_delete_light(bpy.types.Operator):
    """Delete selected light."""
    bl_idname = "light_manager.delete_light"
    bl_label = "Delete Light"
    bl_options = {'REGISTER', 'UNDO'}

    light_name: StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        obj = (context.scene.objects.get(self.light_name)
               if self.light_name else context.active_object)
        if obj is None or obj.type != 'LIGHT' or obj.library:
            return {'CANCELLED'}
        if len(obj.users_scene) > 1:
            self.report({'WARNING'}, "Light belongs to multiple scenes")
            return {'CANCELLED'}
        if obj.get("lm_solo_active"):
            _restore_solo(get_scene_lights(context))
        bpy.data.objects.remove(obj, do_unlink=True)
        return {'FINISHED'}


class LM_OT_delete_light_row(bpy.types.Operator):
    """Delete this light."""
    bl_idname = "light_manager.delete_light_row"
    bl_label = "Delete Light"
    bl_options = {'REGISTER', 'UNDO'}

    index: IntProperty()
    light_name: StringProperty(options={'SKIP_SAVE'})
    def execute(self, context):
        lights = get_scene_lights(context)
        if 0 <= self.index < len(lights):
            obj = lights[self.index]
            if getattr(self, "light_name", "") and self.light_name != obj.name:
                self.report({'WARNING'}, "Light list changed. Select the row again")
                return {'CANCELLED'}
            if getattr(obj, "library", None) or len(getattr(obj, "users_scene", ())) > 1:
                self.report({'WARNING'}, "Linked or shared light kept")
                return {'CANCELLED'}
            settings = context.scene.lm_settings
            if settings.settings_light == obj.name:
                settings.settings_light = ""
            if settings.selected_index >= len(lights) - 1:
                settings.selected_index = -1
            if obj.get("lm_solo_active"):
                _restore_solo(get_scene_lights(context))
            bpy.data.objects.remove(obj, do_unlink=True)
        return {'FINISHED'}


class LM_OT_duplicate_light(bpy.types.Operator):
    """Duplicate selected light."""
    bl_idname = "light_manager.duplicate_light"
    bl_label = "Duplicate Light"
    bl_options = {'REGISTER', 'UNDO'}

    light_name: StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        obj = (context.scene.objects.get(self.light_name)
               if self.light_name else context.active_object)
        if obj is None or obj.type != 'LIGHT' or obj.library:
            return {'CANCELLED'}

        new_obj = obj.copy()
        if obj.data:
            new_obj.data = obj.data.copy()
        new_obj.name = obj.name + "_copy"
        context.collection.objects.link(new_obj)
        bpy.ops.object.select_all(action='DESELECT')
        new_obj.select_set(True)
        context.view_layer.objects.active = new_obj
        return {'FINISHED'}


class LM_OT_move_light(bpy.types.Operator):
    """Move light up or down."""
    bl_idname = "light_manager.move_light"
    bl_label = "Move Light"
    bl_options = {'REGISTER', 'UNDO'}

    direction: bpy.props.EnumProperty(
        items=[('UP', "Up", "Move up"), ('DOWN', "Down", "Move down")],
        default='UP',
    )
    light_name: StringProperty(options={'SKIP_SAVE'})
    def execute(self, context):
        lights = get_scene_lights(context)
        settings = context.scene.lm_settings
        idx = settings.selected_index
        if self.light_name:
            idx = next((i for i, ob in enumerate(lights) if ob.name == self.light_name), -1)
        dest = idx + (-1 if self.direction == 'UP' else 1)
        if not (0 <= idx < len(lights) and 0 <= dest < len(lights)):
            return {'CANCELLED'}
        lights.insert(dest, lights.pop(idx))
        settings.manual_order = True
        _sync_light_slots(settings, lights)
        _reset_light_cache()
        settings.selected_index = dest
        return {'FINISHED'}


class LM_OT_toggle_settings(bpy.types.Operator):
    """Toggle settings for a light."""
    bl_idname = "light_manager.toggle_settings"
    bl_label = "Toggle Settings"
    bl_options = {'REGISTER'}

    light_name: bpy.props.StringProperty()

    def execute(self, context):
        settings = context.scene.lm_settings
        if settings.settings_light == self.light_name:
            settings.settings_light = ""
        else:
            settings.settings_light = self.light_name
            # opening also selects: the split list keeps the highlighted
            # row inside the upper half, right above the settings block
            for idx, ob in enumerate(get_scene_lights(context)):
                if ob.name == self.light_name:
                    settings.selected_index = idx
                    break
        return {'FINISHED'}


class LM_OT_toggle_transform(bpy.types.Operator):
    """Toggle transform section."""
    bl_idname = "light_manager.toggle_transform"
    bl_label = "Toggle Transform"
    bl_options = {'REGISTER'}

    def execute(self, context):
        context.scene.lm_settings.transform_open = not context.scene.lm_settings.transform_open
        return {'FINISHED'}


class LM_OT_toggle_lights(bpy.types.Operator):
    """Collapse / expand the light list section."""
    bl_idname = "light_manager.toggle_lights"
    bl_label = "Toggle Light List"
    bl_options = {'REGISTER'}

    def execute(self, context):
        settings = context.scene.lm_settings
        settings.lights_open = not settings.lights_open
        return {'FINISHED'}


class LM_OT_hdri_pick_folder(bpy.types.Operator, ImportHelper):
    """Pick a folder containing HDRI files."""
    bl_idname = "light_manager.hdri_pick_folder"
    bl_label = "Pick HDRI Folder"
    bl_options = {'REGISTER'}

    filename_ext = ""
    use_filter_folder = True

    def execute(self, context):
        folder = os.path.dirname(self.filepath)
        context.scene.lm_hdri.hdri_folder = folder
        prefs = get_lm_prefs(context)
        if prefs is not None:
            prefs.hdri_folder = folder
        return {'FINISHED'}


class LM_OT_hdri_apply(bpy.types.Operator):
    """Apply the selected HDRI to the world."""
    bl_idname = "light_manager.hdri_apply"
    bl_label = "Apply HDRI"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        hdri = context.scene.lm_hdri
        filepath = hdri.selected_hdri
        if not filepath or not os.path.isfile(filepath):
            self.report({'ERROR'}, "No valid HDRI selected")
            return {'CANCELLED'}
        rv = _hdri_apply_image(context, filepath)
        if rv == {'FINISHED'}:
            self.report({'INFO'},
                        "HDRI applied: " + os.path.basename(filepath))
        return rv


class LM_OT_hdri_pick(bpy.types.Operator):
    """Apply this HDRI to the world."""
    bl_idname = "light_manager.hdri_pick"
    bl_label = "Pick HDRI"
    bl_options = {'REGISTER', 'UNDO'}

    index: IntProperty(default=-1)

    def execute(self, context):
        if 0 <= self.index < len(_hdri_enum_cache):
            # the enum update callback applies the image
            context.scene.lm_hdri.selected_hdri = _hdri_enum_cache[self.index][0]
        return {'FINISHED'}


class LM_OT_hdri_prev(bpy.types.Operator):
    """Apply the previous HDRI from the folder."""
    bl_idname = "light_manager.hdri_prev"
    bl_label = "Previous HDRI"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        return _hdri_cycle(context, -1)


class LM_OT_hdri_next(bpy.types.Operator):
    """Apply the next HDRI from the folder."""
    bl_idname = "light_manager.hdri_next"
    bl_label = "Next HDRI"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        return _hdri_cycle(context, 1)


def _place_armed(context):
    """True while the Place Light cursor button is pressed on the active
    light — placement owns the viewport input then."""
    obj = getattr(context, "active_object", None)
    return (obj is not None and obj.type == 'LIGHT'
            and getattr(obj, "lm_place_enable", False) is True)


class LM_OT_hdri_shift_rmb(bpy.types.Operator):
    """Rotate the HDRI by dragging with Shift+RMB in the viewport."""
    bl_idname = "light_manager.hdri_shift_rmb"
    bl_label = "Rotate HDRI"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if _place_armed(context):
            return False  # placement mode owns the input while armed
        hdri = getattr(context.scene, "lm_hdri", None)
        return hdri is not None and hdri.shift_rmb_rotate

    def invoke(self, context, event):
        hdri = context.scene.lm_hdri
        self._start_mouse = (event.mouse_x, event.mouse_y)
        self._start_rot = tuple(hdri.rotation)
        self._set_status(context, True)
        # Attach the modal handler explicitly — without it no events arrive
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        hdri = getattr(context.scene, "lm_hdri", None)
        if hdri is None:
            self._set_status(context, False)
            return {'CANCELLED'}
        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            dx = event.mouse_x - self._start_mouse[0]
            hdri.rotation = (self._start_rot[0],
                             self._start_rot[1],
                             self._start_rot[2] + dx * 0.006)
            return {'RUNNING_MODAL'}
        if event.value == 'RELEASE' and event.type in {'RIGHTMOUSE', 'LEFTMOUSE'}:
            self._set_status(context, False)
            return {'FINISHED'}
        if event.type == 'ESC':
            hdri.rotation = self._start_rot
            self._set_status(context, False)
            return {'CANCELLED'}
        return {'PASS_THROUGH'}

    def _set_status(self, context, on):
        text = "LAMPOCHKA HDRI: drag — rotate  |  Ctrl+Z — undo" if on else None
        try:
            if on:
                context.window.cursor_modal_set('MOVE_X')
            else:
                context.window.cursor_modal_restore()
        except Exception:
            pass
        try:
            context.workspace.status_text_set(text)
        except Exception:
            pass
        try:
            context.area.header_text_set(text)
        except Exception:
            pass


class LM_OT_hdri_clear(bpy.types.Operator):
    """Remove the HDRI setup from the world."""
    bl_idname = "light_manager.hdri_clear"
    bl_label = "Clear HDRI"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        world = context.scene.world
        if world is None or not world.use_nodes:
            return {'FINISHED'}

        if world.users > 1 or world.library:
            if _owned(world.node_tree.nodes, "LM Background") is None:
                return {'FINISHED'}
            world = world.copy()
            context.scene.world = world
        nodes = world.node_tree.nodes
        links = world.node_tree.links
        bg = _owned(nodes, "LM Background")
        if bg is None:
            return {'FINISHED'}
        restore_nodes = bg.get("lm_was_nodes", True)
        switch = _owned(nodes, "LM World Switch")
        if switch and switch.inputs[1].is_linked:
            source = switch.inputs[1].links[0].from_socket
            for link in list(switch.outputs[0].links):
                links.new(source, link.to_socket)
        if bg.get("lm_empty_world"):
            del bg["lm_role"]
            bg.inputs['Color'].default_value = (0, 0, 0, 1)
            bg.inputs['Strength'].default_value = 0.0
        for node in list(nodes):
            if node.get("lm_role") in ("LM World Switch", "LM Background",
                    "LM Environment", "LM Coordinates", "HDRI Mapping",
                    LM_CAM_MIX, LM_CAM_PATH):
                nodes.remove(node)
        hdri = context.scene.lm_hdri
        hdri.rotation = (0, 0, 0)
        hdri.power = 1.0
        if not restore_nodes:
            world.use_nodes = False

        self.report({'INFO'}, "HDRI cleared")
        return {'FINISHED'}


class LM_OT_ies_pick_folder(bpy.types.Operator, ImportHelper):
    """Pick a folder containing IES files."""
    bl_idname = "light_manager.ies_pick_folder"
    bl_label = "Pick IES Folder"
    bl_options = {'REGISTER'}

    filename_ext = ""
    use_filter_folder = True

    def execute(self, context):
        folder = os.path.dirname(self.filepath)
        context.scene.lm_ies.ies_folder = folder
        prefs = get_lm_prefs(context)
        if prefs is not None:
            prefs.ies_folder = folder
        return {'FINISHED'}


LM_IES_POWER = 'LM IES Power'
LM_IES_MIX = 'LM IES Mix'


def _ies_sync(light):
    """(Re)insert the Power/Mix math between the IES node and Emission
    Strength, writing the per-light values into the nodes."""
    if not light.use_nodes or light.node_tree is None:
        return
    nodes = light.node_tree.nodes
    links = light.node_tree.links
    node_ies = _owned(nodes, 'LM IES')
    emission = next((n for n in nodes if n.type == 'EMISSION'), None)
    if node_ies is None or node_ies.type != 'TEX_IES' or emission is None:
        return
    mul = _owned(nodes, LM_IES_POWER)
    if mul is None or mul.type != 'MATH' or mul.operation != 'MULTIPLY':
        if mul is not None:
            nodes.remove(mul)
        mul = nodes.new('ShaderNodeMath')
        _mark(mul, LM_IES_POWER)
        mul.label = LM_IES_POWER
        mul.operation = 'MULTIPLY'
        mul.location = (node_ies.location.x + 140, node_ies.location.y)
    mix = _owned(nodes, LM_IES_MIX)
    if mix is None or mix.type != 'MIX' or mix.data_type != 'FLOAT':
        if mix is not None:
            nodes.remove(mix)
        mix = nodes.new('ShaderNodeMix')
        _mark(mix, LM_IES_MIX)
        mix.label = LM_IES_MIX
        mix.data_type = 'FLOAT'
        mix.location = (emission.location.x - 150, emission.location.y)
        strength = emission.inputs['Strength']
        if strength.is_linked:
            links.new(strength.links[0].from_socket, _sock(mix.inputs, 'A'))
        links.new(_sock(mix.outputs, 'Result'), strength)
    links.new(node_ies.outputs['Fac'], mul.inputs[0])
    mul.inputs[1].default_value = float(_gprop(light, "lm_ies_power"))
    # float sockets are addressed by type: 'Factor'/'A'/'B' names repeat
    # across the FLOAT/VECTOR/COLOR variants of this node
    _sock(mix.inputs, 'Factor').default_value = float(_gprop(light, "lm_ies_mix"))
    _sock(mix.inputs, 'A').default_value = 1.0  # uniform fallback
    links.new(mul.outputs[0], _sock(mix.inputs, 'B'))



def _ies_prop_update(self, context):
    _ies_sync(self)


def _lm_apply_ies(light, filepath):
    """Swap or build the 'LM IES' node chain on this light data."""
    was_nodes = light.use_nodes
    light.use_nodes = True
    nodes = light.node_tree.nodes
    links = light.node_tree.links

    existing = _owned(nodes, 'LM IES')
    if existing is not None and existing.type == 'TEX_IES':
        # Light already has our IES setup — swap the file only
        existing.filepath = filepath
        _ies_sync(light)
        return

    emission = next((n for n in nodes if n.type == 'EMISSION'), None)
    output = next((n for n in nodes if n.type == 'OUTPUT_LIGHT'), None)

    if emission is None or output is None:
        # No usable chain — build a clean IES setup
        if len(nodes):
            light.use_nodes = was_nodes
            return False
        node_ies = nodes.new('ShaderNodeTexIES')
        emission = nodes.new('ShaderNodeEmission')
        output = nodes.new('ShaderNodeOutputLight')

        _mark(node_ies, 'LM IES')
        node_ies.label = 'LM IES'
        node_ies.mode = 'EXTERNAL'
        node_ies.filepath = filepath

        node_ies.location = (-200, 0)
        emission.location = (0, 0)
        output.location = (200, 0)

        links.new(emission.outputs['Emission'], output.inputs['Surface'])
    else:
        # Existing Emission chain — insert the IES node before Strength
        node_ies = nodes.new('ShaderNodeTexIES')
        _mark(node_ies, 'LM IES')
        node_ies.label = 'LM IES'
        node_ies.mode = 'EXTERNAL'
        node_ies.filepath = filepath
        node_ies.location = (emission.location.x - 200, emission.location.y)
    _ies_sync(light)


class LM_OT_ies_apply(bpy.types.Operator):
    """Apply the selected IES profile to the active light."""
    bl_idname = "light_manager.ies_apply"
    bl_label = "Apply IES"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (obj is not None and obj.type == 'LIGHT'
                and obj.data.type in {'POINT', 'SPOT'})

    def execute(self, context):
        ies = context.scene.lm_ies
        filepath = ies.selected_ies
        if not filepath or not os.path.isfile(filepath):
            self.report({'ERROR'}, "No valid IES selected")
            return {'CANCELLED'}

        if _lm_apply_ies(_private_light(context.active_object), filepath) is False:
            self.report({'WARNING'}, "Custom light shader kept. An Emission and Output are required")
            return {'CANCELLED'}
        self.report({'INFO'}, "IES applied: " + os.path.basename(filepath))
        return {'FINISHED'}


class LM_OT_ies_remove(bpy.types.Operator):
    """Remove the IES node from the active light."""
    bl_idname = "light_manager.ies_remove"
    bl_label = "Remove IES"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'LIGHT'

    def execute(self, context):
        light = _private_light(context.active_object)
        if not light.use_nodes or light.node_tree is None:
            return {'FINISHED'}
        nodes = light.node_tree.nodes
        mix = _owned(nodes, LM_IES_MIX)
        if mix is None:
            return {'FINISHED'}
        original = _sock(mix.inputs, 'A')
        if original.is_linked:
            source = original.links[0].from_socket
            for link in list(_sock(mix.outputs, 'Result').links):
                light.node_tree.links.new(source, link.to_socket)
        for node in list(nodes):
            if node.get("lm_role") in ('LM IES', LM_IES_POWER, LM_IES_MIX):
                nodes.remove(node)
        for attr, default in IES_PROP_DEFAULTS.items():
            try:
                setattr(light, attr, default)
            except Exception:
                pass
        return {'FINISHED'}


# ---------------------------------------------------------------------------
#  Registration
# ---------------------------------------------------------------------------

classes = (
    LM_OT_refresh_library,
    LM_FavoriteSlot,
    LM_LightSlot,
    LM_SceneSettings,
    LM_HDRISettings,
    LM_IESSettings,
    LM_GoboSettings,
    LM_SunSettings,
    LM_PresetSettings,
    LM_AddonPreferences,
    LM_OT_select_light,
    LM_OT_solo_light,
    LM_OT_batch_toggle,
    LM_OT_batch_visibility,
    LM_OT_batch_clear,
    LM_OT_cycle_select,
    LM_OT_toggle_visibility,
    LM_OT_toggle_render,
    LM_OT_toggle_all_visibility,
    LM_OT_toggle_all_render,
    LM_OT_add_light,
    LM_OT_add_surface_light,
    LM_OT_delete_light,
    LM_OT_delete_light_row,
    LM_OT_duplicate_light,
    LM_OT_move_light,
    LM_OT_toggle_settings,
    LM_OT_toggle_transform,
    LM_OT_toggle_lights,
    LM_OT_hdri_pick_folder,
    LM_OT_hdri_pick,
    LM_OT_hdri_apply,
    LM_OT_hdri_prev,
    LM_OT_hdri_next,
    LM_OT_hdri_clear,
    LM_OT_hdri_shift_rmb,
    LM_OT_ies_pick_folder,
    LM_OT_ies_apply,
    LM_OT_ies_remove,
    LM_OT_gobo_pick_folder,
    LM_OT_gobo_apply,
    LM_OT_gobo_remove,
    LM_OT_preset_pick_folder,
    LM_OT_preset_save,
    LM_OT_preset_apply,
    LM_OT_preset_card,
    LM_OT_preset_prev,
    LM_OT_preset_next,
    LM_OT_preset_favorite,
    LM_OT_preset_flip,
    LM_OT_preset_install_zip,
    LM_OT_preset_package_remove,
    LM_OT_preset_package_remove_all,
    LM_OT_detach_preset,
    LM_OT_clear_lights,
    LM_OT_link_pick,
    LM_OT_link_clear,
    LM_OT_place_toggle,
    LM_OT_place_light,
    LM_OT_sun_preset,
    LM_UL_Lights,
    LM_UL_LightsBelow,
    LM_PT_MainPanel,
    LM_PT_HDRIPanel,
    LM_PT_IESPanel,
    LM_PT_GoboPanel,
    LM_PT_PresetsPanel,
    LM_PT_SunPanel,
)


def register():
    global _hdri_pcoll, _ies_pcoll, _gobo_pcoll, _presets_pcoll
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.lm_settings = bpy.props.PointerProperty(type=LM_SceneSettings)
    bpy.types.Scene.lm_hdri = bpy.props.PointerProperty(type=LM_HDRISettings)
    bpy.types.Scene.lm_ies = bpy.props.PointerProperty(type=LM_IESSettings)
    bpy.types.Scene.lm_gobo = bpy.props.PointerProperty(type=LM_GoboSettings)
    bpy.types.Scene.lm_sun = bpy.props.PointerProperty(type=LM_SunSettings)
    bpy.types.Scene.lm_presets = bpy.props.PointerProperty(type=LM_PresetSettings)
    # When enabled on an already-open scene, fill the light list mirror once
    # (register is outside draw — legal). Later syncs go through handlers.
    try:
        _scene = getattr(bpy.context, "scene", None)
        if (_scene is not None and hasattr(_scene, "lm_settings")
                and hasattr(_scene.lm_settings, "lights_slots")):
            _sync_light_slots(_scene.lm_settings, get_scene_lights(bpy.context))
    except Exception:
        pass
    # Same for library folders when enabled on an already-open file
    try:
        _resolve_scene_folders()
    except Exception:
        pass
    # Per-object Kelvin controls (stored as ID props on the light object)
    bpy.types.Object.lm_use_temperature = bpy.props.BoolProperty(
        name="Kelvin",
        description="Drive light color from blackbody temperature",
        default=False,
        update=lm_use_temperature_update,
    )
    # Per-light gobo projection settings (live on the light data, next to
    # its node tree — presets save/restore them)
    for _attr, _default in GOBO_PROP_DEFAULTS.items():
        if _attr in ("lm_gobo_invert", "lm_gobo_flipx"):
            _prop = bpy.props.BoolProperty(
                name=_attr, default=bool(_default), update=_gobo_prop_update)
        else:
            _kw = dict(name=_attr, default=float(_default),
                       update=_gobo_prop_update)
            if _attr == "lm_gobo_rot":
                _kw.update(min=0.0, max=360.0)
            elif _attr.startswith("lm_gobo_scale"):
                _kw.update(min=0.05, max=20.0)
            elif _attr.startswith("lm_gobo_offset"):
                _kw.update(min=-2.0, max=2.0)
            elif _attr == "lm_gobo_mix":
                _kw.update(min=0.0, max=1.0, subtype='FACTOR')
            _prop = bpy.props.FloatProperty(**_kw)
        setattr(bpy.types.Light, _attr, _prop)
    # Per-light IES Power / Mix (same pattern as the gobo props)
    for _attr, _default in IES_PROP_DEFAULTS.items():
        _kw = dict(name=_attr, default=float(_default), update=_ies_prop_update)
        if _attr == "lm_ies_power":
            _kw.update(min=0.0, max=100.0)
        else:
            _kw.update(min=0.0, max=1.0, subtype='FACTOR')
        setattr(bpy.types.Light, _attr, bpy.props.FloatProperty(**_kw))
    # Per-light "Place with G" arming toggle (keymap is always registered)
    bpy.types.Object.lm_place_enable = bpy.props.BoolProperty(
        name="Place with G",
        description="Placement mode master switch (manual only). ON: the "
                    "light follows the cursor freely, Alt snaps it to "
                    "surfaces (holding the light's Place Offset), G "
                    "applies/restarts like a transform operator, "
                    "wheel — power, Shift+wheel — size, Ctrl+wheel — depth. "
                    "OFF: nothing runs, G is the native Grab again",
        default=False,
    )
    bpy.types.Object.lm_place_offset = bpy.props.FloatProperty(
        name="Place Offset",
        description="Distance from the surface kept by the Alt snap in "
                    "placement mode (panel of the light, Placement)",
        default=0.0,
        min=0.0,
        soft_max=5.0,
        subtype='DISTANCE',
    )
    bpy.types.Object.lm_temperature = bpy.props.FloatProperty(
        name="Temperature",
        description="Blackbody temperature in Kelvin",
        min=1500.0,
        max=12000.0,
        soft_min=2000.0,
        soft_max=10000.0,
        get=lm_temperature_get,
        set=lm_temperature_set,
    )
    # Register sync handler
    if sync_handler not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(sync_handler)
    # Register load handler (remembered HDRI/IES folders)
    if load_post_handler not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(load_post_handler)
    # Sun animation: re-aim on frame changes
    if sun_frame_handler not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(sun_frame_handler)
    previews = getattr(bpy.utils, "previews", None)
    if previews is None and _interactive():
        from bpy.utils import previews
    if previews is not None:
        if _hdri_pcoll is None:
            _hdri_pcoll = previews.new()
        if _ies_pcoll is None:
            _ies_pcoll = previews.new()
        if _gobo_pcoll is None:
            _gobo_pcoll = previews.new()
        if _presets_pcoll is None:
            _presets_pcoll = previews.new()
    # Shift+RMB HDRI rotation keymap (always on, operator poll gates the toggle)
    register_shift_rmb_keymap()
    _reset_light_cache()
    for event in ("undo_post", "redo_post"):
        handlers = getattr(bpy.app.handlers, event, None)
        if handlers is not None and _reset_light_cache not in handlers:
            handlers.append(_reset_light_cache)
    if _interactive() and not bpy.app.timers.is_registered(_maintain):
        bpy.app.timers.register(_maintain, first_interval=0.15, persistent=True)
    if update_checker is not None:
        update_checker.register()


def unregister():
    global _hdri_pcoll, _ies_pcoll, _gobo_pcoll, _presets_pcoll
    if hasattr(bpy.app, "timers") and bpy.app.timers.is_registered(_maintain):
        bpy.app.timers.unregister(_maintain)
    for event in ("undo_post", "redo_post"):
        handlers = getattr(bpy.app.handlers, event, None)
        if handlers is not None and _reset_light_cache in handlers:
            handlers.remove(_reset_light_cache)
    _reset_light_cache()
    _reset_browsers()
    _indexed_names.cache_clear()
    unregister_shift_rmb_keymap()
    if update_checker is not None:
        update_checker.unregister()
    # Remove sync handler
    if sync_handler in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(sync_handler)
    # Remove load handler
    if load_post_handler in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(load_post_handler)
    # Remove sun frame handler
    if sun_frame_handler in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(sun_frame_handler)
    previews = getattr(bpy.utils, "previews", None)
    for name in ("_hdri_pcoll", "_ies_pcoll", "_gobo_pcoll", "_presets_pcoll"):
        pcoll = globals()[name]
        if pcoll is not None and previews is not None:
            try:
                previews.remove(pcoll)
            except Exception:
                pass
        globals()[name] = None
    _hdri_enum_cache.clear()
    _ies_enum_cache.clear()
    _gobo_enum_cache.clear()
    _presets_enum_cache.clear()
    global _hdri_cache_folder, _ies_cache_folder, _gobo_cache_folder, _presets_cache_folder
    _hdri_cache_folder = None
    _ies_cache_folder = None
    _gobo_cache_folder = None
    _presets_cache_folder = None
    try:
        del bpy.types.Scene.lm_gobo
    except Exception:
        pass
    try:
        del bpy.types.Scene.lm_hdri
    except Exception:
        pass
    try:
        del bpy.types.Scene.lm_ies
    except Exception:
        pass
    try:
        del bpy.types.Scene.lm_sun
    except Exception:
        pass
    try:
        del bpy.types.Scene.lm_presets
    except Exception:
        pass
    try:
        del bpy.types.Scene.lm_settings
    except Exception:
        pass
    try:
        del bpy.types.Object.lm_use_temperature
    except Exception:
        pass
    try:
        del bpy.types.Object.lm_temperature
    except Exception:
        pass
    try:
        del bpy.types.Object.lm_place_enable
    except Exception:
        pass
    try:
        del bpy.types.Object.lm_place_offset
    except Exception:
        pass
    for _attr in GOBO_PROP_DEFAULTS:
        try:
            delattr(bpy.types.Light, _attr)
        except Exception:
            pass
    for _attr in IES_PROP_DEFAULTS:
        try:
            delattr(bpy.types.Light, _attr)
        except Exception:
            pass
    for cls in reversed(classes):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
