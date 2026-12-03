"""Two bugs seen on a real magnetic bracelet:
1. One see-through slot (glass clear coat = Glass + Transparent) made EVERY baked slot of the part 'Blended' with
   the atlas alpha linked, so EEVEE / web viewers drew the hidden magnets through the copper.
2. Linked duplicates (16 links on one mesh, Mirror + Subdivision) - only the baked object got the bake-UV rig;
   the others read the plain mesh UVs and showed scrambled textures.
Run: ./run_blender.sh tests/verify_shared_alpha.py -- <out_dir>
"""
import bpy, sys, os, json, importlib.util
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
problems, R = [], {}


def mat_copper():
    m = bpy.data.materials.new("Copper")
    m.use_nodes = True
    nt = m.node_tree
    p = next(n for n in nt.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled")
    noise = nt.nodes.new("ShaderNodeTexNoise")
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].color = (0.5, 0.2, 0.1, 1)
    ramp.color_ramp.elements[1].color = (0.9, 0.5, 0.3, 1)
    nt.links.new(noise.outputs["Fac"], ramp.inputs[0])
    nt.links.new(ramp.outputs["Color"], p.inputs["Base Color"])
    p.inputs["Metallic"].default_value = 1.0
    return m


def mat_clearcoat():
    m = bpy.data.materials.new("Clear Coat")
    m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    g = nt.nodes.new("ShaderNodeBsdfGlass")
    t = nt.nodes.new("ShaderNodeBsdfTransparent")
    mix = nt.nodes.new("ShaderNodeMixShader")
    nt.links.new(g.outputs[0], mix.inputs[1])
    nt.links.new(t.outputs[0], mix.inputs[2])
    nt.links.new(mix.outputs[0], out.inputs["Surface"])
    return m


bpy.ops.mesh.primitive_cube_add(size=1)
ob = bpy.context.object
ob.name = "Link"
ob.data.materials.append(mat_copper())
ob.data.materials.append(mat_clearcoat())
for i, poly in enumerate(ob.data.polygons):
    poly.material_index = 1 if i == 5 else 0  # one face is the clear coat
ob.modifiers.new("Mirror", "MIRROR").use_axis = (True, False, False)
sub = ob.modifiers.new("Subdivision", "SUBSURF")
sub.levels = sub.render_levels = 1

bpy.ops.curve.primitive_bezier_curve_add()
crv = bpy.context.object
twins = []
for k, extra in enumerate(["curve", "plain", "array"]):
    t = ob.copy()  # linked duplicate: same mesh, own modifiers
    t.name = f"Link {extra}"
    t.location.x = 2.0 * (k + 1)
    sc.collection.objects.link(t)
    if extra == "curve":  # deform only: same corner layout -> must share the bake
        t.modifiers.new("Curve", "CURVE").object = crv
    if extra == "array":  # more corners -> can't share; must be reported, not scrambled
        t.modifiers.new("Array", "ARRAY").count = 2
    twins.append(t)

s = sc.autobake
s.resolution, s.samples = "1024", 1
log, out = [], {"done": 0}
for o in sc.objects:
    o.select_set(o == ob)
bpy.context.view_layer.objects.active = ob
for _ in ab.bake_job(s, os.path.join(OUT, "tex"), [ob], [ob], log, out):
    pass
R["log"] = log

cu, cc = bpy.data.materials.get("Copper_Baked"), bpy.data.materials.get("Clear Coat_Baked")
if cu is None or cc is None:
    problems.append("baked materials missing")
else:
    def alpha_linked(m):
        p = next(n for n in m.node_tree.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled")
        return p.inputs["Alpha"].is_linked
    R["copper"] = [alpha_linked(cu), cu.surface_render_method]
    R["clearcoat"] = [alpha_linked(cc), cc.surface_render_method]
    if alpha_linked(cu) or cu.surface_render_method != "DITHERED":
        problems.append(f"opaque copper got the clear coat's alpha: {R['copper']}")
    if not alpha_linked(cc) or cc.surface_render_method != "BLENDED":
        problems.append(f"clear coat lost its alpha: {R['clearcoat']}")

dg = bpy.context.evaluated_depsgraph_get()
dg.update()


def bake_uv(o):
    me = o.evaluated_get(dg).data
    a = me.attributes.get(ab.BAKE_UV)
    v = np.empty(len(me.loops) * 2, np.float32)
    a.data.foreach_get("vector", v)
    return v


ref = bake_uv(ob)
for t in twins:
    has = t.modifiers.get(ab.GN_MOD) is not None
    R[t.name] = has
    if t.name in ("Link curve", "Link plain"):
        if not has:
            problems.append(f"{t.name}: shares the mesh but got no bake-UV rig (scrambled textures)")
        elif not np.allclose(bake_uv(t), ref):
            problems.append(f"{t.name}: bake UV differs from the baked object")
    else:
        if has:
            problems.append(f"{t.name}: different layout but got the rig")
        if not any(t.name in line for line in log):
            problems.append(f"{t.name}: not reported in the log")

# baking a twin later must replace, not stack, and clear must clean every twin
for o in sc.objects:
    o.select_set(False)
for _ in ab.bake_job(s, os.path.join(OUT, "tex"), [twins[1], ob], [twins[1], ob], log, out):
    pass
if any(o.name.endswith("_AutoBakeUV") for o in bpy.data.objects if not any(
        x.get("autobake_proxy") == o.name for x in bpy.data.objects)):
    problems.append("orphan proxy left after re-bake")
if not any("uses that bake" in line for line in log):
    problems.append("second twin in one job was baked again instead of sharing")
ab.clear_bake(ob)
left = [t.name for t in [ob, *twins] if t.modifiers.get(ab.GN_MOD)]
if left:
    problems.append(f"clear bake left rigs on {left}")

R["problems"] = problems
print(json.dumps(R, indent=1, default=str))
sys.exit(1 if problems else 0)
