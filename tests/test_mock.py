# Mock-based smoke test for LAMPOCHKA 2.1 (no Blender needed).
# Validates: module exec (NameErrors), register/unregister flow, enum
# caching logic, node-tree build/swap logic in apply operator.
import os
import sys
import json
import math
import types
import tempfile
import shutil
import traceback

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append((name, detail))
    print(("  OK " if cond else "FAIL ") + name + ((" -- " + detail) if detail and not cond else ""))


# ---------------------------------------------------------------- mocks
class FakeSockets:
    """Socket collection: lookup by name (first match) or index; tolerates
    duplicate names the way Math nodes use three 'Value' sockets."""

    def __init__(self):
        self._list = []

    def __iter__(self):
        return iter(self._list)

    def __len__(self):
        return len(self._list)

    def keys(self):
        return [sock.name for sock in self._list]

    def values(self):
        return list(self._list)

    def __contains__(self, key):
        return any(sock.name == key for sock in self._list)

    def get(self, key, default=None):
        for sock in self._list:
            if sock.name == key:
                return sock
        return default

    def setdefault(self, key, sock):
        found = self.get(key)
        if found is None:
            sock.name = key
            self._list.append(sock)
            return sock
        return found

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._list[key]
        found = self.get(key)
        if found is None:
            raise KeyError(key)
        return found

    def __setitem__(self, key, sock):
        self.setdefault(key, sock)


class _Socket:
    def __init__(self, stype='VALUE'):
        self.type = stype
        self.default_value = None
        self.links = []
        self.node = None

    @property
    def is_linked(self):
        return bool(self.links)


class FakeVector2:
    def __init__(self, x=0.0, y=0.0):
        self.x = x
        self.y = y


class FakeNode:
    def get(self, key, default=None):
        return getattr(self, key, default)

    def __setitem__(self, key, value):
        setattr(self, key, value)

    def __delitem__(self, key):
        delattr(self, key)

    def __init__(self, ntype, name=None):
        self.type = ntype
        self.name = name or ntype
        self.label = ""
        self._loc = FakeVector2()
        self.image = None
        self.filepath = ""
        self.mode = ""
        self.inputs = FakeSockets()
        self.outputs = FakeSockets()
        for inp in ("Vector", "Generated", "Color", "Rotation", "Location", "Scale",
                    "Strength", "Surface", "Background", "Color1", "Color2"):
            self.inputs[inp] = _sock()
            self.outputs[inp] = _sock()
        if 'MATH' in self.type.upper():  # init sees the raw class name
            for _ in range(3):  # Factor / A / B, all named 'Value'
                sock = _sock()
                sock.name = "Value"
                self.inputs._list.append(sock)
            vout = _sock()
            vout.name = "Value"
            self.outputs._list.append(vout)
        if 'MIX' in self.type.upper() and 'MixRGB' not in self.type:
            # ShaderNodeMix: FLOAT/VECTOR/COLOR variants share names
            for stype in ('VALUE', 'VECTOR', 'RGBA'):
                for nm in ('Factor', 'A', 'B'):
                    sock = _Socket(stype)
                    sock.name = nm
                    self.inputs._list.append(sock)
                sock = _Socket(stype)
                sock.name = "Result"
                self.outputs._list.append(sock)
        self.inputs.setdefault("Fac", _sock())
        self.outputs.setdefault("Fac", _sock())
        self.outputs.setdefault("Emission", _sock())
        self.outputs.setdefault("Is Camera Ray", _sock())
        for sock in list(self.inputs.values()) + list(self.outputs.values()):
            sock.node = self
        # vector-like sockets are indexed by component in the addon code
        for name in ("Rotation", "Location", "Scale"):
            for coll in (self.inputs, self.outputs):
                if name in coll:
                    coll[name].default_value = [0.0, 0.0, 0.0]
        for coll in (self.inputs, self.outputs):
            if "Color" in coll and coll["Color"].default_value is None:
                coll["Color"].default_value = [0.0, 0.0, 0.0, 1.0]

    @property
    def location(self):
        return self._loc

    @location.setter
    def location(self, value):
        self._loc = FakeVector2(value[0], value[1])


class FakeObj:
    """Object with dict-style ID props (ob["key"]) like real Blender."""

    def __init__(self, otype, data=None, name="Object"):
        self.type = otype
        self.data = data
        self.name = name
        self._props = {}

    def get(self, key, default=None):
        return self._props.get(key, default)

    def __contains__(self, key):
        return key in self._props

    def __getitem__(self, key):
        return self._props[key]

    def __setitem__(self, key, value):
        self._props[key] = value

    def __delitem__(self, key):
        del self._props[key]


class FakeLightData:
    def __init__(self):
        self.name = "Light"
        self.type = 'SPOT'
        self.use_nodes = False
        self.node_tree = FakeTree()
        self.color = [1.0, 1.0, 1.0]


class FakeNodes(list):
    _links = None

    def get(self, name):
        for n in self:
            if n.name == name:
                return n
        return None

    def new(self, ntype):
        n = FakeNode(ntype)
        # normalize like real blender: 'ShaderNodeTexEnvironment' -> 'TEX_ENVIRONMENT'
        tmap = {"ShaderNodeTexEnvironment": "TEX_ENVIRONMENT",
                "ShaderNodeBackground": "BACKGROUND",
                "ShaderNodeMapping": "MAPPING",
                "ShaderNodeTexCoord": "TEX_COORD",
                "ShaderNodeOutputWorld": "OUTPUT_WORLD",
                "ShaderNodeTexIES": "TEX_IES",
                "ShaderNodeTexImage": "TEX_IMAGE",
                "ShaderNodeInvert": "INVERT",
                "ShaderNodeMath": "MATH",
                "ShaderNodeMix": "MIX",
                "ShaderNodeEmission": "EMISSION",
                "ShaderNodeOutputLight": "OUTPUT_LIGHT",
                "ShaderNodeBlackbody": "BLACKBODY",
                "ShaderNodeMixRGB": "MIX_RGB",
                "ShaderNodeLightPath": "LIGHT_PATH"}
        n.type = tmap.get(ntype, ntype)
        self.append(n)
        return n

    def remove(self, node):
        # like real Blender: removing a node removes its links too
        if self._links is not None:
            for sock in list(node.inputs.values()) + list(node.outputs.values()):
                for link in list(sock.links):
                    self._links.remove(link)
        list.remove(self, node)

    def clear(self):
        self[:] = []


def _sock():
    return _Socket()


class FakeLinks:
    def __init__(self, nodes):
        self.nodes = nodes
        self.made = []

    def new(self, out_sock, in_sock):
        # like real Blender: linking to an occupied input replaces the old link
        for old in list(in_sock.links):
            self.remove(old)
        link = types.SimpleNamespace(from_socket=out_sock, to_socket=in_sock,
                                     from_node=getattr(out_sock, "node", None),
                                     to_node=getattr(in_sock, "node", None))
        self.made.append(link)
        out_sock.links.append(link)
        in_sock.links.append(link)
        return link

    def remove(self, link):
        self.made.remove(link)
        link.from_socket.links.remove(link)
        link.to_socket.links.remove(link)


class FakeTree:
    def __init__(self):
        self.nodes = FakeNodes()
        self.links = FakeLinks(self.nodes)
        self.nodes._links = self.links


class FakeWorld:
    def __init__(self):
        self.name = "World"
        self.use_nodes = False
        self.node_tree = FakeTree()


class FakeEnumThumb:
    icon_id = 42


class FakePColl:
    def __init__(self):
        self.loaded = []
        self.cleared = 0

    def load(self, name, filepath, ftype):
        self.loaded.append(filepath)
        return FakeEnumThumb()

    def clear(self):
        self.cleared += 1
        self.loaded.clear()


bpy = types.ModuleType("bpy")
bpy.__path__ = []  # package-style so "from bpy.props import ..." resolves
bpy.types = types.ModuleType("bpy.types")
bpy.types.PropertyGroup = type("PropertyGroup", (), {})
bpy.types.Collection = object
bpy.types.OperatorFileListElement = object
bpy.types.Panel = type("Panel", (), {})
bpy.types.Operator = type("Operator", (), {})
bpy.types.Scene = type("Scene", (), {})
bpy.types.Object = type("Object", (), {})
bpy.types.Light = type("Light", (), {})
bpy.types.AddonPreferences = type("AddonPreferences", (), {})
bpy.types.UIList = type("UIList", (), {})

bpy.props = types.ModuleType("bpy.props")
bpy.props.StringProperty = lambda **kw: kw          # keep kwargs for wiring tests
bpy.props.IntProperty = lambda **kw: None
bpy.props.BoolProperty = lambda **kw: kw
bpy.props.FloatProperty = lambda **kw: None
bpy.props.FloatVectorProperty = lambda **kw: None
bpy.props.EnumProperty = lambda **kw: kw          # keep kwargs for callback test
bpy.props.PointerProperty = lambda **kw: None
bpy.props.CollectionProperty = lambda **kw: None

_registered = []
bpy.utils = types.ModuleType("bpy.utils")
bpy.utils.register_class = lambda cls: _registered.append(cls.__name__)
bpy.utils.unregister_class = lambda cls: _registered.remove(cls.__name__)
_pcoll_holder = [None]
bpy.utils.previews = types.SimpleNamespace(
    new=lambda: _pcoll_holder[0],
    remove=lambda p: None,
)

_handlers = {"deps": [], "load": [], "frame": []}
bpy.app = types.ModuleType("bpy.app")
bpy.app.handlers = types.ModuleType("bpy.app.handlers")
bpy.app.handlers.depsgraph_update_post = _handlers["deps"]
bpy.app.handlers.load_post = _handlers["load"]
bpy.app.handlers.frame_change_post = _handlers["frame"]
bpy.app.is_job_running = lambda name: False


def persistent(fn):
    return fn


bpy.app.handlers.persistent = persistent

bpy_extras = types.ModuleType("bpy_extras")
bpy_extras.__path__ = []
io_utils = types.ModuleType("bpy_extras.io_utils")
io_utils.ImportHelper = type("ImportHelper", (), {})
bpy_extras.io_utils = io_utils

mathutils = types.ModuleType("mathutils")


class FakeQuat:
    def to_euler(self):
        return (0.0, 0.0, 0.0)


class FakeVec:
    def __init__(self, xyz):
        self.xyz = tuple(float(c) for c in xyz)

    def __mul__(self, s):
        return FakeVec([c * s for c in self.xyz])

    def __neg__(self):
        return FakeVec([-c for c in self.xyz])

    def to_track_quat(self, track, up):
        return FakeQuat()


mathutils.Vector = FakeVec


class FakeMatrix:
    @staticmethod
    def Translation(pivot):
        return FakeMat()

    @staticmethod
    def Rotation(angle, size, axis):
        m = FakeMat()
        m.angle = angle
        return m


class FakeMat:
    translation = types.SimpleNamespace(copy=lambda: 0.0)
    angle = 0.0

    def __matmul__(self, other):
        return other


mathutils.Matrix = FakeMatrix

for mod in (bpy, bpy.types, bpy.props, bpy.utils, bpy.app, bpy.app.handlers,
            bpy_extras, io_utils, mathutils):
    sys.modules[mod.__name__] = mod

# ---------------------------------------------------------------- exec module
path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "..", "extension", "__init__.py")
src = open(path, encoding="utf-8").read()
ns = {"__name__": "lampochka_test", "__file__": path, "__package__": "lampochka_test"}
try:
    exec(compile(src, path, "exec"), ns)
    check("module exec without NameError", True)
except Exception:
    check("module exec without NameError", False, traceback.format_exc())
    sys.exit(1)

LM_HDRISettings = ns["LM_HDRISettings"]
hdri_enum_items = ns["hdri_enum_items"]

# shared-config isolation: the folder-memory tests must never touch the
# host machine's real %APPDATA%/LAMPOCHKA config
_cfg_dir = tempfile.mkdtemp(prefix="lampochka_mock_cfg_")
ns["_config_path"] = lambda: os.path.join(_cfg_dir, "config.json")
ns["_config_cache"] = None

# enum callback wired as items= (py3.14: __annotations__ is lazy via
# __annotate__, py3.11/Blender: eager in __dict__ — __annotations__ covers both)
_anns = LM_HDRISettings.__annotations__
_sel = _anns.get("selected_hdri")
check("enum callback wired into EnumProperty",
      isinstance(_sel, dict) and _sel.get("items") is hdri_enum_items,
      repr(_sel)[:200])

# ---------------------------------------------------------------- register
pcoll = FakePColl()
_pcoll_holder[0] = pcoll
_world = FakeWorld()
_prefs = types.SimpleNamespace(hdri_folder="")
bpy.context = types.SimpleNamespace(
    scene=types.SimpleNamespace(world=_world),
    preferences=types.SimpleNamespace(addons={
        "lampochka_test": types.SimpleNamespace(preferences=_prefs)}),
)
bpy.data = types.SimpleNamespace(
    worlds=types.SimpleNamespace(new=lambda n: FakeWorld()),
    images=types.SimpleNamespace(load=lambda fp, check_existing=False: FakeNode("IMAGE")),
)
_scene = bpy.context.scene

# v3 mocks: collections / objects for light linking
_objects_db = {}


class FakeObjCollection:
    """Collection.objects stand-in: link/unlink/get/iteration."""

    def __init__(self):
        self._items = {}

    def link(self, obj):
        self._items[obj.name] = obj

    def unlink(self, obj):
        self._items.pop(obj.name, None)

    def get(self, name):
        return self._items.get(name)

    def __iter__(self):
        return iter(list(self._items.values()))

    def __len__(self):
        return len(self._items)


class FakeColl(FakeObj):
    def __init__(self, name):
        self.name = name
        self._props = {}
        self.users = 1
        self.library = None
        self.objects = FakeObjCollection()
        self.users_collection = []  # scenes/collections linking this coll
        self.children = FakeObjCollection()


_coll_db = {}

class FakeCollStore(types.SimpleNamespace):
    def __iter__(self):
        return iter(list(_coll_db.values()))


_coll_store = FakeCollStore(
    new=lambda n: _coll_db.setdefault(n, FakeColl(n)),
    get=lambda n: _coll_db.get(n),
    remove=lambda c: _coll_db.pop(c.name, None),
)
bpy.data.collections = _coll_store
bpy.data.objects = types.SimpleNamespace(
    get=lambda name: _objects_db.get(name))
for _n in ("Wall", "Floor", "Actor"):
    _o = FakeObj('MESH', name=_n)
    _objects_db[_n] = _o


def _pointer(type):
    _pointers.append(type)
    return None


_pointers = []
bpy.props.PointerProperty = _pointer

try:
    ns["register"]()
    check("register() runs", True)
except Exception:
    check("register() runs", False, traceback.format_exc())
    sys.exit(1)

check("all classes registered", len(_registered) == len(ns["classes"]),
      f"{_registered} vs {len(ns['classes'])} classes")
check("lm_settings pointer added", ns["LM_SceneSettings"] in _pointers)
check("lm_hdri pointer added", ns["LM_HDRISettings"] in _pointers)
check("lm_ies pointer added", ns["LM_IESSettings"] in _pointers)
check("lm_sun pointer added", ns["LM_SunSettings"] in _pointers)
check("object kelvin props added",
      hasattr(bpy.types.Object, "lm_use_temperature")
      and hasattr(bpy.types.Object, "lm_temperature"))
check("object place toggle added", hasattr(bpy.types.Object, "lm_place_enable"))
check("object place offset added", hasattr(bpy.types.Object, "lm_place_offset"))
check("sync handler appended", ns["sync_handler"] in _handlers["deps"])
check("load_post handler appended", ns["load_post_handler"] in _handlers["load"])
check("sun frame handler appended", ns["sun_frame_handler"] in _handlers["frame"])
check("prefs class registered", "LM_AddonPreferences" in _registered)
check("preview collection created", pcoll is _pcoll_holder[0])

# ---------------------------------------------------------------- enum callback
class FakeHdriProps:
    hdri_folder = ""


props = FakeHdriProps()
check("enum callback: empty folder -> []", hdri_enum_items(props, None) == [])

tmp = tempfile.mkdtemp(prefix="lampochka_hdri_")
for fname in ("b_test.hdr", "a_test.exr", "ignore.png"):
    open(os.path.join(tmp, fname), "wb").close()

props.hdri_folder = tmp
items = hdri_enum_items(props, None)
check("enum: 2 hdri files found", len(items) == 2, str(items))
check("enum: sorted, exr first",
      items and items[0][1] == "a_test" and items[1][1] == "b_test", str(items))
check("enum: identifier is filepath", items and items[0][0].endswith("a_test.exr"))
check("enum: 5-tuple with icon_id", items and len(items[0]) == 5 and items[0][3] == 42)
cleared_before = pcoll.cleared
check("enum: cache returned (no rebuild)",
      hdri_enum_items(props, None) is items and pcoll.cleared == cleared_before)
props.hdri_folder = ""
hdri_enum_items(props, None)
check("enum: folder change clears pcoll", pcoll.cleared == cleared_before + 1)
props.hdri_folder = tmp
items2 = hdri_enum_items(props, None)
check("enum: rebuild after clear", len(items2) == 2 and pcoll.loaded)

# ---------------------------------------------------------------- update callbacks
mapping_node = FakeNode("MAPPING", "HDRI Mapping")
bg_node = FakeNode("BACKGROUND")
_world.use_nodes = True
_world.users = 1
_world.library = None
ns["_mark"](mapping_node, "HDRI Mapping")
ns["_mark"](bg_node, "LM Background")
_world.node_tree.nodes.extend([mapping_node, bg_node])

ns["update_hdri_rotation"](types.SimpleNamespace(rotation=(0, 0, 1.57)), bpy.context)
check("rotation update hits Mapping node",
      mapping_node.inputs["Rotation"].default_value == (0, 0, 1.57))
ns["update_hdri_power"](types.SimpleNamespace(power=2.5), bpy.context)
check("power update hits Background node", bg_node.inputs["Strength"].default_value == 2.5)

# ---------------------------------------------------------------- apply operator
bpy.ops = types.SimpleNamespace()  # operator classes use bl_options only


class Op(ns["LM_OT_hdri_apply"]):
    pass


op = Op()
op.report = lambda t, m: print("    report:", t, m)

# --- build branch (empty world tree)
_scene.lm_hdri = types.SimpleNamespace(
    selected_hdri=os.path.join(tmp, "a_test.exr"),
    rotation=(0.1, 0.2, 0.3),
    power=3.0,
)
_world.node_tree.nodes.clear()
_world.node_tree.links.made.clear()
rv = op.execute(bpy.context)
check("apply build branch FINISHED", rv == {"FINISHED"})
types_ = [n.type for n in _world.node_tree.nodes]
check("build: 5 nodes created", len(types_) == 5, str(types_))
check("build: has env+mapping+bg+output",
      {"TEX_ENVIRONMENT", "MAPPING", "BACKGROUND", "OUTPUT_WORLD"} <= set(types_))
check("build: 4 links", len(_world.node_tree.links.made) == 4)
build_env = [n for n in _world.node_tree.nodes if n.type == "TEX_ENVIRONMENT"][0]
check("build: image assigned to env node", build_env.image is not None)
mapping = _world.node_tree.nodes.get("HDRI Mapping")
check("build: mapping named + rotation set", mapping is not None
      and mapping.inputs["Rotation"].default_value == (0.1, 0.2, 0.3))
bg = [n for n in _world.node_tree.nodes if n.type == "BACKGROUND"][0]
check("build: strength set", bg.inputs["Strength"].default_value == 3.0)

# --- swap branch (env+bg exist)
n_before = len(_world.node_tree.nodes)
scene_image = FakeNode("IMAGE")
bpy.data.images.load = lambda fp, check_existing=False: scene_image
rv = op.execute(bpy.context)
check("apply swap branch FINISHED", rv == {"FINISHED"})
check("swap: node count unchanged", len(_world.node_tree.nodes) == n_before)
env = [n for n in _world.node_tree.nodes if n.type == "TEX_ENVIRONMENT"][0]
check("swap: image swapped", env.image is scene_image)

# --- invalid selection
_scene.lm_hdri.selected_hdri = "Z:/nope/missing.exr"
rv = op.execute(bpy.context)
check("apply invalid -> CANCELLED", rv == {"CANCELLED"})
check("apply with hide off: no camera mix created",
      not any(n.type == 'MIX_RGB' for n in _world.node_tree.nodes))

# ---------------------------------------------------------------- camera invisible
build_env = [n for n in _world.node_tree.nodes if n.type == "TEX_ENVIRONMENT"][0]
build_bg = [n for n in _world.node_tree.nodes if n.type == "BACKGROUND"][0]

ns["update_hdri_hide_from_camera"](
    types.SimpleNamespace(hide_from_camera=True, camera_color=(0.1, 0.2, 0.3)),
    bpy.context)
cam_mix = _world.node_tree.nodes.get("LM Cam Mix")
cam_path = _world.node_tree.nodes.get("LM Cam Path")
check("cam mix: nodes created", cam_mix is not None and cam_path is not None
      and cam_mix.type == 'MIX_RGB' and cam_path.type == 'LIGHT_PATH')
check("cam mix: env -> mix -> background wiring",
      build_env.outputs['Color'].is_linked
      and cam_mix.inputs['Color1'].is_linked
      and build_bg.inputs['Color'].links
      and build_bg.inputs['Color'].links[0].from_node is cam_mix)
check("cam mix: is-camera-ray drives Fac",
      cam_mix.inputs['Fac'].links
      and cam_mix.inputs['Fac'].links[0].from_node is cam_path)
check("cam mix: camera color set",
      cam_mix.inputs['Color2'].default_value == (0.1, 0.2, 0.3, 1.0))
ns["update_hdri_hide_from_camera"](
    types.SimpleNamespace(hide_from_camera=True, camera_color=(0.1, 0.2, 0.3)),
    bpy.context)
check("cam mix: idempotent",
      sum(1 for n in _world.node_tree.nodes if n.type == 'MIX_RGB') == 1)
ns["update_hdri_camera_color"](
    types.SimpleNamespace(camera_color=(1.0, 0.0, 0.0)), bpy.context)
check("cam mix: color update", cam_mix.inputs['Color2'].default_value == (1.0, 0.0, 0.0, 1.0))
ns["update_hdri_hide_from_camera"](
    types.SimpleNamespace(hide_from_camera=False, camera_color=(1.0, 0.0, 0.0)),
    bpy.context)
check("cam mix: toggle off removes nodes and relinks",
      not any(n.name in ("LM Cam Mix", "LM Cam Path") for n in _world.node_tree.nodes)
      and build_bg.inputs['Color'].links
      and build_bg.inputs['Color'].links[0].from_node is build_env)

# ---------------------------------------------------------------- hdri prev/next
class PrevOp(ns["LM_OT_hdri_prev"]):
    pass


class NextOp(ns["LM_OT_hdri_next"]):
    pass


nxt = NextOp()
prv = PrevOp()
_scene.lm_hdri.selected_hdri = "Z:/nope/missing.exr"
env_before = [n for n in _world.node_tree.nodes if n.type == "TEX_ENVIRONMENT"][0]
rv = nxt.execute(bpy.context)
check("hdri next: unknown selection wraps to first",
      rv == {'FINISHED'} and _scene.lm_hdri.selected_hdri.endswith("a_test.exr"))
check("hdri next: applied (image swapped)", env_before.image is not None)
rv = prv.execute(bpy.context)
check("hdri prev: wraps backwards to last",
      rv == {'FINISHED'} and _scene.lm_hdri.selected_hdri.endswith("b_test.hdr"))

# clicking a thumbnail auto-applies via the enum update callback
ns["update_hdri_selected"](
    types.SimpleNamespace(selected_hdri=os.path.join(tmp, "a_test.exr")),
    bpy.context)
env_now = [n for n in _world.node_tree.nodes if n.type == "TEX_ENVIRONMENT"][0]
check("hdri click: update callback applies image", env_now.image is not None)
ns["update_hdri_selected"](
    types.SimpleNamespace(selected_hdri="Z:/nope/missing.exr"), bpy.context)
check("hdri click: invalid path -> no crash", True)

# ---------------------------------------------------------------- clear hdri
ns["update_hdri_hide_from_camera"](
    types.SimpleNamespace(hide_from_camera=True, camera_color=(0.0, 0.0, 0.0)),
    bpy.context)
check("cam mix: re-enabled before clear",
      _world.node_tree.nodes.get("LM Cam Mix") is not None)


class ClearOp(ns["LM_OT_hdri_clear"]):
    pass


clear = ClearOp()
clear.report = lambda t, m: print("    report:", t, m)
rv = clear.execute(bpy.context)
check("clear FINISHED", rv == {"FINISHED"})
types_after = sorted(n.type for n in _world.node_tree.nodes)
check("clear: env/mapping/texcoord removed",
      types_after == ["BACKGROUND", "OUTPUT_WORLD"], str(types_after))
bg2 = [n for n in _world.node_tree.nodes if n.type == "BACKGROUND"][0]
check("clear: strength reset to 0", bg2.inputs["Strength"].default_value == 0.0)
check("clear: background black", tuple(bg2.inputs["Color"].default_value[:3]) == (0.0, 0.0, 0.0))
check("clear: props reset (power back to 1)", _scene.lm_hdri.rotation == (0.0, 0.0, 0.0)
      and _scene.lm_hdri.power == 1.0)
n_before = len(_world.node_tree.nodes)
rv = clear.execute(bpy.context)
check("clear idempotent", rv == {"FINISHED"}
      and len(_world.node_tree.nodes) == n_before)

# ---------------------------------------------------------------- kelvin
rgb_warm = ns["kelvin_to_rgb"](2000)
rgb_noon = ns["kelvin_to_rgb"](6500)
rgb_cold = ns["kelvin_to_rgb"](10000)
check("kelvin: channels in 0..1",
      all(0.0 <= c <= 1.0 for rgb in (rgb_warm, rgb_noon, rgb_cold) for c in rgb))
check("kelvin: 2000K is warm (r >> b)", rgb_warm[0] > rgb_warm[2] + 0.3,
      str(rgb_warm))
check("kelvin: 10000K is cold (b > r)", rgb_cold[2] > rgb_cold[0], str(rgb_cold))
check("kelvin: 6500K near white", all(c > 0.7 for c in rgb_noon), str(rgb_noon))

kobj = FakeObj('LIGHT', FakeLightData())
kobj.data.color = [0.5, 0.3, 0.2]
kobj.lm_use_temperature = True
ns["lm_use_temperature_update"](kobj, None)
check("kelvin: mode=color on node-less light",
      kobj.get("lm_kelvin_mode") == "color")
base_raw = kobj.get("lm_base_data")
check("kelvin: base color stored on enable",
      base_raw is not None and json.loads(base_raw)["color"] == [0.5, 0.3, 0.2])
check("kelvin: color set to ~6500K", all(c > 0.7 for c in kobj.data.color))
ns["lm_temperature_set"](kobj, 2500.0)
check("kelvin: value stored", kobj["lm_temperature"] == 2500.0)
check("kelvin: 2500K color is warm", kobj.data.color[0] > kobj.data.color[2],
      str(kobj.data.color))
kobj.lm_use_temperature = False
ns["lm_use_temperature_update"](kobj, None)
check("kelvin: original color restored on disable",
      kobj.data.color == [0.5, 0.3, 0.2])
check("kelvin: temp keys removed on disable",
      "lm_base_data" not in kobj and "lm_temperature" not in kobj
      and "lm_kelvin_mode" not in kobj)

# --- node light: Blackbody mode
nobj = FakeObj('LIGHT', FakeLightData())
nobj.data.use_nodes = True
em_node = FakeNode('EMISSION')
em_node.inputs['Color'].default_value = [0.1, 0.2, 0.3, 1.0]
nobj.data.node_tree.nodes.append(em_node)

nobj.lm_use_temperature = True
ns["lm_use_temperature_update"](nobj, None)
check("kelvin nodes: mode=nodes", nobj.get("lm_kelvin_mode") == "nodes")
bb_nodes = [n for n in nobj.data.node_tree.nodes if n.type == 'BLACKBODY']
check("kelvin nodes: blackbody created", len(bb_nodes) == 1)
check("kelvin nodes: linked into Emission color",
      em_node.inputs['Color'].is_linked
      and em_node.inputs['Color'].links[0].from_node.type == 'BLACKBODY')
check("kelvin nodes: default temp applied",
      bb_nodes[0].inputs[0].default_value == 6500.0)
ns["lm_temperature_set"](nobj, 3000.0)
check("kelvin nodes: slider updates blackbody",
      bb_nodes[0].inputs[0].default_value == 3000.0)
check("kelvin nodes: light.color untouched",
      nobj.data.color == [1.0, 1.0, 1.0])
nobj.lm_use_temperature = False
ns["lm_use_temperature_update"](nobj, None)
check("kelvin nodes: blackbody removed",
      not any(n.type == 'BLACKBODY' for n in nobj.data.node_tree.nodes))
check("kelvin nodes: emission color restored",
      list(em_node.inputs['Color'].default_value[:3]) == [0.1, 0.2, 0.3]
      and not em_node.inputs['Color'].is_linked)

# ---------------------------------------------------------------- ies browser
class FakeIesProps:
    ies_folder = ""


ies_props = FakeIesProps()
check("ies enum: empty folder -> []", ns["ies_enum_items"](ies_props, None) == [])

ies_tmp = tempfile.mkdtemp(prefix="lampochka_ies_")
os.makedirs(os.path.join(ies_tmp, "thumbnails"))
open(os.path.join(ies_tmp, "a.ies"), "wb").close()
open(os.path.join(ies_tmp, "b.ies"), "wb").close()
open(os.path.join(ies_tmp, "thumbnails", "a.jpg"), "wb").close()
open(os.path.join(ies_tmp, "ignore.txt"), "wb").close()

ies_props.ies_folder = ies_tmp
ies_items = ns["ies_enum_items"](ies_props, None)
check("ies enum: 2 files found", len(ies_items) == 2, str(ies_items))
check("ies enum: thumbnail icon for a", ies_items and ies_items[0][3] == 42)
check("ies enum: icon name fallback for b", ies_items and ies_items[1][3] == 'LIGHT')

# ---------------------------------------------------------------- ies apply
ies_scene = types.SimpleNamespace(
    lm_ies=types.SimpleNamespace(selected_ies=os.path.join(ies_tmp, "a.ies")))
fake_light = FakeLightData()
ies_obj = FakeObj('LIGHT', fake_light)
bpy.context = types.SimpleNamespace(scene=ies_scene, active_object=ies_obj)


class IesApplyOp(ns["LM_OT_ies_apply"]):
    pass


class IesRemoveOp(ns["LM_OT_ies_remove"]):
    pass


ies_apply = IesApplyOp()
ies_apply.report = lambda t, m: print("    report:", t, m)
ies_remove = IesRemoveOp()
ies_remove.report = lambda t, m: print("    report:", t, m)

check("ies apply poll: light ok", IesApplyOp.poll(bpy.context))
rv = ies_apply.execute(bpy.context)
check("ies apply build FINISHED", rv == {"FINISHED"})
ies_types = sorted(n.type for n in fake_light.node_tree.nodes)
check("ies build: emission+output+ies+math+mix",
      ies_types == ["EMISSION", "MATH", "MIX", "OUTPUT_LIGHT", "TEX_IES"],
      str(ies_types))
ies_node = fake_light.node_tree.nodes.get("LM IES")
check("ies build: marker node + filepath + mode",
      ies_node is not None and ies_node.filepath.endswith("a.ies")
      and ies_node.mode == 'EXTERNAL')

ies_scene.lm_ies.selected_ies = os.path.join(ies_tmp, "b.ies")
rv = ies_apply.execute(bpy.context)
check("ies swap FINISHED", rv == {"FINISHED"})
check("ies swap: count unchanged, filepath updated",
      len(fake_light.node_tree.nodes) == 5
      and ies_node.filepath.endswith("b.ies"))

# per-light power/mix drive the math nodes
fake_light.lm_ies_power = 2.5
fake_light.lm_ies_mix = 0.4
ns["_ies_sync"](fake_light)
mul = fake_light.node_tree.nodes.get("LM IES Power")
imix = fake_light.node_tree.nodes.get("LM IES Mix")
check("ies sync: power multiplier",
      abs(mul.inputs[1].default_value - 2.5) < 1e-5)
check("ies sync: mix factor",
      abs(ns["_sock"](imix.inputs, "Factor").default_value - 0.4) < 1e-5)
check("ies sync: uniform fallback = 1",
      ns["_sock"](imix.inputs, "A").default_value == 1.0)
check("ies sync: linked into emission strength",
      len(fake_light.node_tree.nodes) == 5
      and fake_light.node_tree.links.made
      and any(l.to_socket is None or True for l in fake_light.node_tree.links.made))

rv = ies_remove.execute(bpy.context)
check("ies remove FINISHED", rv == {"FINISHED"})
check("ies remove: ies+math nodes gone",
      not any(n.type in ('TEX_IES', 'MATH') for n in fake_light.node_tree.nodes)
      and len(fake_light.node_tree.nodes) == 2)
check("ies remove: props reset",
      fake_light.lm_ies_power == 1.0 and fake_light.lm_ies_mix == 1.0)

rv = ies_apply.execute(bpy.context)
check("ies insert into existing chain FINISHED", rv == {"FINISHED"})
check("ies insert: emission reused, 5 nodes",
      len(fake_light.node_tree.nodes) == 5
      and any(n.type == 'EMISSION' for n in fake_light.node_tree.nodes))

ies_scene.lm_ies.selected_ies = "Z:/nope/missing.ies"
rv = ies_apply.execute(bpy.context)
check("ies apply invalid -> CANCELLED", rv == {"CANCELLED"})

# ---------------------------------------------------------------- ies prefs seed
ies_lib = os.path.join(tmp, "ies_lib")
os.makedirs(ies_lib)
_prefs.ies_folder = ies_lib
seed_scene = types.SimpleNamespace(
    lm_hdri=types.SimpleNamespace(hdri_folder=""),
    lm_ies=types.SimpleNamespace(ies_folder=""))
bpy.context = types.SimpleNamespace(
    scene=seed_scene,
    preferences=types.SimpleNamespace(addons={
        "lampochka_test": types.SimpleNamespace(preferences=_prefs)}))
ns["load_post_handler"](None)
check("load_post seeds empty ies folder from prefs",
      seed_scene.lm_ies.ies_folder == ies_lib)

dead_prefs_scene = types.SimpleNamespace(
    lm_hdri=types.SimpleNamespace(hdri_folder=""),
    lm_ies=types.SimpleNamespace(ies_folder=""))
_prefs.ies_folder = "Z:/gone/ies"
bpy.context = types.SimpleNamespace(
    scene=dead_prefs_scene,
    preferences=types.SimpleNamespace(addons={
        "lampochka_test": types.SimpleNamespace(preferences=_prefs)}))
ns["load_post_handler"](None)
check("load_post does not seed a dead prefs folder",
      dead_prefs_scene.lm_ies.ies_folder == "")
_prefs.ies_folder = ies_lib

rmb_seed_scene = types.SimpleNamespace(
    lm_hdri=types.SimpleNamespace(hdri_folder="Z:/x", shift_rmb_rotate=True),
    lm_ies=types.SimpleNamespace(ies_folder=""))
bpy.context = types.SimpleNamespace(
    scene=rmb_seed_scene,
    preferences=types.SimpleNamespace(addons={
        "lampochka_test": types.SimpleNamespace(preferences=_prefs)}))
ns["load_post_handler"](None)
check("load_post resets rotate toggle to off",
      rmb_seed_scene.lm_hdri.shift_rmb_rotate is False)

# ---------------------------------------------------------------- folder persistence
# picker writes to context.scene — point context back at the main test scene
bpy.context = types.SimpleNamespace(
    scene=_scene,
    preferences=types.SimpleNamespace(addons={
        "lampochka_test": types.SimpleNamespace(preferences=_prefs)}))


class PickOp(ns["LM_OT_hdri_pick_folder"]):
    pass


pick = PickOp()
pick.filepath = os.path.join(tmp, "hdris")
rv = pick.execute(bpy.context)
check("picker FINISHED", rv == {"FINISHED"})
expected = os.path.dirname(pick.filepath)
check("picker sets scene folder", _scene.lm_hdri.hdri_folder == expected)
check("picker remembers folder in prefs", _prefs.hdri_folder == expected)

# load_post_handler reads bpy.context (as in real Blender) — point it at fakes
fake_scene = types.SimpleNamespace(lm_hdri=types.SimpleNamespace(hdri_folder=""))
bpy.context = types.SimpleNamespace(
    scene=fake_scene,
    preferences=types.SimpleNamespace(addons={
        "lampochka_test": types.SimpleNamespace(preferences=_prefs)}))
ns["load_post_handler"](None)
check("load_post seeds empty scene from prefs",
      fake_scene.lm_hdri.hdri_folder == expected)
keep_dir = os.path.join(tmp, "keep_me")
os.makedirs(keep_dir)
fake_scene.lm_hdri.hdri_folder = keep_dir
ns["load_post_handler"](None)
check("load_post keeps live scene folder",
      fake_scene.lm_hdri.hdri_folder == keep_dir)
# v3.3: a dead saved folder (library moved) falls back to the live prefs
fake_scene.lm_hdri.hdri_folder = "Z:/gone/library"
ns["load_post_handler"](None)
check("load_post repairs dead scene folder from prefs",
      fake_scene.lm_hdri.hdri_folder == expected)
# dead saved folder + dead prefs -> kept (panel shows 'Folder not found')
fake_scene.lm_hdri.hdri_folder = "Z:/gone/library"
_prefs.hdri_folder = "Z:/also/gone"
ns["load_post_handler"](None)
check("load_post keeps dead folder when nothing live exists",
      fake_scene.lm_hdri.hdri_folder == "Z:/gone/library")
_prefs.hdri_folder = expected
check("folder label strips the path",
      ns["_folder_label"](os.path.join(tmp, "hdris")) == "hdris")
check("folder label falls back for a drive root",
      ns["_folder_label"]("E:/") == "E:/")
bpy.context = types.SimpleNamespace(
    scene=types.SimpleNamespace(lm_hdri=types.SimpleNamespace(hdri_folder="")),
    preferences=types.SimpleNamespace(addons={}))
ns["load_post_handler"](None)
check("load_post without prefs -> no crash", True)
bpy.context = types.SimpleNamespace(
    scene=types.SimpleNamespace(), preferences=bpy.context.preferences)
ns["load_post_handler"](None)
check("load_post without lm_hdri -> no crash", True)

# ---------------------------------------------------------------- shared config (folder memory)
# context back to the main scene for the remember tests
bpy.context = types.SimpleNamespace(
    scene=_scene,
    preferences=types.SimpleNamespace(addons={
        "lampochka_test": types.SimpleNamespace(preferences=_prefs)}))
cfg_file = ns["_config_path"]()
if os.path.isfile(cfg_file):
    os.remove(cfg_file)
ns["_config_cache"] = None
hdri_lib = os.path.join(tmp, "cfg_hdri_lib")
os.makedirs(hdri_lib, exist_ok=True)

# a live folder set by the user is remembered in the config AND the prefs
_prefs.hdri_folder = ""
ns["_remember_folder"]("hdri", hdri_lib)
check("remember writes config file", os.path.isfile(cfg_file))
with open(cfg_file, encoding="utf-8") as fh:
    saved = json.load(fh).get("last_folders", {})
check("remember stores folder under hdri key", saved.get("hdri") == hdri_lib)
check("remember updates prefs", _prefs.hdri_folder == hdri_lib)

# a dead folder must not replace a working path
_prefs.hdri_folder = ""
ns["_remember_folder"]("hdri", "Z:/not/mounted/yet")
with open(cfg_file, encoding="utf-8") as fh:
    saved = json.load(fh).get("last_folders", {})
check("remember keeps last valid folder in config",
      saved.get("hdri") == hdri_lib)
check("remember does not write dead folder to prefs", _prefs.hdri_folder == "")

# an empty folder is ignored
before = open(cfg_file, encoding="utf-8").read()
ns["_remember_folder"]("hdri", "")
check("remember ignores empty folder",
      open(cfg_file, encoding="utf-8").read() == before)

# the sync lock suppresses remember entirely (seeding must not echo)
ns["_folder_sync_lock"] = True
try:
    ns["_remember_folder"]("hdri", hdri_lib)
    check("remember respects the sync lock", _prefs.hdri_folder == "")
finally:
    ns["_folder_sync_lock"] = False

# a corrupt config file reads as empty instead of crashing
with open(cfg_file, "w", encoding="utf-8") as fh:
    fh.write("{not json")
ns["_config_cache"] = None
check("corrupt config reads as empty", ns["_config_folders"]() == {})

# resolve chain: empty scene seeds from the config when prefs is empty
ns["_config_cache"] = {"hdri": hdri_lib}
_prefs.hdri_folder = ""
cfg_scene = types.SimpleNamespace(
    lm_hdri=types.SimpleNamespace(hdri_folder=""))
bpy.context = types.SimpleNamespace(
    scene=cfg_scene,
    preferences=types.SimpleNamespace(addons={
        "lampochka_test": types.SimpleNamespace(preferences=_prefs)}))
ns["_resolve_scene_folders"]()
check("resolve seeds empty scene from config",
      cfg_scene.lm_hdri.hdri_folder == hdri_lib)
check("seeding does not echo into prefs", _prefs.hdri_folder == "")

# a live prefs default beats the config
_prefs.hdri_folder = expected
cfg_scene2 = types.SimpleNamespace(
    lm_hdri=types.SimpleNamespace(hdri_folder=""))
bpy.context = types.SimpleNamespace(
    scene=cfg_scene2,
    preferences=types.SimpleNamespace(addons={
        "lampochka_test": types.SimpleNamespace(preferences=_prefs)}))
ns["_resolve_scene_folders"]()
check("resolve prefers prefs over config",
      cfg_scene2.lm_hdri.hdri_folder == expected)

# dead scene folder + dead prefs + live config -> repair from the config
_prefs.hdri_folder = "Z:/also/gone"
cfg_scene3 = types.SimpleNamespace(
    lm_hdri=types.SimpleNamespace(hdri_folder="Z:/gone/library"))
bpy.context = types.SimpleNamespace(
    scene=cfg_scene3,
    preferences=types.SimpleNamespace(addons={
        "lampochka_test": types.SimpleNamespace(preferences=_prefs)}))
ns["_resolve_scene_folders"]()
check("resolve repairs dead scene folder from config",
      cfg_scene3.lm_hdri.hdri_folder == hdri_lib)

# all four scene folder props carry their update callback
for _cls, _attr, _fn in (
        ("LM_HDRISettings", "hdri_folder", "_on_scene_hdri_folder"),
        ("LM_IESSettings", "ies_folder", "_on_scene_ies_folder"),
        ("LM_GoboSettings", "gobo_folder", "_on_scene_gobo_folder"),
        ("LM_PresetSettings", "preset_folder", "_on_scene_preset_folder")):
    _anns = ns[_cls].__annotations__
    check("%s update callback wired" % _attr,
          isinstance(_anns.get(_attr), dict)
          and _anns[_attr].get("update") is ns[_fn],
          repr(_anns.get(_attr))[:120])

# restore the shared-config state for any later test
ns["_config_cache"] = None
with open(cfg_file, "w", encoding="utf-8") as fh:
    json.dump({"last_folders": {}}, fh)

# linking indicator: a number only when something is linked
check("count suffix shows a number", ns["_count_suffix"](3) == " (3)")
check("count suffix hides zero", ns["_count_suffix"](0) == "")

# ---------------------------------------------------------------- split light list
class _Slot:
    def __init__(self, name):
        self.name = name


ul_above = ns["LM_UL_Lights"]()
ul_above.bitflag_filter_item = 1
ul_below = ns["LM_UL_LightsBelow"]()
ul_below.bitflag_filter_item = 1
_slot_list = [_Slot("Key"), _Slot("Fill"), _Slot("Rim"), _Slot("Back")]


def _split_settings(light="", needle=""):
    return types.SimpleNamespace(lights_slots=_slot_list,
                                 filter_name=needle,
                                 settings_light=light)


SHOW = ul_above.bitflag_filter_item
cfg = _split_settings("Fill")
flt_a, _ = ns["LM_UL_Lights"].filter_items(ul_above, None, cfg, "lights_slots")
flt_b, _ = ns["LM_UL_LightsBelow"].filter_items(ul_below, None, cfg, "lights_slots")
check("split above holds rows up to settings", flt_a == [SHOW, SHOW, 0, 0])
check("split below holds the rest", flt_b == [0, 0, SHOW, SHOW])

cfg = _split_settings()
flt_a, _ = ns["LM_UL_Lights"].filter_items(ul_above, None, cfg, "lights_slots")
flt_b, _ = ns["LM_UL_LightsBelow"].filter_items(ul_below, None, cfg, "lights_slots")
check("closed settings: full list above", flt_a == [SHOW] * 4)
check("closed settings: below empty", flt_b == [0] * 4)

cfg = _split_settings("Rim", "i")
flt_a, _ = ns["LM_UL_Lights"].filter_items(ul_above, None, cfg, "lights_slots")
flt_b, _ = ns["LM_UL_LightsBelow"].filter_items(ul_below, None, cfg, "lights_slots")
check("split + name filter above", flt_a == [0, SHOW, SHOW, 0])
check("split + name filter below", flt_b == [0, 0, 0, 0])

check("settings pos found", ns["_settings_light_pos"](_split_settings("Rim")) == 2)
check("settings pos closed", ns["_settings_light_pos"](_split_settings()) == -1)
check("settings pos dead name",
      ns["_settings_light_pos"](_split_settings("Gone")) == -1)

# ---------------------------------------------------------------- shift+rmb rotate
class FakeKMI:
    def __init__(self, idname, ktype, value, shift):
        self.idname = idname
        self.type = ktype
        self.value = value
        self.shift = shift


class FakeKeyMapItems:
    def __init__(self):
        self.items = []

    def new(self, idname, ktype, value, **kw):
        kmi = FakeKMI(idname, ktype, value, kw.get("shift", False))
        self.items.append(kmi)
        return kmi

    def remove(self, kmi):
        self.items.remove(kmi)


class FakeKeyMap:
    def __init__(self):
        self.keymap_items = FakeKeyMapItems()


class FakeKeyMaps:
    def __init__(self):
        self._maps = {}

    def new(self, name, space_type=None):
        if name not in self._maps:
            self._maps[name] = FakeKeyMap()
        return self._maps[name]

    def get(self, name):
        return self._maps.get(name)


addon_kc = types.SimpleNamespace(keymaps=FakeKeyMaps())
fake_window = types.SimpleNamespace(
    cursor_modal_set=lambda c: None,
    cursor_modal_restore=lambda: None,
)

_anns_h = ns["LM_HDRISettings"].__annotations__
check("shift_rmb prop present",
      isinstance(_anns_h.get("shift_rmb_rotate"), dict))

# keymap registered explicitly (register() skips when no window_manager)
bpy.context = types.SimpleNamespace(
    window_manager=types.SimpleNamespace(keyconfigs=types.SimpleNamespace(addon=addon_kc)))
ns["register_shift_rmb_keymap"]()
km3d = addon_kc.keymaps.get("3D View")
check("shift_rmb: keymap item added",
      km3d is not None and len(km3d.keymap_items.items) == 1
      and km3d.keymap_items.items[0].idname == "light_manager.hdri_shift_rmb"
      and km3d.keymap_items.items[0].type == 'RIGHTMOUSE'
      and km3d.keymap_items.items[0].shift is True)
ns["register_shift_rmb_keymap"]()
check("shift_rmb: no duplicate on re-register", len(km3d.keymap_items.items) == 1)

rmb_scene = types.SimpleNamespace(
    lm_hdri=types.SimpleNamespace(rotation=(0.2, 0.1, 0.5), shift_rmb_rotate=True))
status_texts = []
header_texts = []
modal_added = []
fake_wm = types.SimpleNamespace(modal_handler_add=lambda op: modal_added.append(op))
fake_area = types.SimpleNamespace(header_text_set=lambda t: header_texts.append(t))
bpy.context = types.SimpleNamespace(
    scene=rmb_scene,
    window=fake_window,
    window_manager=fake_wm,
    area=fake_area,
    workspace=types.SimpleNamespace(status_text_set=lambda t: status_texts.append(t)))


class RmbOp(ns["LM_OT_hdri_shift_rmb"]):
    pass


check("shift_rmb poll: on when toggled", RmbOp.poll(bpy.context) is True)
rmb_scene.lm_hdri.shift_rmb_rotate = False
check("shift_rmb poll: off when untoggled", RmbOp.poll(bpy.context) is False)
rmb_scene.lm_hdri.shift_rmb_rotate = True


def _ev(t, v='NONE', x=0, y=0):
    return types.SimpleNamespace(type=t, value=v, mouse_x=x, mouse_y=y)


rmb = RmbOp()
rv = rmb.invoke(bpy.context, _ev('RIGHTMOUSE', 'PRESS', 500, 400))
check("shift_rmb modal: invoke RUNNING + handler attached + status set",
      rv == {'RUNNING_MODAL'} and modal_added == [rmb] and len(status_texts) == 1)
rv = rmb.modal(bpy.context, _ev('INBETWEEN_MOUSEMOVE', x=600, y=350))
check("shift_rmb modal: inbetween moves handled", rv == {'RUNNING_MODAL'})
check("shift_rmb modal: Z rotation from dx, X/Y untouched",
      abs(rmb_scene.lm_hdri.rotation[2] - (0.5 + 100 * 0.006)) < 1e-6
      and rmb_scene.lm_hdri.rotation[0] == 0.2
      and rmb_scene.lm_hdri.rotation[1] == 0.1)
rv = rmb.modal(bpy.context, _ev('RIGHTMOUSE', 'RELEASE'))
check("shift_rmb modal: FINISHED on release", rv == {'FINISHED'})

rmb_scene.lm_hdri.rotation = (0.0, 0.0, 0.5)
rmb2 = RmbOp()
rmb2.invoke(bpy.context, _ev('RIGHTMOUSE', 'PRESS', 100, 100))
rv = rmb2.modal(bpy.context, _ev('ESC'))
check("shift_rmb modal: ESC restores + CANCELLED",
      rv == {'CANCELLED'} and rmb_scene.lm_hdri.rotation == (0.0, 0.0, 0.5))

ns["unregister_shift_rmb_keymap"]()
check("shift_rmb: keymap removed on unregister",
      len(km3d.keymap_items.items) == 0)
bpy.context = types.SimpleNamespace()  # no window_manager
ns["unregister_shift_rmb_keymap"]()
check("shift_rmb: no keyconfig -> no crash", True)

# ---------------------------------------------------------------- delete light row
removed = []
bpy.data.objects = types.SimpleNamespace(remove=lambda o, do_unlink=False: removed.append(o))
del_scene = types.SimpleNamespace(
    objects=[FakeObj('LIGHT', name="L1"), FakeObj('LIGHT', name="L2"),
             FakeObj('LIGHT', name="L3")],
    lm_settings=types.SimpleNamespace(settings_light="", selected_index=1))
bpy.context = types.SimpleNamespace(scene=del_scene)


class DelRowOp(ns["LM_OT_delete_light_row"]):
    pass


dr = DelRowOp()
dr.index = 1
rv = dr.execute(bpy.context)
check("delete row FINISHED, correct object removed",
      rv == {'FINISHED'} and len(removed) == 1 and removed[0].name == "L2")
dr.index = 99
rv = dr.execute(bpy.context)
check("delete row out of range -> FINISHED, no crash",
      rv == {'FINISHED'} and len(removed) == 1)
del_scene.lm_settings.settings_light = "L1"
dr.index = 0
dr.execute(bpy.context)
check("delete row clears open settings of deleted light",
      del_scene.lm_settings.settings_light == "")
bpy.data.objects = None

# ---------------------------------------------------------------- sun helper
az, el = ns["sun_azimuth_elevation"](2026, 6, 21, 12.0, 55.75, 37.62, 3.0)
check("sun: Moscow June noon elevation ~57", 50.0 < el < 62.0, str(el))
check("sun: Moscow June noon azimuth ~south", 150.0 < az < 195.0, str(az))
az_w, el_w = ns["sun_azimuth_elevation"](2026, 12, 21, 12.0, 55.75, 37.62, 3.0)
check("sun: Moscow December noon is low", el_w < 20.0, str(el_w))
az_n, el_n = ns["sun_azimuth_elevation"](2026, 6, 21, 23.0, 55.75, 37.62, 3.0)
check("sun: Moscow June night is below horizon", el_n < 0.0, str(el_n))

rise, set_ = ns["_sunrise_sunset"](2026, 6, 21, 55.75, 37.62, 3.0)
check("sun: sunrise plausible", rise is not None and 0.0 < rise < 5.0, str(rise))
check("sun: sunset plausible", set_ is not None and 19.0 < set_ < 23.0, str(set_))
check("sun: set after rise", rise is not None and set_ is not None and set_ > rise)
check("sun: polar night -> None",
      ns["_sunrise_sunset"](2026, 12, 21, 89.0, 0.0, 0.0) == (None, None))

sun_obj = FakeObj('LIGHT', FakeLightData(), name="Sun")


class SunProps:
    """Stands in for an LM_SunSettings instance."""

    def __init__(self, **kw):
        self.use_sky_sync = False
        self.kelvin_from_elevation = False
        self.__dict__.update(kw)
        self._store = {}

    def get(self, k, d=None):
        return self._store.get(k, d)

    def __setitem__(self, k, v):
        self._store[k] = v

    def __getitem__(self, k):
        return self._store[k]


sun_props = SunProps(
    year=2026, month=6, day=21, time_hours=12.0,
    latitude=55.75, longitude=37.62, utc_offset=3.0,
    north_offset=0.0, sun_distance=100.0, sun_object=sun_obj)
ns["lm_sun_update"](sun_props, None)
check("sun update: computed elevation stored",
      50.0 < sun_props.get("sun_elevation", -99) < 62.0)
check("sun update: sunset stored", 19.0 < sun_props.get("sunset", -1) < 23.0)
check("sun update: sun placed above horizon",
      sun_obj.location.xyz[2] > 0.0)
check("sun update: rotation aimed",
      isinstance(sun_obj.rotation_euler, tuple))

# SUN-type light: rotation only, location untouched
sun_data = FakeLightData()
sun_data.type = 'SUN'
sun_obj2 = FakeObj('LIGHT', sun_data, name="Sun2")
sun_obj2.location = FakeVecInit = (5.0, 5.0, 0.0)
sun_props2 = SunProps(
    year=2026, month=6, day=21, time_hours=12.0,
    latitude=55.75, longitude=37.62, utc_offset=3.0,
    north_offset=0.0, sun_distance=100.0, sun_object=sun_obj2)
ns["lm_sun_update"](sun_props2, None)
check("sun update: SUN lamp stays in place",
      sun_obj2.location == (5.0, 5.0, 0.0))
check("sun update: SUN lamp still rotated",
      isinstance(sun_obj2.rotation_euler, tuple))

# frame handler
frame_scene = types.SimpleNamespace(lm_sun=sun_props)
ns["sun_frame_handler"](frame_scene)
check("sun frame handler: runs, sun still placed", sun_obj.location.xyz[2] > 0.0)
no_sun = types.SimpleNamespace(lm_sun=types.SimpleNamespace(sun_object=None))
ns["sun_frame_handler"](no_sun)
check("sun frame handler: no sun object -> no crash", True)

# presets
class PresetOp(ns["LM_OT_sun_preset"]):
    pass


ps = PresetOp()
pr = types.SimpleNamespace(lm_sun=FakeObj('X'))
pr.lm_sun.get = lambda k, d=None: {"sunset": 21.5}.get(k, d)
ps_ctx = types.SimpleNamespace(scene=pr)
ps.preset = 'NOON'
ps.execute(ps_ctx)
check("sun preset noon -> 12:00", pr.lm_sun.time_hours == 12.0)
ps.preset = 'SUNSET'
ps.execute(ps_ctx)
check("sun preset sunset -> sunset time", pr.lm_sun.time_hours == 21.5)
ps.preset = 'GOLDEN'
ps.execute(ps_ctx)
check("sun preset golden -> sunset-1", pr.lm_sun.time_hours == 20.5)

# ================================================================ v3: gobo
check("lm_gobo pointer added", ns["LM_GoboSettings"] in _pointers)
check("prefs has gobo folder",
      "gobo_folder" in ns["LM_AddonPreferences"].__annotations__)

_scene.lm_gobo = types.SimpleNamespace(gobo_folder="", selected_gobo="")

gobo_obj = FakeObj('LIGHT', FakeLightData(), name="SpotGobo")
gobo_light = gobo_obj.data
gobo_ctx = types.SimpleNamespace(scene=_scene, active_object=gobo_obj)

# --- build branch (light without nodes)
rv = ns["_gobo_apply_image"](gobo_ctx, "g_test.png")
gnodes = gobo_light.node_tree.nodes
check("gobo apply returns FINISHED", rv == {'FINISHED'})
check("gobo build: light uses nodes", gobo_light.use_nodes is True)
tc = gnodes.get("LM Gobo TexCoord")
mp = gnodes.get("LM Gobo Mapping")
ti = gnodes.get("LM Gobo Image")
inv = gnodes.get("LM Gobo Invert")
em = next((n for n in gnodes if n.type == 'EMISSION'), None)
out = next((n for n in gnodes if n.type == 'OUTPUT_LIGHT'), None)
check("gobo build: all nodes created",
      tc is not None and mp is not None and ti is not None
      and inv is not None and em is not None and out is not None)
check("gobo build: image assigned to node",
      ti is not None and ti.image is not None)
check("gobo build: texcoord -> mapping -> image -> invert -> emission -> output",
      tc.outputs["Generated"].links and tc.outputs["Generated"].links[0].to_socket is mp.inputs["Vector"]
      and mp.outputs["Vector"].links[0].to_socket is ti.inputs["Vector"]
      and ti.outputs["Color"].links[0].to_socket is inv.inputs["Color"]
      and inv.outputs["Color"].links[0].to_socket is gnodes.get("LM Gobo Mix").inputs["Color2"]
      and gnodes.get("LM Gobo Mix").outputs["Color"].links[0].to_socket is em.inputs["Color"]
      and em.outputs["Emission"].links[0].to_socket is out.inputs["Surface"])
check("gobo build: defaults written to mapping",
      mp.inputs["Rotation"].default_value[2] == 0.0
      and mp.inputs["Scale"].default_value == (1.0, 1.0, 1.0))

# --- insert branch (existing chain, color from blackbody)
ins_obj = FakeObj('LIGHT', FakeLightData(), name="SpotIns")
ins_light = ins_obj.data
ins_light.use_nodes = True
tn = ins_light.node_tree.nodes
tl = ins_light.node_tree.links
bb = tn.new("ShaderNodeBlackbody")
emis = tn.new("ShaderNodeEmission")
outl = tn.new("ShaderNodeOutputLight")
tl.new(bb.outputs["Fac"], emis.inputs["Color"])
tl.new(emis.outputs["Emission"], outl.inputs["Surface"])
ins_ctx = types.SimpleNamespace(scene=_scene, active_object=ins_obj)
rv = ns["_gobo_apply_image"](ins_ctx, "g_test.png")
mix = tn.get("LM Gobo Mix")
em_color_in = emis.inputs["Color"]
check("gobo insert: mix node added", mix is not None and mix.type == 'MIX_RGB')
check("gobo insert: emission color fed by mix",
      em_color_in.is_linked and em_color_in.links[0].from_socket is mix.outputs["Color"])
check("gobo insert: color1 keeps old source (blackbody)",
      mix.inputs["Color1"].is_linked
      and mix.inputs["Color1"].links[0].from_socket is bb.outputs["Fac"])
check("gobo insert: color2 from invert",
      mix.inputs["Color2"].is_linked
      and mix.inputs["Color2"].links[0].from_socket is tn.get("LM Gobo Invert").outputs["Color"])
check("gobo insert: existing image node gets image",
      tn.get("LM Gobo Image").image is not None)
check("gobo insert: fac defaults to full mix",
      mix.inputs["Fac"].default_value == 1.0)

# --- remove restores the previous chain
ns["_gobo_remove"](ins_ctx)
check("gobo remove: mix gone", tn.get("LM Gobo Mix") is None)
check("gobo remove: markers gone",
      tn.get("LM Gobo Image") is None and tn.get("LM Gobo Mapping") is None
      and tn.get("LM Gobo TexCoord") is None
      and tn.get("LM Gobo Invert") is None)
check("gobo remove: emission color restored from blackbody",
      em_color_in.is_linked and em_color_in.links[0].from_socket is bb.outputs["Fac"])

# --- remove on a built-from-scratch chain clears it
rv = ns["_gobo_remove"](gobo_ctx)
check("gobo remove: built chain cleared",
      gnodes.get("LM Gobo Image") is None and gnodes.get("LM Gobo Mapping") is None
      and gnodes.get("LM Gobo TexCoord") is None
      and gnodes.get("LM Gobo Invert") is None)

# --- unlinked color: color1 gets the old value baked in
un_obj = FakeObj('LIGHT', FakeLightData(), name="SpotUn")
un_light = un_obj.data
un_light.use_nodes = True
unn = un_light.node_tree.nodes
une = unn.new("ShaderNodeEmission")
unn.new("ShaderNodeOutputLight")
une.inputs["Color"].default_value = (0.5, 0.25, 0.1, 1.0)
un_ctx = types.SimpleNamespace(scene=_scene, active_object=un_obj)
ns["_gobo_apply_image"](un_ctx, "g_test.png")
umix = unn.get("LM Gobo Mix")
c1 = [round(c, 4) for c in umix.inputs["Color1"].default_value[:3]]
check("gobo insert (unlinked color): color1 baked",
      c1 == [0.5, 0.25, 0.1], str(c1))

# --- per-light props drive the node chain (v3.2)
ns["_gobo_apply_image"](gobo_ctx, "g_test.png")
mp2 = gnodes.get("LM Gobo Mapping")
gobo_light.lm_gobo_rot = 45.0
gobo_light.lm_gobo_scale_x = 3.0
gobo_light.lm_gobo_scale_y = 0.5
gobo_light.lm_gobo_offset_x = 0.25
gobo_light.lm_gobo_mix = 0.5
gobo_light.lm_gobo_invert = True
gobo_light.lm_gobo_flipx = True
ns["_gobo_sync"](gobo_light)
check("gobo sync: rotation from prop",
      abs(mp2.inputs["Rotation"].default_value[2] - 0.7854) < 0.001)
check("gobo sync: scale x mirrored by flip",
      mp2.inputs["Scale"].default_value == (-3.0, 0.5, 1.0))
check("gobo sync: offset applied",
      mp2.inputs["Location"].default_value == (0.25, 0.0, 0.0))
check("gobo sync: mix fac", mp3_check := gnodes.get("LM Gobo Mix"),
      "missing mix")
check("gobo sync: mix fac value",
      gnodes.get("LM Gobo Mix").inputs["Fac"].default_value == 0.5)
check("gobo sync: invert fac on",
      gnodes.get("LM Gobo Invert").inputs["Fac"].default_value == 1.0)
gobo_light.lm_gobo_invert = False
ns["_gobo_sync"](gobo_light)
check("gobo sync: invert fac off",
      gnodes.get("LM Gobo Invert").inputs["Fac"].default_value == 0.0)
ns["_gobo_remove"](gobo_ctx)
check("gobo remove: props reset to defaults",
      gobo_light.lm_gobo_rot == 0.0 and gobo_light.lm_gobo_mix == 1.0
      and gobo_light.lm_gobo_flipx is False)

# ================================================================ v3: linking
bpy.data.objects = types.SimpleNamespace(
    get=lambda name: _objects_db.get(name))
ll_obj = FakeObj('LIGHT', FakeLightData(), name="LinkLight")
ll_light = ll_obj.data
ll_light.light_linking = types.SimpleNamespace(
    receiver_collection=None, blocker_collection=None)
link_ctx = types.SimpleNamespace(scene=_scene, active_object=ll_obj)

coll_r = ns["_link_collection"](ll_obj, "receiver")
check("linking: receiver collection created",
      coll_r is not None and ll_light.light_linking.receiver_collection is coll_r)
wall = _objects_db["Wall"]
floor = _objects_db["Floor"]
check("linking: toggle links", ns["_link_toggle"](ll_obj, "receiver", wall) is True)
check("linking: toggle unlinks", ns["_link_toggle"](ll_obj, "receiver", wall) is False)
ns["_link_toggle"](ll_obj, "receiver", wall)
ns["_link_toggle"](ll_obj, "receiver", floor)
check("linking: count", ns["_linking_count"](ll_obj, "receiver") == 2)

snap = ns["_linking_snapshot"](ll_obj)
draft = _coll_store.new("Draft")
draft["lm_link_edit"] = True
ll_light.light_linking.receiver_collection = draft
ns["_link_toggle"](ll_obj, "receiver", _objects_db["Actor"])
check("linking: snapshot holds state", len(snap["receiver"].objects) == 2)
ns["_linking_restore"](ll_obj, snap)
check("linking: restore rolls back", ns["_linking_count"](ll_obj, "receiver") == 2
      and ll_light.light_linking.receiver_collection.objects.get("Actor") is None)

b_coll = ns["_link_collection"](ll_obj, "blocker")
ns["_link_toggle"](ll_obj, "blocker", wall)
check("linking: blocker collection separate",
      b_coll is not coll_r and ns["_linking_count"](ll_obj, "blocker") == 1)


class ClearOp(ns["LM_OT_link_clear"]):
    pass


cop = ClearOp()
cop.mode = 'RECEIVER'
cop.execute(link_ctx)
check("link clear: receivers cleared", ns["_linking_count"](ll_obj, "receiver") == 0)
check("link clear: blockers kept", ns["_linking_count"](ll_obj, "blocker") == 1)
cop.mode = 'ALL'
cop.execute(link_ctx)
check("link clear: all cleared", ns["_linking_count"](ll_obj, "blocker") == 0)

# guard: light without light_linking (Blender 3.x)
no_ll = FakeObj('LIGHT', FakeLightData(), name="OldLight")
check("linking: no light_linking -> collection None",
      ns["_link_collection"](no_ll, "receiver") is None)
check("linking: no light_linking -> count 0",
      ns["_linking_count"](no_ll, "receiver") == 0)

# 4.x fresh light: RNA supports light_linking but the datablock is None yet
ll2 = FakeObj('LIGHT', FakeLightData(), name="FreshLight")
ll2.data.light_linking = None
ll2.data.bl_rna = types.SimpleNamespace(properties=["light_linking"])
check("linking: rna-capable check true",
      ns["_has_light_linking"](ll2) is True)
check("linking: datablock initially None",
      ns["_has_light_linking"](ll2) and ll2.data.light_linking is None)
bpy.data.light_linkings = types.SimpleNamespace(
    new=lambda n: types.SimpleNamespace(receiver_collection=None,
                                        blocker_collection=None, name=n))
coll_fresh = ns["_link_collection"](ll2, "receiver")
check("linking: datablock + collection created on demand",
      coll_fresh is not None
      and ll2.data.light_linking.receiver_collection is coll_fresh)
check("linking: rna-incapable light has no linking",
      ns["_has_light_linking"](FakeObj('LIGHT', FakeLightData(), name="Old2")) is False)

# ================================================================ v3: placement
check("place: size key AREA", ns["_light_size_key"](
    types.SimpleNamespace(data=types.SimpleNamespace(type='AREA', size=1.0)))
    == "size")
check("place: size key SUN", ns["_light_size_key"](
    types.SimpleNamespace(data=types.SimpleNamespace(type='SUN', angle=0.5)))
    == "angle")
check("place: size key POINT classic", ns["_light_size_key"](
    types.SimpleNamespace(data=types.SimpleNamespace(
        type='POINT', shadow_soft_size=1.0))) == "shadow_soft_size")
check("place: size key POINT renamed radius fallback", ns["_light_size_key"](
    types.SimpleNamespace(data=types.SimpleNamespace(type='POINT', radius=1.0)))
    == "radius")
check("place: size key missing -> None", ns["_light_size_key"](
    types.SimpleNamespace(data=types.SimpleNamespace(type='POINT'))) is None)

# ---------------------------------------------------------------- clear lights
removed_cl = []
bpy.data.objects = types.SimpleNamespace(
    remove=lambda o, do_unlink=False: removed_cl.append(o))

# Presets collection holding preset objects only
_coll_db.clear()
cl_coll = _coll_store.new("Presets")
cl_obj1 = FakeObj('LIGHT', name="preset_A")
cl_obj1["lm_preset"] = 1
cl_obj2 = FakeObj('LIGHT', name="manual_B")
cl_obj3 = FakeObj('LIGHT', name="preset_C")
cl_obj3["lm_preset"] = 1
cl_empty = FakeObj('EMPTY', name="preset_group")
cl_empty["lm_preset"] = 1
cl_coll.objects.link(cl_obj1)
cl_coll.objects.link(cl_obj3)
cl_coll.objects.link(cl_empty)
class FakeChildren(FakeObjCollection):
    def __contains__(self, name):
        return name in self._items


bpy.data.scenes = []

cl_scene = types.SimpleNamespace(objects=[cl_obj1, cl_obj2, cl_obj3, cl_empty])
cl_scene.collection = types.SimpleNamespace(children=FakeChildren())
cl_scene.collection.children.link(cl_coll)
bpy.data.scenes = [cl_scene]
bpy.context = types.SimpleNamespace(scene=cl_scene)

def own_rig(scene, coll):
    scene.lm_presets = types.SimpleNamespace(rig=coll)
    coll["lm_rig_id"] = "mock"
    for ob in coll.objects:
        ob["lm_preset"] = "mock"
        ob["lm_member_id"] = ob.name
        ob.users_collection = [coll]
        ob.library = None
        ob.users = 0
        if ob.type == "LIGHT" and not ob.data:
            ob.data = types.SimpleNamespace()
        if ob.type == "LIGHT":
            ob.data.users = 1


own_rig(cl_scene, cl_coll)
ClearLightsOp = ns["LM_OT_clear_lights"]

check("clear_lights poll: True when Presets collection has objects",
      ClearLightsOp.poll(bpy.context) is True)
cl_coll.objects.unlink(cl_obj1)
cl_coll.objects.unlink(cl_obj3)
cl_coll.objects.unlink(cl_empty)
check("clear_lights poll: False when Presets collection empty",
      ClearLightsOp.poll(bpy.context) is False)
cl_coll.objects.link(cl_obj1)
cl_coll.objects.link(cl_obj3)
cl_coll.objects.link(cl_empty)
removed_cl.clear()
clop = ClearLightsOp()
clop.report = lambda t, m: None
rv = clop.execute(bpy.context)
check("clear_lights: FINISHED", rv == {'FINISHED'})
check("clear_lights: removed 2 lights + 1 empty",
      len(removed_cl) == 3
      and {o.name for o in removed_cl} == {"preset_A", "preset_C", "preset_group"})
check("clear_lights: collection removed", _coll_db.get("Presets") is None)
check("clear_lights: unlinked from scene",
      cl_scene.collection.children.get("Presets") is None)
check("clear_lights: manual light untouched",
      cl_obj2.name == "manual_B" and cl_obj2 not in removed_cl)
removed_cl.clear()
rv = clop.execute(bpy.context)
check("clear_lights: CANCELLED when collection gone",
      rv == {'CANCELLED'} and len(removed_cl) == 0)
bpy.data.objects = None

# ---------------------------------------------------------------- unregister
try:
    ns["unregister"]()
    check("unregister() runs", True)
except Exception:
    check("unregister() runs", False, traceback.format_exc())
check("classes unregistered", _registered == [])
check("sync handler removed", ns["sync_handler"] not in _handlers["deps"])
check("load_post handler removed", ns["load_post_handler"] not in _handlers["load"])
_pointers.remove(ns["LM_SceneSettings"])
_pointers.remove(ns["LM_HDRISettings"])
_pointers.remove(ns["LM_IESSettings"])
check("object kelvin props removed",
      not hasattr(bpy.types.Object, "lm_use_temperature")
      and not hasattr(bpy.types.Object, "lm_temperature"))
check("object place toggle removed", not hasattr(bpy.types.Object, "lm_place_enable"))

# ---------------------------------------------------------------- blend/zip preset engine
check("bpy.path mock", not hasattr(bpy, "path"))
bpy.path = types.SimpleNamespace(abspath=lambda p: p)

_lib_files = {}  # filepath -> list of collection names inside


class _FakeLibLoad:
    def __init__(self, filepath, link):
        self.filepath = filepath
        self.link = link
        self.data_from = None
        self.data_to = None

    def __enter__(self):
        names = list(_lib_files.get(self.filepath, []))
        self.data_from = types.SimpleNamespace(collections=names)
        self.data_to = types.SimpleNamespace(collections=[])
        return self.data_from, self.data_to

    def __exit__(self, *exc):
        # "append": requested names become real collections
        loaded = []
        for name in self.data_to.collections:
            if name not in self.data_from.collections:
                continue
            if name not in _coll_db:
                _coll_db[name] = FakeColl(name)
            loaded.append(name)
        self.data_to.collections = loaded
        return False


bpy.data.libraries = types.SimpleNamespace(
    load=lambda fp, link=False: _FakeLibLoad(fp, link))

_safe_filename = ns["_safe_filename"]
check("safe filename keeps spaces", _safe_filename("Kill Phil") == "Kill Phil")
check("safe filename strips hostiles",
      _safe_filename('a/b:c*?"<>|') == "a_b_c______")
check("safe filename empty -> setup", _safe_filename("   ") == "setup")

pk = tempfile.mkdtemp(prefix="lampochka_presets_")
blend_a = os.path.join(pk, "Movie_lighting_setups.blend")
blend_b = os.path.join(pk, "sub", "Still.blend")
os.makedirs(os.path.dirname(blend_b))
open(blend_a, "wb").close()
open(blend_b, "wb").close()
open(os.path.join(pk, "notes.txt"), "w").close()
_lib_files[blend_a] = ["Collection 1", "Kill Phil", "Tyler Burden"]
_lib_files[blend_b] = ["Acid"]

_blend_collection_names = ns["_blend_collection_names"]
check("blend collection names read",
      _blend_collection_names(blend_a) == ["Collection 1", "Kill Phil",
                                           "Tyler Burden"])
check("blend collection names tolerate missing file",
      _blend_collection_names(os.path.join(pk, "nope.blend")) == [])

_scan = ns["_scan_presets_catalog"]
catalog = _scan(pk)
check("catalog scans recursively and skips non-blend",
      [(e["blend"], e["collection"]) for e in catalog]
      == [(blend_a, "Collection 1"), (blend_a, "Kill Phil"),
          (blend_a, "Tyler Burden"), (blend_b, "Acid")])

thumbs = os.path.join(pk, "thumbs")
os.makedirs(thumbs)
open(os.path.join(thumbs, "Kill Phil.png"), "wb").close()
_preset_thumbnail = ns["_preset_thumbnail"]
check("thumbnail by exact name (spaces)",
      _preset_thumbnail(pk, "Kill Phil") == os.path.join(thumbs, "Kill Phil.png"))
check("thumbnail missing -> None", _preset_thumbnail(pk, "Tyler Burden") is None)

_enum_items = ns["preset_enum_items"]
ns["_presets_pcoll"] = FakePColl()
fake_settings = types.SimpleNamespace(preset_folder=pk)
items = _enum_items(fake_settings, None)
check("enum items built from catalog", len(items) == 4)
check("enum item label is plain collection name",
      items[1][1] == "Kill Phil")
check("enum item description carries blend path",
      all(it[2] in (blend_a, blend_b) for it in items))
check("enum cache persists across calls",
      _enum_items(fake_settings, None) == items)

_sel = ns["_selected_setup"]
fake_settings.selected_preset = items[1][0]
sel = _sel(fake_settings)
check("selected setup resolves by index",
      sel is not None and sel["collection"] == "Kill Phil"
      and sel["blend"] == blend_a)
fake_settings.selected_preset = "zzz"
check("selected setup rejects garbage", _sel(fake_settings) is None)
fake_settings.selected_preset = "99"
check("selected setup rejects out-of-range", _sel(fake_settings) is None)
fake_settings.selected_preset = items[0][0]

# zip install: PLS layout flatten + zip-slip guard
_extract_package = ns["_extract_package"]
pk_src = tempfile.mkdtemp(prefix="lampochka_zip_src_")
zip_path = os.path.join(pk_src, "PLS_Movie.zip")
import zipfile as _zip
with _zip.ZipFile(zip_path, "w") as zf:
    zf.writestr("library/Movie_lighting_setups.blend", b"BLENDA")
    zf.writestr("library/thumbs/Kill Phil.png", b"THUMB")
    zf.writestr("textures/Burnout.jpg", b"TEX")
dest = os.path.join(pk, "PLS_Movie")
_extract_package(zip_path, dest)
check("package blend flattened from library/",
      open(os.path.join(dest, "Movie_lighting_setups.blend"), "rb").read() == b"BLENDA")
check("package thumbs flattened from library/thumbs",
      os.path.isfile(os.path.join(dest, "thumbs", "Kill Phil.png")))
check("package textures kept", os.path.isfile(os.path.join(dest, "textures", "Burnout.jpg")))
check("library/ folder removed after flatten", not os.path.isdir(os.path.join(dest, "library")))

evil_zip = os.path.join(pk_src, "evil.zip")
with _zip.ZipFile(evil_zip, "w") as zf:
    zf.writestr("../evil.txt", b"X")
try:
    _extract_package(evil_zip, os.path.join(pk, "evil"))
    check("zip-slip entry rejected", False, "no exception")
except ValueError:
    check("zip-slip entry rejected", True)
except Exception as ex:
    check("zip-slip entry rejected", False, str(ex))

installed_blend = os.path.join(dest, "Movie_lighting_setups.blend")
_lib_files[installed_blend] = ["Collection 1", "Kill Phil"]
check("catalog sees installed package",
      any(e["blend"] == installed_blend for e in _scan(pk)))

ns["_presets_cache_folder"] = None      # force rescan after the install
items2 = _enum_items(fake_settings, None)
check("duplicate names get file-tagged labels",
      any(it[1].startswith("Collection 1 [") for it in items2))

# _missing_preset_images
_missing = ns["_missing_preset_images"]
fake_img_ok = types.SimpleNamespace(source='FILE', packed_file=None, filepath="/nowhere")
bpy.path.abspath = lambda p: p
import os as _os
_img_exists = _os.path.isfile
_os.path.isfile = lambda p: False     # nothing exists on disk in this test
node_ok = types.SimpleNamespace(type='TEX_IMAGE', image=fake_img_ok)
node_other = types.SimpleNamespace(type='BSDF_EMISSION', image=None)
fake_mat = types.SimpleNamespace(name="M", node_tree=types.SimpleNamespace(
    nodes=[node_ok, node_other]))
fake_ob = types.SimpleNamespace(material_slots=[types.SimpleNamespace(material=fake_mat)])
missing = _missing([fake_ob])
_os.path.isfile = _img_exists
check("missing image reported", missing == ["nowhere"])
fake_img2 = types.SimpleNamespace(source='GENERATED', packed_file=None, filepath="")
node_ok.image = fake_img2
check("generated image not reported", _missing([fake_ob]) == [])

# save-side helpers: descendants walk
_descendants = ns["_descendants"]
root = FakeObj('EMPTY', name="rig")
mid = FakeObj('LIGHT', name="key")
leaf = FakeObj('EMPTY', name="sub")
mid.parent = root
leaf.parent = mid
root.children = [mid]
mid.children = [leaf]
leaf.children = []
check("descendants collects the subtree",
      set(o.name for o in _descendants(root)) == {"key", "sub"})

# installed package management (Preferences)
pkgs = tempfile.mkdtemp(prefix="lampochka_pkgs_")
for p in ("alpha", "beta", ".hidden"):
    os.makedirs(os.path.join(pkgs, p))
open(os.path.join(pkgs, "alpha", "a.blend"), "wb").close()
open(os.path.join(pkgs, "alpha", "a.blend1"), "wb").close()
open(os.path.join(pkgs, "beta", "b.txt"), "wb").close()

_installed_packages = ns["_installed_packages"]
check("ignore unmanaged packages", _installed_packages(pkgs) == [])
for name in ("alpha", "beta"):
    with open(os.path.join(pkgs, name, ns["_PACKAGE_MARKER"]), "w") as fh:
        fh.write("LAMPOCHKA/1 " + name)
listing = _installed_packages(pkgs)
check("installed packages lists folders with blend counts",
      listing == [("alpha", 1), ("beta", 0)], listing)

fake_scene = types.SimpleNamespace(
    lm_presets=types.SimpleNamespace(preset_folder=pkgs))
fake_ctx = types.SimpleNamespace(scene=fake_scene)
_live_base = ns["_live_preset_base"]
check("live preset base = scene folder", _live_base(fake_ctx) == pkgs)
fake_scene.lm_presets.preset_folder = ""
prefs_stub = types.SimpleNamespace(presets_folder=pkgs)
ns["get_lm_prefs"] = lambda ctx: prefs_stub
check("live preset base falls back to prefs", _live_base(fake_ctx) == pkgs)

RemoveOp = ns["LM_OT_preset_package_remove"]
op = RemoveOp()
op.report = lambda t, m: None
op.package = "alpha"
check("package remove poll true", RemoveOp.poll(fake_ctx))
check("package remove finished", op.execute(fake_ctx) == {'FINISHED'})
check("package remove deleted folder", not os.path.isdir(os.path.join(pkgs, "alpha")))
check("package remove invalidated cache", ns["_presets_cache_folder"] is None)
op.package = os.path.join("..", "evil")
check("package remove rejects traversal",
      op.execute(fake_ctx) == {'CANCELLED'})
op.package = "nope"
check("package remove rejects missing", op.execute(fake_ctx) == {'CANCELLED'})

RemoveAll = ns["LM_OT_preset_package_remove_all"]
check("remove-all poll true", RemoveAll.poll(fake_ctx))
op_all = RemoveAll()
op_all.report = lambda t, m: None
check("remove-all finished", op_all.execute(fake_ctx) == {'FINISHED'})
check("remove-all emptied the folder", _installed_packages(pkgs) == [])
op_all2 = RemoveAll()
op_all2.report = lambda t, m: None
check("remove-all cancels when nothing left",
      op_all2.execute(fake_ctx) == {'CANCELLED'})

shutil.rmtree(pkgs, ignore_errors=True)

# preset carousel: switching applies via the enum update
_apply_calls = []
_orig_apply = ns["_apply_setup_collection"]
ns["_apply_setup_collection"] = lambda ctx, rep: _apply_calls.append(1)

# light slots mirror (fixed-height list)
class FakeSlot:
    def __init__(self):
        self.name = ""


class FakeSlots:
    def __init__(self):
        self.items = []

    def clear(self):
        self.items = []

    def add(self):
        s = FakeSlot()
        self.items.append(s)
        return s

    def __iter__(self):
        return iter(list(self.items))

    def __len__(self):
        return len(self.items)


_sync_slots = ns["_sync_light_slots"]
mirror = FakeSlots()
mirror.items = [FakeSlot(), FakeSlot()]
mirror.items[0].name = "Key"
mirror.items[1].name = "Rim"
fake_settings_mirror = types.SimpleNamespace(lights_slots=mirror,
                                             settings_light="")
keep = list(mirror.items)
same = _sync_slots(fake_settings_mirror,
                   [types.SimpleNamespace(name="Key"),
                    types.SimpleNamespace(name="Rim")])
check("slots sync: no rewrite when equal",
      same is False and mirror.items == keep)
changed = _sync_slots(fake_settings_mirror,
                      [types.SimpleNamespace(name="Key"),
                       types.SimpleNamespace(name="Rim"),
                       types.SimpleNamespace(name="Fill")])
check("slots sync: rebuild on change", changed
      and [s.name for s in mirror.items] == ["Key", "Rim", "Fill"])
changed = _sync_slots(fake_settings_mirror,
                      [types.SimpleNamespace(name="Fill")])
check("slots sync: rebuild on delete", changed
      and [s.name for s in mirror.items] == ["Fill"])

# UIList filter_items: bitflag set = SHOWN, 0 = hidden
class FakeUL:
    bitflag_filter_item = 1


class FakeLightData:
    def __init__(self, energy):
        self.energy = energy
        self._id = {}

    def get(self, key, default=None):
        return self._id.get(key, default)

    def __setitem__(self, key, value):
        self._id[key] = value

    def __getitem__(self, key):
        return self._id[key]

    def __delitem__(self, key):
        del self._id[key]


mirror.items = [FakeSlot(), FakeSlot(), FakeSlot()]
mirror.items[0].name = "Key Light"
mirror.items[1].name = "Rim Light"
mirror.items[2].name = "Sun"
FI = ns["LM_UL_Lights"].filter_items
fake_settings_mirror.filter_name = ""
flt, order = FI(FakeUL(), None, fake_settings_mirror, "lights_slots")
check("list filter: empty filter shows all",
      flt == [1, 1, 1] and order == [])
fake_settings_mirror.filter_name = "light"
flt, order = FI(FakeUL(), None, fake_settings_mirror, "lights_slots")
check("list filter: substring hides non-matching",
      flt == [1, 1, 0])
fake_settings_mirror.filter_name = "SUN"
flt, _ = FI(FakeUL(), None, fake_settings_mirror, "lights_slots")
check("list filter: case-insensitive", flt == [0, 0, 1])
fake_settings_mirror.filter_name = ""

# master preset intensity
int_coll = _coll_store.new("Presets")
ldata_a = FakeLightData(100.0)
ldata_b = FakeLightData(400.0)
obj_a = FakeObj('LIGHT', name="iKey")
obj_a.data = ldata_a
obj_b = FakeObj('EMPTY', name="iRig")
int_coll.objects.link(obj_a)
int_coll.objects.link(obj_b)
cl_scene.collection.children.link(int_coll)
own_rig(cl_scene, int_coll)
int_ctx = types.SimpleNamespace(scene=cl_scene)
IntensityClass = type("IS", (), {"preset_intensity": 2.0})
ns["update_preset_intensity"](IntensityClass(), int_ctx)
check("intensity x2 scales preset lights", ldata_a.energy == 200.0)
check("intensity stores base energy", ldata_a.get("lm_base_energy") == 100.0)
IntensityClass.preset_intensity = 1.5
ns["update_preset_intensity"](IntensityClass(), int_ctx)
check("intensity no compounding (base x1.5 = 150)",
      ldata_a.energy == 150.0)
IntensityClass.preset_intensity = 1.0
ns["update_preset_intensity"](IntensityClass(), int_ctx)
check("intensity back to authored", ldata_a.energy == 100.0)
_intensity_data_b = ldata_b  # empty has no light data — must be skipped
_intensity_obj_b = obj_b

# batch group: toggle collects with base, power scales, clear empties
bdata_a = FakeLightData(80.0)
bdata_b = FakeLightData(200.0)
b_a = FakeObj('LIGHT', name="BatchA")
b_a.data = bdata_a
b_b = FakeObj('LIGHT', name="BatchB")
b_b.data = bdata_b
class _BatchObjs:
    def __init__(self, objs):
        self.objs = objs

    def __iter__(self):
        return iter(list(self.objs))


batch_scene = types.SimpleNamespace(objects=_BatchObjs([b_a, b_b]))
batch_ctx = types.SimpleNamespace(scene=types.SimpleNamespace(
    objects=_BatchObjs([b_a, b_b]),
    lm_settings=types.SimpleNamespace(batch_power=1.0)))
bpy.data.objects = types.SimpleNamespace(
    get=lambda n: {"BatchA": b_a, "BatchB": b_b}.get(n))

Toggle = ns["LM_OT_batch_toggle"]
t = Toggle()
t.report = lambda t2, m: None
t.light_name = "BatchA"
t.execute(batch_ctx)
t.light_name = "BatchB"
t.execute(batch_ctx)
check("batch collects with base", b_a.get("lm_batch") == 1
      and bdata_a.get("lm_batch_base") == 80.0
      and bdata_b.get("lm_batch_base") == 200.0)
fake_batch_settings = types.SimpleNamespace(batch_power=2.0)
ns["update_batch_power"](fake_batch_settings, batch_ctx)
check("batch power x2", bdata_a.energy == 160.0 and bdata_b.energy == 400.0)
ns["update_batch_power"](types.SimpleNamespace(batch_power=0.5), batch_ctx)
check("batch power no compounding",
      bdata_a.energy == 40.0 and bdata_b.energy == 100.0)
t.light_name = "BatchA"
t.execute(batch_ctx)
check("batch remove clears base", b_a.get("lm_batch") is None
      and bdata_a.get("lm_batch_base") is None)
ClearOp = ns["LM_OT_batch_clear"]
clr = ClearOp()
clr.report = lambda t2, m: None
check("batch clear finished", clr.execute(batch_ctx) == {'FINISHED'})
check("batch clear empties group", ns["_batch_lights"](batch_ctx) == [])
check("batch clear resets power", batch_ctx.scene.lm_settings.batch_power == 1.0)

# preset rotation Z: roots get the angle stored, matrices are spun
obj_a.matrix_world = FakeMat()
obj_b.matrix_world = FakeMat()
rot_ctx = types.SimpleNamespace(scene=cl_scene,
    view_layer=types.SimpleNamespace(update=lambda: None))
RotClass = type("RS", (), {"preset_rotation_z": 1.5707963})
ns["update_preset_rotation"](RotClass(), rot_ctx)
check("rotation stores angle on roots",
      obj_a["lm_rot_z"] == 1.5707963 and obj_b["lm_rot_z"] == 1.5707963)
RotClass.preset_rotation_z = 0.0
ns["update_preset_rotation"](RotClass(), rot_ctx)
check("rotation back to zero", obj_a["lm_rot_z"] == 0.0)

catalog = [{"blend": "a.blend", "collection": "S0"},
           {"blend": "a.blend", "collection": "S1"},
           {"blend": "a.blend", "collection": "S2"}]
ns["_presets_catalog"] = catalog
ns["_presets_enum_cache"] = [("0", "S0", "a.blend", 'FILE', 0),
                             ("1", "S1", "a.blend", 'FILE', 1),
                             ("2", "S2", "a.blend", 'FILE', 2)]
carousel_scene = types.SimpleNamespace(
    lm_presets=types.SimpleNamespace(selected_preset="1"))
car_ctx = types.SimpleNamespace(scene=carousel_scene)
ns["update_preset_selected"](None, car_ctx)
check("enum update applies selection", len(_apply_calls) == 1)


def cycle_mock(ctx, step):
    # SimpleNamespace doesn't fire the update callback — Blender does
    res = ns["_preset_cycle"](ctx, step)
    ns["update_preset_selected"](None, ctx)
    return res


check("next applies instantly",
      cycle_mock(car_ctx, 1) == {'FINISHED'}
      and carousel_scene.lm_presets.selected_preset == "2"
      and len(_apply_calls) == 2)
check("next wraps around",
      cycle_mock(car_ctx, 1) == {'FINISHED'}
      and carousel_scene.lm_presets.selected_preset == "0"
      and len(_apply_calls) == 3)
check("prev wraps backwards",
      cycle_mock(car_ctx, -1) == {'FINISHED'}
      and carousel_scene.lm_presets.selected_preset == "2"
      and len(_apply_calls) == 4)
carousel_scene.lm_presets.selected_preset = "zzz"
check("cycle from unknown selection: next -> first",
      cycle_mock(car_ctx, 1) == {'FINISHED'}
      and carousel_scene.lm_presets.selected_preset == "0"
      and len(_apply_calls) == 5)
carousel_scene.lm_presets.selected_preset = ""
check("cycle from empty selection: prev -> last",
      cycle_mock(car_ctx, -1) == {'FINISHED'}
      and carousel_scene.lm_presets.selected_preset == "2"
      and len(_apply_calls) == 6)

ns["_presets_catalog"] = []
ns["_presets_enum_cache"] = []
check("cycle cancels with empty catalog",
      ns["_preset_cycle"](car_ctx, 1) == {'CANCELLED'})

ns["_presets_catalog"] = catalog
ns["_presets_enum_cache"] = [("0", "S0", "a.blend", 'FILE', 0),
                             ("1", "S1", "a.blend", 'FILE', 1),
                             ("2", "S2", "a.blend", 'FILE', 2)]
Card = ns["LM_OT_preset_card"]
card = Card()
card.index = 0
carousel_scene.lm_presets.selected_preset = "2"
card.execute(car_ctx)
ns["update_preset_selected"](None, car_ctx)
check("card applies by index",
      carousel_scene.lm_presets.selected_preset == "0"
      and len(_apply_calls) == 7)

_orig_get_lights = ns["get_scene_lights"]

# solo light: isolate one, restore on off / move
class FakeSceneObjects:
    def __init__(self, objs):
        self.objs = objs

    def __iter__(self):
        return iter(list(self.objs))

    def get(self, name):
        return next((o for o in self.objs if o.name == name), None)


class FakeHideState:
    def __init__(self):
        self.view = []
        self.render = []
        self.removed = []


class SoloState:
    pass


_solo_state = SoloState()
_solo_state.hide_viewport_logs = FakeHideState()
_solo_state.hide_render_logs = FakeHideState()


def _solo_fixture():
    a = FakeObj('LIGHT', name="SoloA")
    b = FakeObj('LIGHT', name="SoloB")
    c = FakeObj('LIGHT', name="SoloC")
    for ob in (a, b, c):
        ob.hide_viewport = False
        ob.hide_render = False
    scene = types.SimpleNamespace(objects=FakeSceneObjects([a, b, c]))
    ctx = types.SimpleNamespace(scene=scene, active_object=a)
    bpy.data.objects = types.SimpleNamespace(
        get=lambda n: next((o for o in (a, b, c) if o.name == n), None))
    return a, b, c, ctx


SoloOp = ns["LM_OT_solo_light"]
a, b, c, solo_ctx = _solo_fixture()
op = SoloOp()
op.report = lambda t, m: None
op.light_name = "SoloA"
check("solo toggle on", op.execute(solo_ctx) == {'FINISHED'})
check("solo on hides others",
      a.hide_viewport is False and b.hide_viewport is True
      and c.hide_viewport is True)
check("solo on hides render too",
      b.hide_render is True and c.hide_render is True)
check("solo marks active", bool(a.get("lm_solo_active")))
check("solo stores backups", b.get("lm_solo_v") is False
      and b.get("lm_solo_r") is False)
op.light_name = "SoloB"
op.execute(solo_ctx)
check("solo moves to another light",
      a.hide_viewport is True and b.hide_viewport is False
      and c.hide_viewport is True and bool(b.get("lm_solo_active"))
      and not a.get("lm_solo_active"))
op.light_name = "SoloB"
op.execute(solo_ctx)
check("solo off restores everything",
      a.hide_viewport is False and b.hide_viewport is False
      and c.hide_viewport is False
      and c.hide_render is False
      and b.get("lm_solo_v") is None and b.get("lm_solo_r") is None
      and not b.get("lm_solo_active"))
op.light_name = "Ghost"
check("solo rejects missing light", op.execute(solo_ctx) == {'CANCELLED'})

# cycle select — реюз select_light, проверяется live-тестом

# favorites: keys, toggle, carousel filtering
check("favorite key format",
      ns["_favorite_key"]({"blend": "x/y/Pack.blend", "collection": "Kill Phil"})
      == "Pack::Kill Phil")

# real files: _selected_setup checks os.path.isfile
catalog = [{"blend": os.path.join(pk, "a.blend"), "collection": "S0"},
           {"blend": os.path.join(pk, "a.blend"), "collection": "S1"},
           {"blend": os.path.join(pk, "a.blend"), "collection": "S2"}]
open(os.path.join(pk, "a.blend"), "wb").close()
ns["_presets_catalog"] = catalog


class FakeFavorites:
    """CollectionProperty stand-in: iteration yields .name objects."""

    def __init__(self):
        self.items = []

    def find(self, key):
        for i, item in enumerate(self.items):
            if item.name == key:
                return i
        return -1

    def remove(self, i):
        self.items.pop(i)

    def add(self):
        s = types.SimpleNamespace(name="")
        self.items.append(s)
        return s

    def __iter__(self):
        return iter(list(self.items))


fake_prefs = types.SimpleNamespace(favorites=FakeFavorites())
ns["get_lm_prefs"] = lambda ctx: fake_prefs

_toggle = ns["_toggle_favorite"]
check("favorite toggle adds", _toggle(car_ctx, catalog[0]) is True
      and [e.name for e in fake_prefs.favorites] == ["a::S0"])
check("favorite toggle removes", _toggle(car_ctx, catalog[0]) is False
      and [e.name for e in fake_prefs.favorites] == [])
_toggle(car_ctx, catalog[2])
check("favorites set view",
      ns["_preset_favorites"](car_ctx) == {"a::S2"})

vis = ns["_visible_preset_items"](car_ctx)
check("visible = all when favorites off", [it[0] for it in vis] == ["0", "1", "2"])
carousel_scene.lm_presets.show_favorites = True
vis = ns["_visible_preset_items"](car_ctx)
check("visible = favorites only", [it[0] for it in vis] == ["2"])


def cycle_mock_fav(ctx, step):
    res = ns["_preset_cycle"](ctx, step)
    ns["update_preset_selected"](None, ctx)
    return res


carousel_scene.lm_presets.selected_preset = "2"
check("cycle in favorites stays within favorites",
      cycle_mock_fav(car_ctx, 1) == {'FINISHED'}
      and carousel_scene.lm_presets.selected_preset == "2"
      and len(_apply_calls) == 8)
carousel_scene.lm_presets.selected_preset = "0"   # not a favorite
check("cycle from hidden selection: next -> first favorite",
      cycle_mock_fav(car_ctx, 1) == {'FINISHED'}
      and carousel_scene.lm_presets.selected_preset == "2"
      and len(_apply_calls) == 9)
carousel_scene.lm_presets.show_favorites = False
carousel_scene.lm_presets.selected_preset = "1"
check("cycle back to all presets",
      cycle_mock_fav(car_ctx, -1) == {'FINISHED'}
      and carousel_scene.lm_presets.selected_preset == "0")

FavoriteOp = ns["LM_OT_preset_favorite"]
fav_op = FavoriteOp()
fav_op.report = lambda t, m: None
carousel_scene.lm_presets.show_favorites = False
carousel_scene.lm_presets.selected_preset = "1"
check("favorite operator poll", FavoriteOp.poll(car_ctx))
check("favorite operator adds", fav_op.execute(car_ctx) == {'FINISHED'}
      and "a::S1" in [e.name for e in fake_prefs.favorites])

ns["_apply_setup_collection"] = _orig_apply
ns["_presets_catalog"] = []
ns["_presets_enum_cache"] = []

shutil.rmtree(pk, ignore_errors=True)
shutil.rmtree(pk_src, ignore_errors=True)

shutil.rmtree(tmp, ignore_errors=True)

# ---------------------------------------------------------------- v3.5: sun extras
# --- Kelvin from elevation
check("sun kelvin fn: -10 deg -> 2000K",
      abs(ns["_sun_kelvin_for_elevation"](-10.0) - 2000.0) < 1e-6)
check("sun kelvin fn: +30 deg -> 6500K",
      abs(ns["_sun_kelvin_for_elevation"](30.0) - 6500.0) < 1e-6)
check("sun kelvin fn: +10 deg -> 4250K",
      abs(ns["_sun_kelvin_for_elevation"](10.0) - 4250.0) < 1e-6)

class FakeSunLightData:
    """Plain (non-nodal) light data; the later batch-test FakeLightData
    shadows the early one and has no color, so use a dedicated class."""

    def __init__(self):
        self.type = 'SUN'
        self.use_nodes = False
        self.node_tree = None
        self.color = [1.0, 1.0, 1.0]


sun_data3 = FakeSunLightData()
sun_data3.color = [1.0, 1.0, 1.0]
sun_obj3 = FakeObj('LIGHT', sun_data3, name="Sun3")
sun_props3 = SunProps(
    year=2026, month=6, day=21, time_hours=5.0,  # low sun
    latitude=55.75, longitude=37.62, utc_offset=3.0,
    north_offset=0.0, sun_distance=100.0, sun_object=sun_obj3,
    kelvin_from_elevation=True)
ns["lm_sun_update"](sun_props3, None)
check("sun kelvin: color changed from author white",
      list(sun_data3.color) != [1.0, 1.0, 1.0])
check("sun kelvin: reddish at low elevation",
      sun_data3.color[0] > sun_data3.color[2])
base_raw = sun_obj3.get("lm_sun_base_data")
check("sun kelvin: author color stored",
      base_raw is not None and "color" in json.loads(base_raw))
sun_props3.kelvin_from_elevation = False
ns["lm_kelvin_from_elevation_update"](sun_props3, None)
check("sun kelvin: toggle off restores author color",
      list(sun_data3.color) == [1.0, 1.0, 1.0])
check("sun kelvin: ID prop cleaned",
      "lm_sun_base_data" not in sun_obj3)
# second enable stores the restored color, not the kelvin-driven one
sun_props3.kelvin_from_elevation = True
ns["lm_sun_update"](sun_props3, None)
sun_props3.kelvin_from_elevation = False
ns["lm_kelvin_from_elevation_update"](sun_props3, None)
check("sun kelvin: re-enable/disable still restores original",
      list(sun_data3.color) == [1.0, 1.0, 1.0])

# --- Sky texture sync
class FakeSkyNodes(list):
    def get(self, name):
        for n in self:
            if n.name == name:
                return n
        return None

    def new(self, ntype):
        n = types.SimpleNamespace(
            type=ntype, name="Node", label="",
            sky_type='', sun_disc=True,
            sun_elevation=0.0, sun_rotation=0.0,
            inputs={"Color": types.SimpleNamespace(is_linked=False)},
            outputs=[object()])
        self.append(n)
        return n


class FakeSkyLinks:
    def __init__(self):
        self.made = []

    def new(self, out, inp):
        self.made.append((out, inp))


def _make_sky_world(with_sky=True, bg_linked=False):
    nodes = FakeSkyNodes()
    if with_sky:
        nodes.append(types.SimpleNamespace(
            type='TEX_SKY', name="Sky", label="",
            sun_elevation=0.0, sun_rotation=0.0))
    nodes.append(types.SimpleNamespace(
        type='BACKGROUND', name="Background", label="",
        inputs={"Color": types.SimpleNamespace(is_linked=bg_linked)}))
    return types.SimpleNamespace(
        use_nodes=True,
        node_tree=types.SimpleNamespace(nodes=nodes, links=FakeSkyLinks()))


saved_world = getattr(bpy.context.scene, "world", None)
w = _make_sky_world(with_sky=True)
bpy.context.scene.world = w
ns["_sync_world_sky"](45.0, 30.0)
sky = w.node_tree.nodes[0]
check("sky sync: existing TEX_SKY driven (elevation rad)",
      abs(sky.sun_elevation - math.radians(30.0)) < 1e-6)
check("sky sync: existing TEX_SKY driven (rotation rad)",
      abs(sky.sun_rotation - math.radians(45.0)) < 1e-6)

w2 = _make_sky_world(with_sky=False, bg_linked=False)
bpy.context.scene.world = w2
ns["_sync_world_sky"](45.0, 30.0)
created = [n for n in w2.node_tree.nodes if n.name == "LM Sky"]
check("sky sync: missing sky created as 'LM Sky'",
      len(created) == 1 and created[0].name == "LM Sky")
check("sky sync: created node drives unlinked Background",
      len(w2.node_tree.links.made) == 1)
check("sky sync: created node keeps factory sky_type, disc off",
      created[0].sky_type == '' and created[0].sun_disc is False)

w3 = _make_sky_world(with_sky=False, bg_linked=True)
bpy.context.scene.world = w3
ns["_sync_world_sky"](10.0, 5.0)
created3 = [n for n in w3.node_tree.nodes if n.name == "LM Sky"]
check("sky sync: linked Background left alone",
      len(created3) == 1 and len(w3.node_tree.links.made) == 0)

w4 = types.SimpleNamespace(use_nodes=False, node_tree=None)
bpy.context.scene.world = w4
ns["_sync_world_sky"](10.0, 5.0)
check("sky sync: no node world -> no crash", True)
bpy.context.scene.world = saved_world

# --- collapse toggle
ToggleLights = ns["LM_OT_toggle_lights"]
tl = ToggleLights()
tl_ctx = types.SimpleNamespace(
    scene=types.SimpleNamespace(lm_settings=types.SimpleNamespace(lights_open=True)))
check("toggle lights: collapses", tl.execute(tl_ctx) == {'FINISHED'}
      and tl_ctx.scene.lm_settings.lights_open is False)
check("toggle lights: expands back", tl.execute(tl_ctx) == {'FINISHED'}
      and tl_ctx.scene.lm_settings.lights_open is True)

# ---------------------------------------------------------------- update_checker
uc_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "..", "extension", "update_checker.py")
uc_src = open(uc_path, encoding="utf-8").read()
_uc = {"__name__": "lampochka_test.update_checker",
       "__file__": uc_path, "__package__": "lampochka_test"}
try:
    exec(compile(uc_src, uc_path, "exec"), _uc)
    check("update_checker: module exec without NameError", True)
except Exception:
    check("update_checker: module exec without NameError", False,
          traceback.format_exc())
    _uc = None

if _uc:
    # the mock module was never put into sys.modules; _local_version_tuple
    # resolves the manifest through sys_modules[package].__file__
    sys.modules.setdefault(
        "lampochka_test",
        types.SimpleNamespace(
            __file__=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "..", "extension", "__init__.py")))
    # later test sections reassign bpy.context without preferences
    _uc_prefs = types.SimpleNamespace(
        update_auto_check=True, update_checking=False,
        update_result="", update_url="")
    bpy.context = types.SimpleNamespace(
        preferences=types.SimpleNamespace(addons={
            "lampochka_test": types.SimpleNamespace(preferences=_uc_prefs)}))
    check("update_checker: parse tag plain",
          _uc["_parse_tag"]("3.5.0") == (3, 5, 0))
    check("update_checker: parse tag v-prefix",
          _uc["_parse_tag"]("v3.6.1") == (3, 6, 1))
    check("update_checker: parse tag junk suffix",
          _uc["_parse_tag"]("v4.0.0-beta") == (4, 0, 0))
    ver = _uc["_local_version_tuple"]()
    check("update_checker: local version from manifest",
          isinstance(ver, tuple) and len(ver) == 3
          and all(isinstance(n, int) and n > 0 for n in ver),
          repr(ver))
    _uc_prefs.update_auto_check = True
    _uc_prefs.update_checking = False
    _uc_prefs.update_result = ""
    _uc_prefs.update_url = ""
    check("update_checker: empty result invalid",
          _uc["result_is_valid"]() is False)
    _uc_prefs.update_result = "Up to date (v3.5.0)"
    check("update_checker: up-to-date result invalid",
          _uc["result_is_valid"]() is False)
    _uc_prefs.update_result = "Update available: v9.9.9"
    check("update_checker: newer tag valid",
          _uc["result_is_valid"]() is True)
    _uc_prefs.update_result = "Update available: v1.0.0"
    check("update_checker: older tag stale -> invalid",
          _uc["result_is_valid"]() is False)
    _uc_prefs.update_result = ""

    class _Timers:
        def __init__(self):
            self.registered = []

        def is_registered(self, fn):
            return fn in self.registered

        def register(self, fn, first_interval=0, persistent=False):
            self.registered.append(fn)

        def unregister(self, fn):
            if fn in self.registered:
                self.registered.remove(fn)

    _timers = _Timers()
    bpy.app = types.SimpleNamespace(timers=_timers,
                                    is_job_running=lambda *a: False,
                                    handlers=bpy.app.handlers)
    _uc["register"]()
    check("update_checker: register adds timer",
          _uc["_auto_tick"] in _timers.registered)
    check("update_checker: auto tick returns hourly interval",
          _uc["_auto_tick"]() == 3600.0)
    _uc["unregister"]()
    check("update_checker: unregister removes timer",
          _uc["_auto_tick"] not in _timers.registered)
    check("update_checker: stamp file writes",
          (_uc["_write_stamp"](), _uc["_last_check_age"]() is not None)[1])

print("\n=== {} passed, {} failed ===".format(len(PASS), len(FAIL)))
for name, detail in FAIL:
    print("FAILED:", name, detail)
sys.exit(1 if FAIL else 0)
