"""Exercise cache invalidation in an isolated background Blender instance."""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import bpy
import addon_utils

assert bpy.app.background and not bpy.data.filepath
root = Path(tempfile.mkdtemp())
os.environ["APPDATA"] = str(root)
m = addon_utils.enable("bl_ext.user_default.lampochka", default_set=True, persistent=True)
assert m._ADDON_VERSION == "3.5.4"
ctx = bpy.context
s = ctx.scene
ops = bpy.ops.light_manager
count = 0


def check(ok, label):
    global count
    assert ok, label
    count += 1
    print("PASS", label, flush=True)


class Icons(dict):
    loads = 0

    def load(self, name, path, kind):
        self.loads += 1
        self[name] = self
        self.icon_id = self.loads
        return self


def drain():
    for _ in range(500):
        if not m._jobs:
            return
        m._step_jobs()
    raise AssertionError("timer did not finish")


def refresh_watch():
    m._next_watch = 0
    for _ in range(500):
        m._watch(time.monotonic())
        if not m._pending_watch:
            break
    drain()


def bump(path):
    stamp = path.stat().st_mtime_ns + 2000000000
    os.utime(path, ns=(stamp, stamp))


a = bpy.data.objects["Light"]
ctx.view_layer.objects.active = a
ctx.view_layer.update()
m.sync_handler(s)
with patch.object(m, "get_scene_lights", wraps=m.get_scene_lights) as full, \
     patch.object(os.path, "isdir", wraps=os.path.isdir) as probe:
    for _ in range(20):
        a.location.z += 0.01
        ctx.view_layer.update()
    check(full.call_count == 0 and probe.call_count == 0, "transform skips collection and folder scans")


def mirrored(ob):
    return ob.name in s.lm_settings.lights_slots


b = bpy.data.objects.new("Instance", a.data)
s.collection.objects.link(b)
ctx.view_layer.update()
check(mirrored(b), "linked duplicate appears")
b.name = "Renamed"
ctx.view_layer.update()
check(mirrored(b), "rename updates slots")
s.collection.objects.unlink(b)
ctx.view_layer.update()
check(not mirrored(b), "unlinked light disappears")
s.collection.objects.link(b)
ctx.view_layer.update()
check(mirrored(b), "linked light returns")
bpy.data.objects.remove(b, do_unlink=True)
ctx.view_layer.update()
check(len(s.lm_settings.lights_slots) == 1, "external delete")
for event in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
    check(m._reset_light_cache in event, "history handler registered")
    m._reset_light_cache()
    m.sync_handler(s)
    check(mirrored(a), "history resync")

fixture = root / "fixture"
fixture.mkdir()
p = s.lm_presets
p.preset_folder = str(fixture)
p.preset_name = "Sample"
ops.preset_save()
source = fixture / "Sample.blend"
for kind in m._BROWSERS:
    setattr(m, "_" + kind + "_pcoll", Icons())

with patch.object(m, "_interactive", return_value=True):
    for kind, suffix in (("ies", ".ies"), ("gobo", ".png"), ("hdri", ".exr"), ("presets", ".blend")):
        folder = root / kind
        folder.mkdir()
        group, prop = m._BROWSERS[kind]
        owner = getattr(s, group)
        setattr(owner, prop, str(folder))
        with patch.object(m, "_library_steps", wraps=m._library_steps) as builds:
            items = m._browser(kind, str(folder))
            check(kind in m._jobs and not items, "deferred " + kind)
            drain()
            for _ in range(100):
                m._browser(kind, str(folder))
            check(builds.call_count == 1, "empty cached " + kind)
        sub = folder
        if kind in ("hdri", "presets"):
            sub = folder / "Nested"
            sub.mkdir()
        old = sub / ("B" + suffix)
        if kind == "presets":
            shutil.copyfile(source, old)
        else:
            old.write_bytes(b"fixture")
        bump(folder)
        refresh_watch()
        check(len(items) == 1, "new asset " + kind)
        number = items[0][4]
        if kind == "presets":
            p.selected_preset = items[0][0]
            check(p.rig is not None, "async preset apply")
        if kind == "ies":
            owner.selected_ies = items[0][0]
        new = sub / ("A" + suffix)
        shutil.copyfile(old, new)
        bump(sub)
        refresh_watch()
        check(len(items) == 2 and items[1][4] == number, "stable id " + kind)
        if kind == "presets":
            check(m._selected_setup(p)["blend"] == str(old), "selection survives insertion")
            with patch.object(m, "_blend_collection_names", wraps=m._blend_collection_names) as read:
                bump(new)
                refresh_watch()
                check(read.call_count == 1, "only changed blend read")
        if kind == "ies":
            check(owner.selected_ies == str(old), "IES selection survives insertion")
        icons = getattr(m, "_" + kind + "_pcoll")
        loads = icons.loads
        with patch.object(m, "_blend_collection_names", wraps=m._blend_collection_names) as read:
            ops.refresh_library(kind=kind)
            drain()
            if kind == "presets":
                check(read.call_count == 2, "manual refresh bypasses unchanged file metadata")
        check(icons.loads == loads, "reuse previews " + kind)
        new.unlink()
        bump(sub)
        refresh_watch()
        check(len(items) == 1 and len(icons) <= 1, "remove asset " + kind)
    ops.refresh_library(kind='presets')
    p.preset_folder = str(fixture)
    m.preset_enum_items(p, ctx)
    drain()
    check(len(m._presets_catalog) == 1 and m._presets_catalog[0]["blend"] == str(source),
          "cancel stale job")
ops.clear_lights()
foreign = bpy.data.meshes.new("Foreign")
original = bpy.data.materials.new("Keep")
coll = bpy.data.collections.new("Fixture")
mesh = bpy.data.meshes.new("Owned")
mesh.materials.append(original)
obj = bpy.data.objects.new("FixtureMesh", mesh)
coll.objects.link(obj)
bpy.data.libraries.write(str(fixture / "Mesh.blend"), {coll})
m._invalidate_preset_cache()
m.preset_enum_items(p, ctx)
idx = next(i for i, e in enumerate(m._presets_catalog) if e["collection"] == "Fixture")
p.selected_preset = str(idx)
owned = p.rig.objects[0].data
keep = bpy.data.objects.new("KeepCopy", owned)
s.collection.objects.link(keep)
ops.clear_lights()
check(keep.data == owned and foreign.name in bpy.data.meshes, "keep referenced and unrelated unused data")
m._reset_browsers()
check(not m._jobs and not m._snapshots and not m._presets_enum_cache, "reset clears pending work")
print("CACHE PASS", count, bpy.app.version_string, flush=True)
