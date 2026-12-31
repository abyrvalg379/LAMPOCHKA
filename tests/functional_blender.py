"""Functional regression. Run only with --background --factory-startup --offline-mode."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import math
import os
import tempfile
import time

import addon_utils
import bpy
from bpy_extras import view3d_utils
from mathutils import Matrix, Vector

assert bpy.app.background and not bpy.data.filepath and not bpy.app.online_access
root = Path(tempfile.mkdtemp())
os.environ["APPDATA"] = str(root)
m = addon_utils.enable("bl_ext.user_default.lampochka", default_set=True, persistent=True)
assert m._ADDON_VERSION == "3.5.4"
m._config_path = lambda: str(root / "config.json")
m._config_cache = None
ctx = bpy.context
scene = ctx.scene
ops = bpy.ops.light_manager
settings = scene.lm_settings
count = 0


def check(value, label):
    global count
    assert value, label
    count += 1
    print("PASS", label, flush=True)


def light(name, collection=None):
    obj = bpy.data.objects.new(name, bpy.data.lights.new(name, 'SUN'))
    (collection or scene.collection).objects.link(obj)
    return obj


a = light("Key")
b = light("Fill")
ctx.view_layer.update()
ctx.view_layer.objects.active = a
m.sync_handler(scene)
before = m.get_scene_lights(ctx)
names = {ob: ob.name for ob in before}
idx = before.index(a)
direction = 'DOWN' if idx == 0 else 'UP'
new = idx + (1 if direction == 'DOWN' else -1)
ops.move_light(direction=direction, light_name=a.name)
ctx.view_layer.update()
m.sync_handler(scene)
check(m.get_scene_lights(ctx)[new] == a and settings.lights_slots[new].name == a.name,
      "manual order survives sync")
check(all(ob.name == name for ob, name in names.items()), "names unchanged")
ops.select_light(index=new)
check(ctx.active_object == a, "selection follows row")
ops.move_light(direction='UP' if direction == 'DOWN' else 'DOWN', light_name=a.name)
check(m.get_scene_lights(ctx) == before, "reverse restores order")
col = bpy.data.collections.new("Excluded")
scene.collection.children.link(col)
hidden = light("Excluded Light", col)
ctx.view_layer.update()
ctx.view_layer.layer_collection.children[col.name].exclude = True
ctx.view_layer.update()
idx = m.get_scene_lights(ctx).index(hidden)
check(ops.select_light(index=idx) == {'CANCELLED'} and ctx.active_object == a and a.select_get(),
      "excluded selection keeps active")
check(ops.place_toggle(light_name=hidden.name) == {'CANCELLED'} and not hidden.lm_place_enable,
      "excluded placement cancelled")
settings.selected_index = idx
check(ops.cycle_select(direction=1) == {'FINISHED'} and ctx.active_object != hidden, "cycle skips excluded")

a.data.energy = 100
b.data = a.data
ops.batch_toggle(light_name=a.name)
settings.batch_power = 2
check(a.data.energy == 200 and b.data.energy == 100, "batch isolates shared data")
ops.batch_clear()
check(a.data.get("lm_batch_base") is None and a.data.energy == 200, "clear removes base")
ops.batch_toggle(light_name=a.name)
check(a.data.energy == 200, "batch rejoin retains energy")
ops.batch_clear()
a.hide_viewport = a.hide_render = True
b.hide_render = False
ops.solo_light(light_name=a.name)
check(not a.hide_viewport and not a.hide_render and b.hide_render, "hidden solo target visible")
ops.solo_light(light_name=a.name)
check(a.hide_viewport and a.hide_render and not b.hide_render, "solo restores hidden target")
for method in ('row', 'active', 'external'):
    temp = light("Temporary")
    ctx.view_layer.update()
    ctx.view_layer.objects.active = temp
    ops.solo_light(light_name=temp.name)
    if method == 'row':
        ops.delete_light_row(index=m.get_scene_lights(ctx).index(temp))
    elif method == 'active':
        ops.delete_light()
    else:
        bpy.data.objects.remove(temp, do_unlink=True)
    ctx.view_layer.update()
    check(not b.hide_render and not b.hide_viewport and a.hide_render, "solo deletion " + method)
a.hide_viewport = a.hide_render = False
sun = scene.lm_sun
sun.sun_object = a
sun.north_offset = 0
az = sun.sun_azimuth
sun.north_offset = math.pi / 2
check(abs((sun.sun_azimuth - az) % 360 - 90) < 0.001, "north offset 90")
sun.north_offset = math.tau
check(abs(sun.sun_azimuth - az) < 0.001, "north offset 360")
s2 = bpy.data.scenes.new("Second")
scene.world.use_nodes = True
s2.world = scene.world
s2.lm_sun.use_sky_sync = True
check(s2.world != scene.world and m.LM_SKY_NODE in s2.world.node_tree.nodes
      and m.LM_SKY_NODE not in scene.world.node_tree.nodes, "sky edits owner only")
a.data.use_nodes = b.data.use_nodes = True
sun.kelvin_from_elevation = True
sun.sun_object = b
check(not a.get("lm_sun_base_data") and b.get("lm_sun_base_data")
      and not m._owned(a.data.node_tree.nodes, m.LM_SUN_BB_NODE), "sun transfer restores old lamp")
sun.sun_object = None
check(not b.get("lm_sun_base_data"), "clearing sun restores lamp")
sun.kelvin_from_elevation = False

parent = bpy.data.objects['Cube']
parent.location = (10, 4, -2)
parent.rotation_euler.z = 0.7
parent.scale = (2, 1, 3)
a.parent = parent
a.matrix_parent_inverse = Matrix.Translation(Vector((1, 2, 3)))
a.lm_place_enable = True
a.lm_place_offset = 0.25
ctx.view_layer.update()
place = m.LM_OT_place_light
fake = SimpleNamespace(_obj=a, _following=True, _free_dist=3, _set_status=lambda *args: None)
fake._set_world_position = lambda v: place._set_world_position(fake, v)
fake._remember_run = lambda: place._remember_run(fake)
hit = Vector((1, 2, 3))
normal = Vector((0, 0, 1))
view = SimpleNamespace(region=True, region_data=True, evaluated_depsgraph_get=lambda: None,
                       scene=SimpleNamespace(ray_cast=lambda *args: (True, hit, normal)))
with patch.object(view3d_utils, 'region_2d_to_origin_3d', return_value=Vector((0, 0, 0))), \
     patch.object(view3d_utils, 'region_2d_to_vector_3d', return_value=normal):
    place._move_to_ray(fake, view, (0, 0))
    ctx.view_layer.update()
    check((a.matrix_world.translation - normal * 3).length < 0.0001, "parented free placement")
    place._move_to_ray(fake, view, (0, 0), snap=True)
    ctx.view_layer.update()
    check((a.matrix_world.translation - hit - normal * 0.25).length < 0.0001, "parented Alt offset")
event = SimpleNamespace(type='G', value='PRESS')
place.modal(fake, ctx, event)
check(not fake._following, "G commits")
place.modal(fake, ctx, event)
check(fake._following, "G restarts")
previous = a.location.copy()
a.location.x += 8
event.type = 'ESC'
place.modal(fake, ctx, event)
check(not fake._following and (a.location - previous).length < 0.0001, "Esc restores local position")
a.lm_place_enable = False

rig = bpy.data.collections.new("TestRig")
scene.collection.children.link(rig)
rig["lm_rig_id"] = "fixture"
scene.lm_presets.rig = rig
first = light("Pivot", rig)
other = light("Orbit", rig)
for ob in (first, other):
    ob["lm_preset"] = "fixture"
    ob["lm_member_id"] = ob.name
first.location = (10, 0, 0)
other.location = (12, 0, 0)
ctx.view_layer.update()
scene.lm_presets.preset_rotation_z = math.pi / 2
check((first.location - Vector((10, 0, 0))).length < 0.001 and
      (other.location - Vector((10, 2, 0))).length < 0.001, "off-origin orbit")
scene.lm_presets.preset_rotation_z = 0
check((other.location - Vector((12, 0, 0))).length < 0.001, "pivot reset")
ops.solo_light(light_name=first.name)
ops.clear_lights()
check(not b.hide_render, "preset removal restores solo")
for key in ("hdri", "ies", "gobos", "presets"):
    m._remember_folder(key, str(root))
    m._remember_folder(key, str(root / "missing"))
    check(m._config_folders()[key] == str(root), "last valid " + key)
cfg = root / "config.json"
data = json.loads(cfg.read_text())
data["last_folders"]["ies"] = "parallel"
cfg.write_text(json.dumps(data))
m._remember_folder("hdri", str(root))
check(m._config_folders()["ies"] == "parallel", "preserve parallel change")
with patch.object(os, "replace", side_effect=OSError("test")):
    m._remember_folder("ies", str(root))
check(json.loads(cfg.read_text()) == data, "atomic failure keeps file")

uc = m.update_checker
prefs = uc._prefs()
with patch.object(uc, "_fetch_latest") as fetch:
    uc.start_check()
    uc.start_check(silent=True)
    check(not fetch.called and not prefs.update_checking and not uc._busy, "offline blocked")
timers = bpy.app.timers
online = SimpleNamespace(app=SimpleNamespace(online_access=True, timers=timers), context=ctx)
for fail in (False, True):
    with patch.object(uc, "bpy", online), patch.object(uc, "_write_stamp"), \
         patch.object(uc, "_fetch_latest", return_value=("v3.5.4", ""), side_effect=OSError("test") if fail else None):
        uc.start_check()
        poll = uc._pending
        timers.unregister(poll)
        for _ in range(100):
            if poll() is None:
                break
            time.sleep(0.01)
        check(not prefs.update_checking and not uc._busy and
              prefs.update_result.startswith("Check failed" if fail else "Up to date"), "update result " + str(fail))
bpy.ops.wm.read_homefile(use_empty=True)
check(timers.is_registered(uc._auto_tick), "New retains timer")
with patch.object(uc, "bpy", online), patch.object(uc, "_fetch_latest", return_value=("v3.5.4", "")):
    uc.start_check()
    poll = uc._pending
uc.unregister()
check(poll and not timers.is_registered(poll) and not timers.is_registered(uc._auto_tick)
          and not uc._busy, "disable cancels timers")
uc.register()
print("FUNCTIONAL PASS", count, bpy.app.version_string, flush=True)
