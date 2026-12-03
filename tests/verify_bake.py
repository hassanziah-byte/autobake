"""End-to-end check: build a nasty scene (overlapping + out-of-tile UVs, mixed materials, Color Ramp masks,
scaled textures, bump, plain material), render it, run AutoBake, render the baked copies from the same camera
and compare. Also re-imports the FBX and checks textures are wired.
Run: ./run_blender.sh tests/verify_bake.py -- <out_dir>   (0.3 layout: in-place bake, FBX/<scene>/ package)
"""
import bpy, bmesh, sys, os, json, importlib.util, math
import numpy as np

OUT = os.path.abspath(sys.argv[sys.argv.index("--") + 1])
os.makedirs(OUT, exist_ok=True)
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("autobake", os.path.join(HERE, "..", "extension", "__init__.py"))
ab = importlib.util.module_from_spec(spec)
sys.modules["autobake"] = ab
spec.loader.exec_module(ab)
ab.register()

for o in list(bpy.data.objects):
    bpy.data.objects.remove(o)
sc = bpy.context.scene
R = {}


def principled(nt, color=None, metal=0.0, rough=0.5):
    p = nt.nodes.new("ShaderNodeBsdfPrincipled")
    if color:
        p.inputs["Base Color"].default_value = color
    p.inputs["Metallic"].default_value = metal
    p.inputs["Roughness"].default_value = rough
    return p


def new_mat(name):
    m = bpy.data.materials.new(name)
    if m.node_tree is None:
        m.use_nodes = True
    m.node_tree.nodes.clear()
    out = m.node_tree.nodes.new("ShaderNodeOutputMaterial")
    return m, m.node_tree, out


# --- material A: checker image (Mapping x3, implicit UV) mixed with gold via Color Ramp mask on Generated Z + bump
grid = bpy.data.images.new("grid", 512, 512)
grid.generated_type = "COLOR_GRID"
mA, nt, out = new_mat("MaskedMix")
tc = nt.nodes.new("ShaderNodeTexCoord")
uvmap = nt.nodes.new("ShaderNodeUVMap")  # empty name -> implicit render UV
mp = nt.nodes.new("ShaderNodeMapping")
mp.inputs["Scale"].default_value = (3, 3, 3)
nt.links.new(uvmap.outputs[0], mp.inputs[0])
img = nt.nodes.new("ShaderNodeTexImage")
img.image = grid
nt.links.new(mp.outputs[0], img.inputs[0])
p1 = principled(nt, rough=0.6)
nt.links.new(img.outputs["Color"], p1.inputs["Base Color"])
p2 = principled(nt, color=(1.0, 0.6, 0.1, 1), metal=1.0, rough=0.2)
sep = nt.nodes.new("ShaderNodeSeparateXYZ")
nt.links.new(tc.outputs["Generated"], sep.inputs[0])
ramp = nt.nodes.new("ShaderNodeValToRGB")
ramp.color_ramp.elements[0].position = 0.45
ramp.color_ramp.elements[1].position = 0.55
nt.links.new(sep.outputs["Z"], ramp.inputs[0])
mix = nt.nodes.new("ShaderNodeMixShader")
nt.links.new(ramp.outputs["Color"], mix.inputs[0])
nt.links.new(p1.outputs[0], mix.inputs[1])
nt.links.new(p2.outputs[0], mix.inputs[2])
nt.links.new(mix.outputs[0], out.inputs["Surface"])
noi = nt.nodes.new("ShaderNodeTexNoise")
noi.inputs["Scale"].default_value = 30
bump = nt.nodes.new("ShaderNodeBump")
bump.inputs["Strength"].default_value = 0.3
nt.links.new(noi.outputs["Fac"], bump.inputs["Height"])
nt.links.new(bump.outputs[0], p1.inputs["Normal"])
nt.links.new(bump.outputs[0], p2.inputs["Normal"])

# --- material B: implicit-UV image at different scale (via TexCoord UV) -> base colour, noise -> roughness
mB, nt, out = new_mat("ScaledLabel")
tc = nt.nodes.new("ShaderNodeTexCoord")
mp = nt.nodes.new("ShaderNodeMapping")
mp.inputs["Scale"].default_value = (0.5, 1.5, 1)
nt.links.new(tc.outputs["UV"], mp.inputs[0])
img = nt.nodes.new("ShaderNodeTexImage")
img.image = grid
nt.links.new(mp.outputs[0], img.inputs[0])
pb = principled(nt)
nt.links.new(img.outputs["Color"], pb.inputs["Base Color"])
n2 = nt.nodes.new("ShaderNodeTexNoise")
n2.inputs["Scale"].default_value = 4
nt.links.new(n2.outputs["Fac"], pb.inputs["Roughness"])
nt.links.new(pb.outputs[0], out.inputs["Surface"])

# --- plain material
mP, nt, out = new_mat("PlainRed")
pp = principled(nt, color=(0.8, 0.05, 0.05, 1), rough=0.3)
nt.links.new(pp.outputs[0], out.inputs["Surface"])

# --- "Mug": cylinder with bevel modifier, every face UV reset to full 0-1 (all overlap), A faces scaled 2x
bpy.ops.mesh.primitive_cylinder_add(vertices=48, radius=0.5, depth=1.2, location=(-0.7, 0, 0))
mug = bpy.context.object
mug.name = "Mug"
for m in (mA, mB, mP):
    mug.data.materials.append(m)
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.reset()
bm = bmesh.from_edit_mesh(mug.data)
uvl = bm.loops.layers.uv.active
for f in bm.faces:
    c = f.calc_center_median()
    if abs(f.normal.z) > 0.9:
        f.material_index = 2 if c.z < 0 else 1  # bottom plain, top label
    else:
        f.material_index = 0
        for l in f.loops:
            l[uvl].uv = (l[uvl].uv.x * 2.0 - 0.5, l[uvl].uv.y * 2.0 - 0.5) # stretched outside the 0-1 tile
bmesh.update_edit_mesh(mug.data)
bpy.ops.object.mode_set(mode="OBJECT")
bev = mug.modifiers.new("Bevel", "BEVEL")
bev.width, bev.segments = 0.04, 3
bpy.ops.object.shade_smooth()

# --- "Cap": all plain -> must be exported untouched
bpy.ops.mesh.primitive_cube_add(size=0.6, location=(0.7, 0, 0))
cap = bpy.context.object
cap.name = "Cap"
cap.data.materials.append(mP)

# --- "Decal": gradient alpha mask (Color Ramp on Object X) + Add Shader glow (Emission shader)
mD, nt, out = new_mat("GlowDecal")
tc = nt.nodes.new("ShaderNodeTexCoord")
sep = nt.nodes.new("ShaderNodeSeparateXYZ")
nt.links.new(tc.outputs["Object"], sep.inputs[0])
ramp = nt.nodes.new("ShaderNodeValToRGB")
ramp.color_ramp.elements[0].position = 0.0
ramp.color_ramp.elements[1].position = 0.4
nt.links.new(sep.outputs["X"], ramp.inputs[0])
pd = principled(nt, color=(0.1, 0.3, 0.9, 1), rough=0.4)
nt.links.new(ramp.outputs["Color"], pd.inputs["Alpha"])
em = nt.nodes.new("ShaderNodeEmission")
em.inputs["Color"].default_value = (0.0, 1.0, 0.3, 1)
em.inputs["Strength"].default_value = 0.6
add = nt.nodes.new("ShaderNodeAddShader")
nt.links.new(pd.outputs[0], add.inputs[0])
nt.links.new(em.outputs[0], add.inputs[1])
nt.links.new(add.outputs[0], out.inputs["Surface"])
bpy.ops.mesh.primitive_plane_add(size=0.8, location=(0, -0.6, -0.4), rotation=(math.radians(90), 0, 0))
decal = bpy.context.object
decal.name = "Decal"
decal.data.materials.append(mD)

# --- camera / light / world
bpy.ops.object.camera_add(location=(0, -3.6, 1.4), rotation=(math.radians(72), 0, 0))
sc.camera = bpy.context.object
bpy.ops.object.light_add(type="SUN", rotation=(math.radians(40), math.radians(20), math.radians(30)))
bpy.context.object.data.energy = 3
sc.world = sc.world or bpy.data.worlds.new("W")
sc.world.color = (0.3, 0.3, 0.3)
sc.render.engine = "CYCLES"
sc.cycles.samples = 64
sc.cycles.use_denoising = False
sc.cycles.seed = 1
sc.render.resolution_x = sc.render.resolution_y = 320
sc.render.image_settings.file_format = "PNG"


def render(path):
    sc.render.filepath = path
    bpy.ops.render.render(write_still=True)
    im = bpy.data.images.load(path, check_existing=False)
    a = np.empty(im.size[0] * im.size[1] * 4, np.float32)
    im.pixels.foreach_get(a)
    bpy.data.images.remove(im)
    return a.reshape(-1, 4)[:, :3]


before = render(os.path.join(OUT, "before.png"))
src_mats = {m.name: len(m.node_tree.nodes) for m in (mA, mB, mP)}
bpy.ops.wm.save_as_mainfile(filepath=os.path.join(OUT, "stress.blend"))

# --- analyze + bake in place
for o in sc.objects:
    o.select_set(o.name in ("Mug", "Cap", "Decal"))
bpy.context.view_layer.objects.active = mug
R["analyze"] = list(bpy.ops.object.autobake_analyze())
s = sc.autobake
s.resolution = "2048"
R["bake"] = list(bpy.ops.object.autobake_bake())
R["engine_restored"] = sc.render.engine
R["sources_untouched"] = src_mats == {m.name: len(m.node_tree.nodes) for m in (mA, mB, mP)}
R["mug_still_has_bevel"] = [m.type for m in mug.modifiers]
for o in (mug, cap, decal):
    R[f"{o.name}_slots"] = [sl.material.name for sl in o.material_slots]
    R[f"{o.name}_uvs"] = [l.name for l in o.data.uv_layers]

after = render(os.path.join(OUT, "after.png"))
d = np.abs(before - after)
R["mean_abs_diff"] = float(d.mean())
R["p99_abs_diff"] = float(np.percentile(d, 99))
diff = bpy.data.images.new("diff", sc.render.resolution_x, sc.render.resolution_y)
dd = np.ones((d.shape[0], 4), np.float32)
dd[:, :3] = np.clip(d * 4, 0, 1)
diff.pixels.foreach_set(dd.ravel())
diff.filepath_raw = os.path.join(OUT, "diff_x4.png")
diff.file_format = "PNG"
diff.save()

# --- export, then re-import the FBX and check every texture resolves from Textures/<Part>/
s.export_name = ""
R["export"] = list(bpy.ops.object.autobake_export())
fbx = os.path.join(OUT, "AutoBake_Export", "FBX", sc.name, sc.name + ".fbx")
R["fbx_exists"] = os.path.isfile(fbx)
new = bpy.data.scenes.new("reimport")
with bpy.context.temp_override(scene=new, view_layer=new.view_layers[0]):
    bpy.ops.import_scene.fbx(filepath=fbx)
imp = {}
for o in new.objects:
    for m in o.data.materials:
        p = next((n for n in m.node_tree.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled"), None)
        if not p:
            continue
        row = {}
        for i in p.inputs:
            if i.name in ("Base Color", "Roughness", "Metallic", "Alpha") and i.is_linked:
                img = getattr(i.links[0].from_node, "image", None)
                if img:
                    path = bpy.path.abspath(img.filepath)
                    row[i.name] = "/".join(path.replace("\\", "/").split("/")[-3:]) + \
                        (" OK" if os.path.isfile(path) else " MISSING")
        nm = [n for n in m.node_tree.nodes if n.bl_idname == "ShaderNodeNormalMap"]
        row["NormalMap"] = bool(nm and nm[0].inputs["Color"].is_linked)
        imp[f"{o.name}/{m.name}"] = row
R["fbx_reimport"] = imp
sc.autobake.c4d_renderer, sc.autobake.export_glb, sc.autobake.export_name = "VRAY", False, "StressVRay"
R["vray_export"] = list(bpy.ops.object.autobake_export())
_vd = os.path.join(OUT, "AutoBake_Export", "FBX", "StressVRay")
R["vray_files"] = sorted(os.path.relpath(os.path.join(d, f), _vd).replace(os.sep, "/") for d, _, fs in os.walk(_vd) for f in fs)
R["vray_guide"] = open(os.path.join(_vd, "README_C4D.txt"), encoding="utf-8").read()
sc.autobake.export_glb = True
print("RESULT " + json.dumps(R, indent=1))
