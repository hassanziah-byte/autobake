"""A bevelled link face with a hole (magnetic-bracelet style), baked, exported with the Amazon profile at a triangle limit
that forces heavy decimation. The re-imported GLB is rendered next to the original: shading must not smear
(the 'dark wedge'). Reports render difference of full-detail vs GLB.
Run: ./run_blender.sh tests/verify_decimate_shading.py -- <out_dir> [tri_limit]
"""
import bpy, sys, os, json, importlib.util, math
import numpy as np

args = sys.argv[sys.argv.index("--") + 1:]
OUT = os.path.abspath(args[0])
LIMIT = int(args[1]) if len(args) > 1 else 6000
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

m = bpy.data.materials.new("Copper")
m.use_nodes = True
nt = m.node_tree
p = nt.nodes.get("Principled BSDF")
p.inputs["Base Color"].default_value = (0.9, 0.45, 0.3, 1)
p.inputs["Metallic"].default_value = 1.0
nz = nt.nodes.new("ShaderNodeTexNoise")
nz.inputs["Scale"].default_value = 60
mr = nt.nodes.new("ShaderNodeMapRange")
mr.inputs["To Min"].default_value, mr.inputs["To Max"].default_value = 0.25, 0.4
nt.links.new(nz.outputs["Fac"], mr.inputs[0])
nt.links.new(mr.outputs[0], p.inputs["Roughness"])
ham = nt.nodes.new("ShaderNodeTexVoronoi")  # hammered dents -> baked normal map
ham.inputs["Scale"].default_value = 18
bmp = nt.nodes.new("ShaderNodeBump")
bmp.inputs["Strength"].default_value = 0.25
nt.links.new(ham.outputs["Distance"], bmp.inputs["Height"])
nt.links.new(bmp.outputs[0], p.inputs["Normal"])

HARD = os.environ.get("AB_TEST_HARD", "1") == "1"
bpy.ops.mesh.primitive_cube_add(size=1)
link = bpy.context.object
link.name = "LinkFace"
link.scale = (0.6, 1.0, 0.25)
bpy.ops.object.transform_apply(scale=True)
if HARD:
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.mesh.subdivide(number_cuts=24)  # dense flat faces, like a modelled link
    bpy.ops.object.mode_set(mode="OBJECT")
    bv = link.modifiers.new("Bevel", "BEVEL")
    bv.width, bv.segments, bv.limit_method = 0.04, 6, "ANGLE"
    bpy.ops.object.modifier_apply(modifier="Bevel")
bpy.ops.mesh.primitive_cylinder_add(radius=0.09, depth=1.0, vertices=48, location=(0.12, -0.3, 0))
cut = bpy.context.object
bo = link.modifiers.new("Hole", "BOOLEAN")
bo.object, bo.operation = cut, "DIFFERENCE"
bpy.context.view_layer.objects.active = link
bpy.ops.object.modifier_apply(modifier="Hole")
bpy.data.objects.remove(cut)
if not HARD:
    bv = link.modifiers.new("Bevel", "BEVEL")
    bv.width, bv.segments, bv.limit_method = 0.04, 6, "ANGLE"
    sd = link.modifiers.new("Subdivision", "SUBSURF")
    sd.levels = sd.render_levels = 2
for _o in sc.objects:
    _o.select_set(_o == link)
bpy.context.view_layer.objects.active = link
bpy.ops.object.shade_smooth()
link.data.materials.clear()
link.data.materials.append(m)
for poly in link.data.polygons:
    poly.material_index = 0
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.smart_project()
bpy.ops.object.mode_set(mode="OBJECT")

bpy.ops.object.camera_add(location=(0.5, -0.6, 1.8))
cam = bpy.context.object
bpy.ops.object.empty_add(location=(0, 0, 0))
tr = cam.constraints.new("TRACK_TO")
tr.target, tr.track_axis, tr.up_axis = bpy.context.object, "TRACK_NEGATIVE_Z", "UP_Y"
sc.camera = cam
bpy.ops.object.light_add(type="AREA", location=(-2.5, 0.2, 0.9))
bpy.context.object.data.energy, bpy.context.object.data.size = 300, 2
sc.world = sc.world or bpy.data.worlds.new("W")
sc.world.color = (0.25, 0.25, 0.25)
sc.render.engine = "CYCLES"
sc.cycles.samples = 32
sc.cycles.use_denoising = False
sc.render.resolution_x = sc.render.resolution_y = 400
bpy.ops.wm.save_as_mainfile(filepath=os.path.join(OUT, "link.blend"))


def render(path):
    sc.render.filepath = path
    bpy.ops.render.render(write_still=True)
    im = bpy.data.images.load(path, check_existing=False)
    a = np.empty(im.size[0] * im.size[1] * 4, np.float32)
    im.pixels.foreach_get(a)
    bpy.data.images.remove(im)
    return a.reshape(-1, 4)[:, :3]


for o in sc.objects:
    o.select_set(o == link)
bpy.context.view_layer.objects.active = link
bpy.ops.object.autobake_bake()
full = render(os.path.join(OUT, "full_detail.png"))
s = sc.autobake
s.export_fbx, s.export_glb, s.glb_profile, s.amazon_tris = False, True, "AMAZON", LIMIT
s.amazon_align, s.export_name = "NONE", "Link"
R["export"] = list(bpy.ops.object.autobake_export())
fp = os.path.join(OUT, "AutoBake_Export", "GLB", "Link.glb")
R["glb_log"] = [l.strip() for l in open(os.path.join(OUT, "AutoBake_Export", "GLB", "Link_README.txt"),
                                        encoding="utf-8").read().splitlines() if "Amazon" in l and "check INFO" not in l]
link.hide_render = True
before = set(bpy.data.objects)
bpy.ops.import_scene.gltf(filepath=fp)
imp = [o for o in bpy.data.objects if o not in before and o.type == "MESH"]
R["glb_tris"] = sum(len(o.data.polygons) for o in imp)


def lean(me):
    """Area-weighted mean angle (deg) between each corner's shading normal and its face's true normal."""
    n = len(me.loops)
    cn = np.empty(n * 3, np.float32)
    me.corner_normals.foreach_get("vector", cn)
    cn = cn.reshape(-1, 3)
    pn = np.empty(len(me.polygons) * 3, np.float32)
    me.polygons.foreach_get("normal", pn)
    pn = pn.reshape(-1, 3)
    area = np.empty(len(me.polygons), np.float32)
    me.polygons.foreach_get("area", area)
    ls = np.empty(len(me.polygons), np.int32)
    me.polygons.foreach_get("loop_start", ls)
    tot = np.empty(len(me.polygons), np.int32)
    me.polygons.foreach_get("loop_total", tot)
    poly_of_loop = np.repeat(np.arange(len(me.polygons)), tot)
    cosang = np.clip((cn * pn[poly_of_loop]).sum(1), -1, 1)
    ang = np.degrees(np.arccos(cosang))
    per_poly = np.bincount(poly_of_loop, weights=ang) / tot
    big = per_poly > 10
    return round(float((per_poly * area).sum() / area.sum()), 3), round(float(area[big].sum() / area.sum() * 100), 2)


dg = bpy.context.evaluated_depsgraph_get()
hi = link.evaluated_get(dg).to_mesh()
R["lean_full_deg, pct_area_over10deg"] = lean(hi)
link.evaluated_get(dg).to_mesh_clear()
R["lean_glb_deg, pct_area_over10deg"] = lean(imp[0].data)
low = render(os.path.join(OUT, "glb.png"))
d = np.abs(full - low).mean(axis=1)
R["mean_abs_diff"] = float(d.mean())
R["p99_abs_diff"] = float(np.percentile(d, 99))
R["pixels_off_by_10pct"] = float((d > 0.1).mean())
print("RESULT " + json.dumps(R, indent=1))
