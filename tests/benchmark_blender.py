"""Run in a disposable background profile. Pass -- <PLS folder> <one-light fixture folder>."""
import json
import os
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import addon_utils
import bpy

assert bpy.app.background and not bpy.data.filepath
root = tempfile.mkdtemp()
os.environ["APPDATA"] = root
m = addon_utils.enable("bl_ext.user_default.lampochka", default_set=True, persistent=True)
m._config_path = lambda: os.path.join(root, "memory.json")
m._config_cache = {}
pls, fixture = sys.argv[sys.argv.index("--") + 1:]
ctx = bpy.context
s = ctx.scene
ctx.view_layer.objects.active = bpy.data.objects["Light"]
p = s.lm_presets
s.lm_hdri.hdri_folder = s.lm_ies.ies_folder = s.lm_gobo.gobo_folder = p.preset_folder = root
metrics = dict(version=m._ADDON_VERSION, blender=bpy.app.version_string)


def measure(fn, repetitions=30):
    samples = []
    for _ in range(repetitions):
        start = time.perf_counter_ns()
        fn()
        samples.append((time.perf_counter_ns() - start) / 1e6)
    return round(statistics.median(samples), 5)


class Preview:
    def clear(self):
        pass

    def load(self, *args):
        return SimpleNamespace(icon_id=1)


m._presets_pcoll = Preview()
m._invalidate_preset_cache()
with patch.object(os, "walk", wraps=os.walk) as walk:
    metrics["empty100"] = measure(lambda: [m.preset_enum_items(p, ctx) for _ in range(100)], 1)
    metrics["empty_walks"] = walk.call_count
metrics["first"] = measure(lambda: m._scan_presets_catalog(pls), 1)
with patch.object(m, "_blend_collection_names", wraps=m._blend_collection_names) as reader:
    metrics["scan"] = measure(lambda: m._scan_presets_catalog(pls), 7)
    metrics["reads7"] = reader.call_count
p.preset_folder = pls


def rebuild():
    m._invalidate_preset_cache()
    assert len(m.preset_enum_items(p, ctx)) == 180


rebuild()
metrics["rebuild"] = measure(rebuild, 7)
p.preset_folder = fixture
m._invalidate_preset_cache()
items = m.preset_enum_items(p, ctx)
p.selected_preset = items[0][0]
assert p.rig


def apply():
    assert m._apply_setup_collection(ctx, lambda *args: None)


def unused():
    return sum(ob.users == 0 for ob in bpy.data.lights)


initial = unused()
metrics["apply"] = measure(apply, 100)
metrics["unused100"] = unused() - initial
bpy.ops.light_manager.clear_lights()
p.preset_folder = root
ctx.view_layer.update()
for size in [2, 1000, 5000, 10000]:
    for _ in range(size - len(s.objects)):
        s.collection.objects.link(bpy.data.objects.new("Empty", None))
    ctx.view_layer.update()
    m.sync_handler(s)
    metrics["sync" + str(size)] = measure(lambda: m.sync_handler(s))
    if size == 10000:
        with patch.object(os.path, "isdir", wraps=os.path.isdir) as probe:
            m.sync_handler(s)
            metrics["isdir"] = probe.call_count
        metrics["batch"] = measure(lambda: m._batch_lights(ctx))

        def move():
            ctx.active_object.location.x += 0.001
            ctx.view_layer.update()

        metrics["move"] = measure(move)
print("BENCH", json.dumps(metrics), flush=True)
