"""Run in a disposable factory Blender profile with LAMPOCHKA on the extension path."""
import os
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import addon_utils
import bpy

assert bpy.app.background and not bpy.data.filepath
m = addon_utils.enable("bl_ext.user_default.lampochka", default_set=True, persistent=True)
assert m._ADDON_VERSION == "3.5.4"
ctx = bpy.context
scene = ctx.scene
ops = bpy.ops.light_manager
root = Path(tempfile.mkdtemp())
m._config_path = lambda: str(root / "config.json")
m._config_cache = {}
count = 0


def check(ok, label):
    global count
    assert ok, label
    count += 1
    print("PASS", label, flush=True)


def rejected(fn):
    try:
        return fn() == {'CANCELLED'}
    except RuntimeError as err:
        return "Error:" in str(err)


def graph(tree):
    return ({n.name for n in tree.nodes},
            {(e.from_node.name, e.from_socket.identifier, e.to_node.name,
              e.to_socket.identifier) for e in tree.links})


lamp = bpy.data.objects["Light"]
ctx.view_layer.objects.active = lamp
other = lamp.copy()
other.data = lamp.data.copy()
scene.collection.objects.link(other)
other.name = "SettingsTarget"
ctx.view_layer.update()
ops.toggle_settings(light_name=other.name)
ops.duplicate_light(light_name=other.name)
check(ctx.active_object.name.startswith("SettingsTarget_copy"), "duplicate target")
ctx.view_layer.objects.active = lamp
ops.delete_light(light_name=other.name)
check("Light" in scene.objects and "SettingsTarget" not in scene.objects, "delete target")
check(ops.delete_light(light_name="absent") == {'CANCELLED'} and "Light" in scene.objects,
      "missing target cannot fall back to active")

world = scene.world
world.use_nodes = True
nt = world.node_tree
bg = next(n for n in nt.nodes if n.type == 'BACKGROUND')
bg.inputs['Strength'].default_value = 7
sky = nt.nodes.new("ShaderNodeTexSky")
nt.links.new(sky.outputs[0], bg.inputs['Color'])
nt.nodes.new("ShaderNodeTexEnvironment").name = "LM Environment"
nt.nodes.new("ShaderNodeMapping").name = "HDRI Mapping"
original = graph(nt)
img = bpy.data.images.new("Safety", 8, 8)
img.filepath_raw = str(root / "safety.exr")
img.file_format = "OPEN_EXR"
img.save()
ops.hdri_clear()
check(graph(nt) == original, "unmanaged World unchanged")
for i in range(2):
    m._hdri_apply_image(ctx, img.filepath_raw)
    scene.lm_hdri.hide_from_camera = True
    scene.lm_hdri.hide_from_camera = False
    scene.lm_hdri.power = 2
ops.hdri_clear()
check(graph(nt) == original and bg.inputs['Strength'].default_value == 7, "World graph restored")
second = bpy.data.scenes.new("Other")
second.world = world
m._hdri_apply_image(ctx, img.filepath_raw)
check(scene.world != second.world and graph(nt) == original, "shared World isolated")
ops.hdri_clear()

lamp.data.use_nodes = True
instance = lamp.copy()
scene.collection.objects.link(instance)
lamp.lm_use_temperature = True
check(instance.data != lamp.data, "shared Light isolated")
lamp.lm_use_temperature = False
second.collection.objects.link(instance)
check(ops.delete_light(light_name=instance.name) == {'CANCELLED'} and instance.name in second.objects,
      "cross-scene delete refused")
second.collection.objects.unlink(instance)
tree = lamp.data.node_tree
em = next(n for n in tree.nodes if n.type == "EMISSION")
bb = tree.nodes.new("ShaderNodeBlackbody")
bb.name = m.LM_BB_NODE
bb.inputs[0].default_value = 4000
lamp.lm_use_temperature = True
lamp.lm_temperature = 2500
lamp.lm_use_temperature = False
check(bb.inputs[0].default_value == 4000, "foreign Blackbody unchanged")
tree.nodes.new("ShaderNodeTexIES").name = "LM IES"
tree.links.new(tree.nodes.new("ShaderNodeValue").outputs[0], em.inputs['Strength'])
tree.links.new(bb.outputs[0], em.inputs['Color'])
tree.nodes.new("ShaderNodeTexImage").name = m.LM_GOBO_IMAGE
before = graph(tree)
for i in range(2):
    m._lm_apply_ies(lamp.data, str(root / "test.ies"))
    m._gobo_apply_image(ctx, img.filepath_raw)
ops.ies_remove()
ops.gobo_remove()
check(graph(tree) == before, "IES and Gobo restore both original links")
tree.nodes.remove(em)
before = graph(tree)
check(m._lm_apply_ies(lamp.data, 'unused') is False and graph(tree) == before, "custom IES refused")
check(m._gobo_apply_image(ctx, img.filepath_raw) == {'CANCELLED'} and graph(tree) == before,
      "custom Gobo refused")

cube = bpy.data.objects["Cube"]
foreign = bpy.data.collections.new("Presets")
second.collection.children.link(foreign)
foreign.objects.link(cube)
holder = m._linking_holder(lamp)
holder.receiver_collection = foreign
ops.link_clear()
check(holder.receiver_collection is None and cube.name in foreign.objects, "shared linking detached")
for source in (None, foreign):
    holder.receiver_collection = source
    snap = m._linking_snapshot(lamp)
    obj = SimpleNamespace(_light=lamp, _which="receiver", _snapshot=snap,
                          _set_status=lambda *args: None)
    click = SimpleNamespace(type="LEFTMOUSE", value="PRESS", mouse_region_x=0, mouse_region_y=0)
    with patch.object(m, "_viewport_ray", return_value=(None, None, cube)):
        m.LM_OT_link_pick.modal(obj, ctx, click)
    check(holder.receiver_collection != source and cube.name in foreign.objects, "edit private copy")
    m.LM_OT_link_pick.modal(obj, ctx, SimpleNamespace(type="ESC", value="PRESS"))
    check(holder.receiver_collection == source, "Esc restores exact collection")
holder.receiver_collection = None
check(not ops.clear_lights.poll(), "foreign Presets excluded")

p = scene.lm_presets
base = root / "library"
base.mkdir()
p.preset_folder = str(base)
p.preset_name = "Locked"
locked = base / "Locked.blend"
locked.write_bytes(b"keep")
check(rejected(ops.preset_save) and locked.read_bytes() == b"keep", "Save Setup refuses overwrite")
locked.unlink()
p.preset_name = "Fixture"
check(ops.preset_save() == {'FINISHED'}, "Save Setup new library")
fixture = base / "Fixture.blend"
personal = base / "Personal"
personal.mkdir()
(personal / "note").write_text("keep")
archive = root / "Kit.zip"
with zipfile.ZipFile(archive, "w") as z:
    z.write(fixture, "library/fixture.blend")
try:
    m._install_package(str(archive), str(base), "Personal")
    raise AssertionError("unmanaged folder accepted")
except ValueError:
    check((personal / "note").exists(), "unmanaged install refused")
check(ops.preset_install_zip(directory=str(root), files=[{"name": "Kit.zip"}]) == {'FINISHED'}
      and (base / "Kit/fixture.blend").exists(), "ZIP operator")
bad = root / "bad.zip"
bad.write_bytes(b"invalid")
try:
    m._install_package(str(bad), str(base), "Kit")
    raise AssertionError("invalid ZIP accepted")
except zipfile.BadZipFile:
    check((base / "Kit/fixture.blend").read_bytes() == fixture.read_bytes(), "bad ZIP kept original")
rename = os.rename


def fail_commit(src, dest):
    if Path(src).name == "payload":
        raise OSError("simulated commit failure")
    rename(src, dest)


with patch.object(os, "rename", fail_commit):
    try:
        m._install_package(str(archive), str(base), "Kit")
        raise AssertionError("commit should fail")
    except OSError:
        check((base / "Kit/fixture.blend").exists(), "rollback on rename failure")
m._install_package(str(archive), str(base), "Kit")
ops.preset_package_remove_all()
check(len(list(base.glob(".lm-recovery-*/fixture.blend"))) == 2 and (personal / "note").exists(),
      "reinstall and removal recoverable")
check(len(m._scan_presets_catalog(str(base))) == 1, "recovery folders excluded")
m._presets_pcoll = SimpleNamespace(clear=lambda: None)
m._invalidate_preset_cache()
items = m.preset_enum_items(p, ctx)
p.selected_preset = items[0][0]
old = p.rig
check(old and old != foreign and cube.name in foreign.objects, "scene-local preset ownership")
report = lambda *args: None
with patch.object(m, "_load_collection_from_blend", return_value=None):
    check(not m._apply_setup_collection(ctx, report) and p.rig == old, "load failure keeps rig")
with patch.object(m, "_missing_preset_images", side_effect=ValueError("test")):
    check(not m._apply_setup_collection(ctx, report) and p.rig == old, "late failure keeps rig")
check(m._apply_setup_collection(ctx, report) and cube.name in foreign.objects, "successful replacement")
duplicate = p.rig.objects[0].copy()
duplicate.data = duplicate.data.copy()
p.rig.objects.link(duplicate)
check(not ops.clear_lights.poll(), "copied ownership token rejected")
bpy.data.objects.remove(duplicate, do_unlink=True)
p.rig.objects.link(cube)
check(not ops.clear_lights.poll() and not m._apply_setup_collection(ctx, report), "mixed rig protected")
p.rig.objects.unlink(cube)
second.collection.children.link(p.rig)
check(not ops.clear_lights.poll(), "shared rig protected")
second.collection.children.unlink(p.rig)
check(ops.clear_lights() == {'FINISHED'} and cube.name in foreign.objects, "clear private rig only")
check(m._apply_setup_collection(ctx, report), "fresh rig")
kept = p.rig
ops.detach_preset()
check(p.rig is None and kept.name in scene.collection.children and not ops.clear_lights.poll(),
      "detach keeps rig")
print("SAFETY PASS", count, bpy.app.version_string, flush=True)
