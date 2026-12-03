"""Originals must survive save/reopen, and lost originals (files baked with older versions) must be recoverable.
Run: ./run_blender.sh tests/verify_recover.py -- <out_dir>
"""
import bpy, sys, os, json, importlib.util

OUT = os.path.abspath(sys.argv[sys.argv.index("--") + 1])
os.makedirs(OUT, exist_ok=True)
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("autobake", os.path.join(HERE, "..", "extension", "__init__.py"))
ab = importlib.util.module_from_spec(spec)
sys.modules["autobake"] = ab
spec.loader.exec_module(ab)
ab.register()
R = {}


def scene():
    for coll in (bpy.data.objects, bpy.data.meshes, bpy.data.materials, bpy.data.images):
        for x in list(coll):
            coll.remove(x)
    m = bpy.data.materials.new("Copper Hammered")
    m.use_nodes = True
    nt = m.node_tree
    n = nt.nodes.new("ShaderNodeTexNoise")
    nt.links.new(n.outputs["Color"], nt.nodes["Principled BSDF"].inputs["Base Color"])
    bpy.ops.mesh.primitive_cube_add()
    ob = bpy.context.object
    ob.name = "Link"
    ob.data.materials.append(m)
    bpy.context.scene.autobake.resolution = "1024"
    return ob


def select(ob):
    for o in bpy.context.scene.objects:
        o.select_set(o == ob)
    bpy.context.view_layer.objects.active = ob


def reopen(path):
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    return bpy.data.objects["Link"]


# 1. new behaviour: original survives save + reopen
ob = scene()
library = os.path.join(OUT, "library.blend")
bpy.ops.wm.save_as_mainfile(filepath=library)  # a file that still has the original (like 7x Arrow Hammered.blend)
select(ob)
bpy.ops.object.autobake_bake()
R["fake_user_after_bake"] = bpy.data.materials["Copper Hammered"].use_fake_user
ob = reopen(os.path.join(OUT, "new.blend"))
select(ob)
bpy.ops.object.autobake_show(which="original")
R["new_file_original_after_reopen"] = ob.material_slots[0].material.name

# 2. old-version file: original had no fake user -> purged on save
ob = scene()
select(ob)
bpy.ops.object.autobake_bake()
bpy.data.materials["Copper Hammered"].use_fake_user = False
ob = reopen(os.path.join(OUT, "old.blend"))
select(ob)
R["old_missing"] = ab.missing_originals(ob)
R["old_show_original"] = list(bpy.ops.object.autobake_show(which="original"))
R["old_slot_after_show"] = ob.material_slots[0].material.name
log = []
bpy.context.scene.render.engine = "CYCLES"
R["old_rebake_result"] = ab.bake_in_place(bpy.context, ob, bpy.context.scene.autobake,
                                          os.path.join(OUT, "tex"), log)
R["old_rebake_log"] = log
R["recover_poll"] = ab.AUTOBAKE_OT_recover.poll(bpy.context)
R["recover"] = list(bpy.ops.object.autobake_recover(filepath=library))
R["missing_after_recover"] = ab.missing_originals(ob)
bpy.ops.object.autobake_show(which="original")
R["slot_after_recover_show_original"] = ob.material_slots[0].material.name
select(ob)
R["rebake"] = list(bpy.ops.object.autobake_bake())
R["slot_after_rebake"] = ob.material_slots[0].material.name
ob = reopen(os.path.join(OUT, "old_fixed.blend"))
R["original_kept_after_second_save"] = bpy.data.materials.get("Copper Hammered") is not None
print("RESULT " + json.dumps(R, indent=1))
