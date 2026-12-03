"""Mirror (Y, Mirror U) + Subdivision + Curve deform object with a logo image on its original UVs plus an
Object-Z colour mask, like a magnetic bracelet link. Bake must match the render (no mirrored ghost / overlap).
Run: ./run_blender.sh tests/verify_modifiers.py -- <out_dir>
"""
import bpy, sys, os, json, importlib.util, math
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

# asymmetric "logo": generated UV grid (has letters/numbers, so a mirrored copy is obvious)
logo = bpy.data.images.new("logo", 1024, 1024)
logo.generated_type = "COLOR_GRID"
m = bpy.data.materials.new("Copper")
if m.node_tree is None:
    m.use_nodes = True
nt = m.node_tree
nt.nodes.clear()
out = nt.nodes.new("ShaderNodeOutputMaterial")
tex = nt.nodes.new("ShaderNodeTexImage")
tex.image = logo
p1 = nt.nodes.new("ShaderNodeBsdfPrincipled")
p1.inputs["Metallic"].default_value, p1.inputs["Roughness"].default_value = 1.0, 0.35
nt.links.new(tex.outputs["Color"], p1.inputs["Base Color"])
p2 = nt.nodes.new("ShaderNodeBsdfPrincipled")
p2.inputs["Base Color"].default_value = (0.02, 0.02, 0.02, 1)
p2.inputs["Roughness"].default_value = 0.6
tc = nt.nodes.new("ShaderNodeTexCoord")
sep = nt.nodes.new("ShaderNodeSeparateXYZ")
nt.links.new(tc.outputs["Object"], sep.inputs[0])
ramp = nt.nodes.new("ShaderNodeValToRGB")
ramp.color_ramp.elements[0].position, ramp.color_ramp.elements[1].position = 0.18, 0.2
nt.links.new(sep.outputs["Z"], ramp.inputs[0])
mix = nt.nodes.new("ShaderNodeMixShader")
nt.links.new(ramp.outputs["Color"], mix.inputs[0])
nt.links.new(p1.outputs[0], mix.inputs[1])
nt.links.new(p2.outputs[0], mix.inputs[2])
nt.links.new(mix.outputs[0], out.inputs["Surface"])

# half a box (y >= 0), unwrapped -> Mirror Y (with Mirror U) -> Subdivision -> Curve deform
bpy.ops.mesh.primitive_cube_add(size=1)
ob = bpy.context.object
ob.name = "Case"
ob.data.materials.append(m)
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.mesh.bisect(plane_co=(0, 0, 0), plane_no=(0, 1, 0), clear_inner=True)
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.smart_project(island_margin=0.02)
bpy.ops.object.mode_set(mode="OBJECT")
ob.scale = (0.4, 0.6, 1.0)
bpy.ops.object.transform_apply(scale=True)
mir = ob.modifiers.new("Mirror", "MIRROR")
mir.use_axis = (False, True, False)
mir.use_mirror_u = True
sub = ob.modifiers.new("Subdivision", "SUBSURF")
sub.levels = sub.render_levels = 2
bpy.ops.curve.primitive_bezier_curve_add(location=(0, 0, 0))
crv = bpy.context.object
crv.data.splines[0].bezier_points[0].co = (-1.5, 0, 0)
crv.data.splines[0].bezier_points[1].co = (1.5, 0.6, 0)
cm = ob.modifiers.new("Curve", "CURVE")
cm.object = crv
cm.deform_axis = "NEG_X"
crv.hide_render = True

dg = bpy.context.evaluated_depsgraph_get()
ev = ob.evaluated_get(dg)
co = np.array([ev.matrix_world @ v.co for v in ev.to_mesh().vertices])
ev.to_mesh_clear()
ctr, ext = (co.min(0) + co.max(0)) / 2, float((co.max(0) - co.min(0)).max())
R["evaluated_bounds"] = [co.min(0).round(2).tolist(), co.max(0).round(2).tolist()]
bpy.ops.object.empty_add(location=tuple(ctr))
aim = bpy.context.object
bpy.ops.object.camera_add(location=tuple(ctr + np.array([0.4, -1.0, 0.45]) * ext * 1.6))
cam = bpy.context.object
tr = cam.constraints.new("TRACK_TO")
tr.target, tr.track_axis, tr.up_axis = aim, "TRACK_NEGATIVE_Z", "UP_Y"
sc.camera = cam
bpy.ops.object.light_add(type="SUN", rotation=(math.radians(40), math.radians(20), math.radians(30)))
bpy.context.object.data.energy = 3
sc.world = sc.world or bpy.data.worlds.new("W")
sc.world.color = (0.3, 0.3, 0.3)
sc.render.engine = "CYCLES"
sc.cycles.samples = 32
sc.cycles.use_denoising = False
sc.render.resolution_x, sc.render.resolution_y = 360, 360
bpy.ops.wm.save_as_mainfile(filepath=os.path.join(OUT, "case.blend"))


def render(path):
    sc.render.filepath = path
    bpy.ops.render.render(write_still=True)
    im = bpy.data.images.load(path, check_existing=False)
    a = np.empty(im.size[0] * im.size[1] * 4, np.float32)
    im.pixels.foreach_get(a)
    bpy.data.images.remove(im)
    return a.reshape(-1, 4)[:, :3]


before = render(os.path.join(OUT, "original.png"))
for o in sc.objects:
    o.select_set(o == ob)
bpy.context.view_layer.objects.active = ob
R["bake"] = list(bpy.ops.object.autobake_bake())
R["modifiers_after_bake"] = [f"{md.name}:{md.type}" for md in ob.modifiers]
after = render(os.path.join(OUT, "baked.png"))
d = np.abs(before - after)
R["mean_abs_diff"] = float(d.mean())
R["p99_abs_diff"] = float(np.percentile(d, 99))
# toggle back to original and render again: must be identical to the first render
bpy.ops.object.autobake_show(which="original")
again = render(os.path.join(OUT, "original_again.png"))
R["original_restored_diff"] = float(np.abs(before - again).mean())
bpy.ops.object.autobake_show(which="baked")
# export + clear
sc.autobake.export_name = "Case"
R["export"] = list(bpy.ops.object.autobake_export())
R["glb_log"] = [l.strip() for l in open(os.path.join(OUT, "AutoBake_Export", "GLB", "Case_README.txt"),
                                         encoding="utf-8").read().splitlines() if "check FAIL" in l or "UVs" in l]
bpy.ops.object.autobake_clear()
R["after_clear"] = dict(mods=[md.type for md in ob.modifiers], objects=sorted(o.name for o in bpy.data.objects),
                        groups=[g.name for g in bpy.data.node_groups])
print("RESULT " + json.dumps(R, indent=1))
