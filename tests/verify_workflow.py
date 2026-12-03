"""Bracelet-style workflow: bake one link (shared by 30 linked duplicates) then the clasp, toggle
Original/Baked, compare renders, export FBX + optimized GLB, clear a bake, re-import the GLB.
Run: ./run_blender.sh tests/verify_workflow.py -- <out_dir>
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
gl = bpy.ops.export_scene.gltf.get_rna_type().properties.keys()
R["gltf_props_found"] = [k for k in ("export_image_format", "export_jpeg_quality", "export_image_quality",
                                     "export_draco_mesh_compression_enable", "export_apply") if k in gl]


def new_mat(name):
    m = bpy.data.materials.new(name)
    if m.node_tree is None:
        m.use_nodes = True
    m.node_tree.nodes.clear()
    return m, m.node_tree, m.node_tree.nodes.new("ShaderNodeOutputMaterial")


def principled(nt, color, metal, rough):
    p = nt.nodes.new("ShaderNodeBsdfPrincipled")
    p.inputs["Base Color"].default_value = color
    p.inputs["Metallic"].default_value = metal
    p.inputs["Roughness"].default_value = rough
    return p


# Link material: gold / enamel split by a Color Ramp on Object Z, scratches via noise bump
mL, nt, out = new_mat("Gold")
tc = nt.nodes.new("ShaderNodeTexCoord")
sep = nt.nodes.new("ShaderNodeSeparateXYZ")
nt.links.new(tc.outputs["Object"], sep.inputs[0])
ramp = nt.nodes.new("ShaderNodeValToRGB")
ramp.color_ramp.elements[0].position, ramp.color_ramp.elements[1].position = 0.0, 0.02
nt.links.new(sep.outputs["Z"], ramp.inputs[0])
gold = principled(nt, (1.0, 0.7, 0.25, 1), 1.0, 0.25)
enamel = principled(nt, (0.05, 0.1, 0.6, 1), 0.0, 0.4)
mix = nt.nodes.new("ShaderNodeMixShader")
nt.links.new(ramp.outputs["Color"], mix.inputs[0])
nt.links.new(enamel.outputs[0], mix.inputs[1])
nt.links.new(gold.outputs[0], mix.inputs[2])
nt.links.new(mix.outputs[0], out.inputs["Surface"])
noi = nt.nodes.new("ShaderNodeTexNoise")
noi.inputs["Scale"].default_value = 80
bump = nt.nodes.new("ShaderNodeBump")
bump.inputs["Strength"].default_value = 0.15
nt.links.new(noi.outputs["Fac"], bump.inputs["Height"])
nt.links.new(bump.outputs[0], gold.inputs["Normal"])

# Clasp: plain silver + procedural engraving material
mS, nt, out = new_mat("Silver")
nt.links.new(principled(nt, (0.9, 0.9, 0.92, 1), 1.0, 0.15).outputs[0], out.inputs["Surface"])
mE, nt, out = new_mat("Engraving")
wave = nt.nodes.new("ShaderNodeTexWave")
wave.inputs["Scale"].default_value = 12
pe = principled(nt, (0.2, 0.2, 0.2, 1), 1.0, 0.5)
nt.links.new(wave.outputs["Fac"], pe.inputs["Roughness"])
nt.links.new(wave.outputs["Color"], pe.inputs["Base Color"])
nt.links.new(pe.outputs[0], out.inputs["Surface"])

bpy.ops.mesh.primitive_torus_add(major_radius=0.12, minor_radius=0.03, major_segments=64, minor_segments=24)
link = bpy.context.object
link.name = "Link"
link.data.materials.append(mL)
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.reset()  # every face overlaps the whole 0-1 tile
bpy.ops.object.mode_set(mode="OBJECT")
bpy.ops.object.shade_smooth()
link.scale = (1, 1, 0.6)
links = [link]
for i in range(1, 30):  # linked duplicates around a circle, alternating 90 deg
    d = link.copy()
    sc.collection.objects.link(d)
    a = i / 30 * math.tau
    d.location = (math.cos(a) * 1.1, math.sin(a) * 1.1, 0)
    d.rotation_euler = (math.pi / 2 * (i % 2), 0, a + math.pi / 2)
    links.append(d)
link.location = (1.1, 0, 0)
link.rotation_euler = (0, 0, math.pi / 2)
sub = None
for d in links:  # heavy: subdivision on every link (makes the GLB big)
    m = d.modifiers.new("Subsurf", "SUBSURF")
    m.levels = m.render_levels = 2

bpy.ops.mesh.primitive_cube_add(size=0.25, location=(-1.1, 0, 0))
clasp = bpy.context.object
clasp.name = "Clasp"
clasp.data.materials.append(mS)
clasp.data.materials.append(mE)
for p in clasp.data.polygons:
    p.material_index = 1 if p.normal.z > 0.5 else 0
bev = clasp.modifiers.new("Bevel", "BEVEL")
bev.width, bev.segments = 0.02, 4


# Gem: glass with a noise tint (complex -> baked, but must stay glass: transmission + IOR carried over)
mG, nt, out = new_mat("Sapphire")
gl = nt.nodes.new("ShaderNodeBsdfGlass")
gl.inputs["IOR"].default_value = 1.77
nz = nt.nodes.new("ShaderNodeTexNoise")
cr = nt.nodes.new("ShaderNodeValToRGB")
cr.color_ramp.elements[0].color = (0.02, 0.05, 0.5, 1)
cr.color_ramp.elements[1].color = (0.1, 0.2, 0.9, 1)
nt.links.new(nz.outputs["Fac"], cr.inputs[0])
nt.links.new(cr.outputs["Color"], gl.inputs["Color"])
nt.links.new(gl.outputs[0], out.inputs["Surface"])
bpy.ops.mesh.primitive_ico_sphere_add(radius=0.06, subdivisions=2, location=(-1.1, 0, 0.16))
gem = bpy.context.object
gem.name = "Gem"
gem.data.materials.append(mG)

bpy.ops.object.camera_add(location=(0, -3.4, 2.4), rotation=(math.radians(55), 0, 0))
sc.camera = bpy.context.object
bpy.ops.object.light_add(type="SUN", rotation=(math.radians(40), math.radians(20), math.radians(30)))
bpy.context.object.data.energy = 3
sc.world = sc.world or bpy.data.worlds.new("W")
sc.world.color = (0.35, 0.35, 0.35)
sc.render.engine = "CYCLES"
sc.cycles.samples = 32
sc.cycles.use_denoising = False
sc.render.resolution_x, sc.render.resolution_y = 480, 320
blend = os.path.join(OUT, "bracelet.blend")
bpy.ops.wm.save_as_mainfile(filepath=blend)  # relative //AutoBake_* folders need a saved file


def render(path):
    sc.render.filepath = path
    bpy.ops.render.render(write_still=True)
    im = bpy.data.images.load(path, check_existing=False)
    a = np.empty(im.size[0] * im.size[1] * 4, np.float32)
    im.pixels.foreach_get(a)
    bpy.data.images.remove(im)
    return a.reshape(-1, 4)[:, :3]


def select(objs):
    for o in sc.objects:
        o.select_set(o in objs)
    bpy.context.view_layer.objects.active = objs[0]


s = sc.autobake
src_polys = len(link.data.polygons)
# 1. bake one link -> all 30 linked duplicates switch to the baked material
select([link])
R["bake_link"] = list(bpy.ops.object.autobake_bake())
R["link_slots"] = [sl.material.name for sl in link.material_slots]
R["dup_slots"] = [sl.material.name for sl in links[7].material_slots]
R["link_uvs"] = [l.name for l in link.data.uv_layers]
# 2. bake the clasp (plain Silver must stay, Engraving -> Engraving_Baked)
select([clasp, gem])
R["bake_clasp"] = list(bpy.ops.object.autobake_bake())
R["clasp_slots"] = [sl.material.name for sl in clasp.material_slots]
pg = next(n for n in gem.material_slots[0].material.node_tree.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled")
R["gem_baked"] = dict(mat=gem.material_slots[0].material.name, transmission=round(pg.inputs["Transmission Weight"].default_value, 3), ior=round(pg.inputs["IOR"].default_value, 3))
R["textures"] = sorted(os.path.relpath(os.path.join(d, f), os.path.join(OUT, "AutoBake_Textures")).replace(os.sep, "/") for d, _, fs in os.walk(os.path.join(OUT, "AutoBake_Textures")) for f in fs)
# 3. toggle + compare renders
select(links + [clasp])
bpy.ops.object.autobake_show(which="original")
R["after_toggle_original"] = [link.material_slots[0].material.name, clasp.material_slots[1].material.name]
before = render(os.path.join(OUT, "original.png"))
bpy.ops.object.autobake_show(which="baked")
after = render(os.path.join(OUT, "baked.png"))
R["render_mean_abs_diff"] = float(np.abs(before - after).mean())
# 4. export FBX + GLB (budget 300k tris, 50 MB)
select(links + [clasp, gem])
s.export_name = "Bracelet"
s.glb_tri_budget = 300000
R["export"] = list(bpy.ops.object.autobake_export())
root = os.path.join(OUT, "AutoBake_Export")
R["export_tree"] = sorted(os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")
                          for d, _, fs in os.walk(root) for f in fs)
R["c4d_guide_materials"] = open(os.path.join(root, "FBX", "Bracelet", "README_C4D.txt"),
                                encoding="utf-8").read().split("Materials")[-1].strip().splitlines()
js = json.loads(open(os.path.join(root, "GLB", "Bracelet.glb"), "rb").read()[20:20 + int.from_bytes(open(os.path.join(root, "GLB", "Bracelet.glb"), "rb").read()[12:16], "little")])
R["glb_extensions"] = js.get("extensionsUsed", [])
R["glb_readme"] = [l for l in open(os.path.join(root, "GLB", "Bracelet_README.txt"), encoding="utf-8").read().splitlines() if "Amazon" in l]
R["scene_untouched"] = dict(polys=len(link.data.polygons) == src_polys, mods=[m.type for m in link.modifiers],
                            objects=len(sc.objects), leftover_copies=[o.name for o in bpy.data.objects
                                                                      if "__ab" in o.name])
s.c4d_renderer, s.export_glb, s.export_name = "VRAY", False, "BraceletVRay"
select(links + [clasp, gem])
R["vray_export"] = list(bpy.ops.object.autobake_export())
_vd = os.path.join(OUT, "AutoBake_Export", "FBX", "BraceletVRay")
R["vray_files"] = sorted(os.path.relpath(os.path.join(d, f), _vd).replace(os.sep, "/") for d, _, fs in os.walk(_vd) for f in fs)
R["vray_guide"] = open(os.path.join(_vd, "README_C4D.txt"), encoding="utf-8").read()
s.export_glb = True
select(links + [clasp, gem])
s.export_fbx, s.amazon_target_mb, s.export_name, s.glb_profile = False, 1.0, "BraceletCap", "AMAZON"
R["cap_export"] = list(bpy.ops.object.autobake_export())
R["cap_log"] = [l.strip() for l in open(os.path.join(OUT, "AutoBake_Export", "GLB", "BraceletCap_README.txt"),
                encoding="utf-8").read().splitlines() if "try" in l or "check FAIL" in l or "MB (your cap" in l or "still over" in l]
s.export_fbx, s.amazon_target_mb = True, 25.0
# 5. clear bake on clasp
select([clasp])
bpy.ops.object.autobake_clear()
R["clasp_after_clear"] = dict(slots=[sl.material.name for sl in clasp.material_slots],
                              uvs=[l.name for l in clasp.data.uv_layers])
# 6. re-import GLB
new = bpy.data.scenes.new("glb")
with bpy.context.temp_override(scene=new, view_layer=new.view_layers[0]):
    bpy.ops.import_scene.gltf(filepath=os.path.join(root, "GLB", "Bracelet.glb"))
meshes = {o.data.name for o in new.objects if o.type == "MESH"}
R["scene_after_amazon"] = dict(link_mats=[sl.material.name for sl in link.material_slots], loc=tuple(round(v, 3) for v in link.location), images=len(bpy.data.images), materials=sorted(m.name for m in bpy.data.materials if m.users))
R["glb_reimport"] = dict(objects=len([o for o in new.objects if o.type == "MESH"]), unique_meshes=len(meshes),
                         tris=sum(len(m.polygons) for m in bpy.data.meshes if m.name in meshes),
                         materials=sorted({m.name for o in new.objects if o.type == "MESH"
                                           for m in o.data.materials}))
# 7. auto-fit: force a tiny target so it has to shrink textures, then triangles
bpy.context.window.scene = sc if bpy.context.window else None
select(links + [clasp])
s.export_fbx, s.glb_target_mb, s.export_name, s.glb_profile = False, 0.4, "BraceletTiny", "WEB"
R["export_tiny"] = list(bpy.ops.object.autobake_export())
R["tiny_log"] = open(os.path.join(root, "GLB", "BraceletTiny_README.txt"),
                     encoding="utf-8").read().splitlines()[-5:]
print("RESULT " + json.dumps(R, indent=1))
