"""GLB reduction quality on a subdivided part (Mirror + Subdivision, holes with domed inserts in their own
material), like jewelry links with magnets.
Checks:
  1. the bake UV rig sits before Subdivision (so lower levels keep the same textures)
  2. reduced mesh: material borders stay on the full-detail borders (old decimate-only path made sawtooth rims)
  3. high-to-low normal bake (decimated meshes only): with an identical 'reduced' mesh it must reproduce the
     original normal map
Run: ./run_blender.sh tests/verify_glb_reduction.py -- <out_dir>
"""
import bpy, bmesh, sys, os, json, importlib.util, math
import numpy as np
from mathutils import Vector
from mathutils.kdtree import KDTree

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


def material(name, rgb, bump=False):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    p = next(n for n in nt.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled")
    nz = nt.nodes.new("ShaderNodeTexNoise")
    nz.inputs["Scale"].default_value = 40
    mix = nt.nodes.new("ShaderNodeMix")
    mix.data_type = "RGBA"
    mix.inputs["A"].default_value, mix.inputs["B"].default_value = (*rgb, 1), (*(c * 0.7 for c in rgb), 1)
    nt.links.new(nz.outputs["Fac"], mix.inputs["Factor"])
    nt.links.new(mix.outputs["Result"], p.inputs["Base Color"])
    p.inputs["Metallic"].default_value = 1.0
    if bump:
        b = nt.nodes.new("ShaderNodeBump")
        b.inputs["Strength"].default_value = 0.2
        nt.links.new(nz.outputs["Fac"], b.inputs["Height"])
        nt.links.new(b.outputs[0], p.inputs["Normal"])
    return m


# cage: half plate (x >= 0) with two round holes; each hole has a cavity wall and a domed insert
bm = bmesh.new()
bmesh.ops.create_grid(bm, x_segments=12, y_segments=8, size=1.0)
for v in bm.verts:
    v.co.x = (v.co.x + 1.0) * 0.5  # 0..1
    v.co.y *= 0.6
bm.faces.ensure_lookup_table()
holes = [Vector((0.35, 0.0, 0)), Vector((0.75, 0.0, 0))]
for c in holes:
    f = min(bm.faces, key=lambda f: (f.calc_center_median() - c).length)
    ins = bmesh.ops.inset_region(bm, faces=[f], thickness=0.02)
    for vv in f.verts:  # make the hole round-ish
        d = (vv.co - c)
        d.z = 0
        vv.co = c + d.normalized() * 0.06
    ext = bmesh.ops.extrude_face_region(bm, geom=[f])
    nv = [g for g in ext["geom"] if isinstance(g, bmesh.types.BMVert)]
    bmesh.ops.translate(bm, verts=nv, vec=(0, 0, -0.05))
    for g in ext["geom"]:
        if isinstance(g, bmesh.types.BMFace):
            g.material_index = 2  # insert (dome) on top of the cavity
    for e in f.edges:
        for lf in e.link_faces:
            if lf is not f:
                lf.material_index = 1  # cavity wall
    f.material_index = 2
    bmesh.ops.translate(bm, verts=list(f.verts), vec=(0, 0, 0.04))  # domed insert
me = bpy.data.meshes.new("Plate")
bm.to_mesh(me)
bm.free()
ob = bpy.data.objects.new("Plate", me)
sc.collection.objects.link(ob)
for m in (material("Steel", (0.8, 0.8, 0.82), bump=True), material("Cavity", (0.1, 0.1, 0.1)),
          material("Insert", (0.6, 0.6, 0.65))):
    me.materials.append(m)
bpy.context.view_layer.objects.active = ob
bpy.ops.object.shade_smooth()
mir = ob.modifiers.new("Mirror", "MIRROR")
mir.use_axis = (True, False, False)
mir.use_clip = True
sub = ob.modifiers.new("Subdivision", "SUBSURF")
sub.levels = sub.render_levels = 3

s = sc.autobake
s.resolution, s.samples = "1024", 2
for o in sc.objects:
    o.select_set(o == ob)
log = []
for _ in ab.bake_job(s, os.path.join(OUT, "tex"), [ob], [ob], log, {"done": 0}):
    pass
mods = [m.name for m in ob.modifiers]
R["modifiers"] = mods
if mods.index(ab.GN_MOD) > mods.index("Subdivision"):
    problems.append(f"bake-UV rig after Subdivision: {mods}")

# --- 2. border fidelity: new (level drop) vs old (decimate only) at the same triangle count
ec = ab.ExportCopies(bpy.context, [ob], [])
full = ec.base[0]
size = max(ob.dimensions)


def border_length(mesh):
    """Total length of material borders. A sawtooth border (decimation zig-zagging across it) is much longer than
    the original; a clean reduction is a little shorter (straight chords across curves)."""
    bmx = bmesh.new()
    bmx.from_mesh(mesh)
    n = sum(e.calc_length() for e in bmx.edges
            if len(e.link_faces) == 2 and e.link_faces[0].material_index != e.link_faces[1].material_index)
    bmx.free()
    return n


L_full = border_length(full)


def border_err(mesh):
    return round(abs(border_length(mesh) / L_full - 1.0) * 100, 2)  # % longer/shorter than the original


ratio = 0.06
tri_full = ab.tri_count(full)
new = ec._reduce(full, ratio)
keep_fn = ab.lowerable_subsurfs
ab.lowerable_subsurfs = lambda o: []  # force the old decimate-only path
ec.decimated.clear()
old = ec._reduce(full, ratio)
ab.lowerable_subsurfs = keep_fn
R["tris"] = {"full": tri_full, "new": ab.tri_count(new), "old": ab.tri_count(old)}
R["border_length_error_pct"] = {"new": border_err(new), "old": border_err(old)}
if ab.tri_count(new) > ratio * tri_full * 1.05:
    problems.append(f"reduced mesh over budget: {R['tris']}")
if R["border_length_error_pct"]["new"] > 5 or not R["border_length_error_pct"]["new"] < R["border_length_error_pct"]["old"]:
    problems.append(f"material borders not clean: {R['border_length_error_pct']}")

# --- 3. detail bake self-consistency: identical 'reduced' mesh -> same normal map as the bake
low = full.copy()
ec.pairs[0][1].data = low
ec.collapsed.add(low.name)  # the detail bake only runs on decimated meshes
mats, imgs = [], []
n = ab.bake_low_detail(bpy.context, ec, 1024, 4, log, mats, imgs)


def px(img):
    a = np.empty(img.size[0] * img.size[1] * 4, np.float32)
    img.pixels.foreach_get(a)
    return a.reshape(-1, 4)[:, :3]


norm = next((nd.image for m in full.materials if m for nd in m.node_tree.nodes
             if nd.bl_idname == "ShaderNodeTexImage" and nd.image and "Normal" in nd.image.name), None)
if n != 1 or not imgs or norm is None:
    problems.append(f"detail bake did not run (baked {n}, normal map {norm})")
else:
    ref = norm.copy()
    ref.scale(1024, 1024)
    d = np.abs(px(imgs[0]) - px(ref)).max(1)
    R["detail_selfcheck_mean"] = round(float(d.mean()), 4)
    if d.mean() > 0.02:
        problems.append(f"detail bake does not reproduce the original normals (mean diff {d.mean():.3f})")

# --- 4. a bake from AutoBake < 0.9.2 (rig after Subdivision) must be updated automatically on export
ec.free()
ob.modifiers.move(list(ob.modifiers).index(ob.modifiers[ab.GN_MOD]), len(ob.modifiers) - 1)
if not ab.outdated_bake(ob):
    problems.append("old-style bake (rig after Subdivision) not detected")
probe = bpy.data.objects.new("SubFirst", ob.data.copy())  # Subdivision before Mirror: no re-bake can help
sc.collection.objects.link(probe)
probe.modifiers.new("Subdivision", "SUBSURF").levels = 1
probe.modifiers.new("Mirror", "MIRROR")
probe.modifiers.new(ab.GN_MOD, "NODES")
if ab.outdated_bake(probe):
    problems.append("Subdivision before Mirror flagged as outdated (would re-bake on every export)")
bpy.data.objects.remove(probe)

# --- full export at a tight limit must run end to end and pass the triangle check
s.export_fbx, s.export_glb, s.glb_profile, s.amazon_tris = False, True, "AMAZON", 3000
s.amazon_align, s.amazon_size_cap = "NONE", False
elog = []
for _ in ab.export_job(s, os.path.join(OUT, "exp"), [ob], "Plate", elog, {"files": []}):
    pass
R["export"] = [l for l in elog if "try" in l or "detail" in l or "triangles" in l]
# planar / subdivision-level reductions keep the true shape -> no full-surface detail normal map (it put blocky
# JPEG noise on smooth metal in web viewers and replaced the material's own normal map)
if any("normal map of" in l for l in elog):
    problems.append("detail normal map baked although the reduction kept the shape")
if not any("check PASS" in l and "triangles" in l for l in elog):
    problems.append("triangle check did not pass")
mods = [m.name for m in ob.modifiers]
R["after_export_modifiers"] = mods
if not any("Updated 1 part(s) baked with an older AutoBake" in l for l in elog):
    problems.append("old bake was not updated on export")
if mods.index(ab.GN_MOD) > mods.index("Subdivision"):
    problems.append(f"rig still after Subdivision after export: {mods}")
if any("Baked with AutoBake < 0.9.2" in l for l in elog):
    problems.append("export still used the old decimate path after updating the bake")
R["export"] += [l for l in elog if "Updated" in l]
if os.path.isdir(os.path.join(OUT, "tex", "Plate", "Plate")):
    problems.append("updated bake went into a nested folder instead of replacing the old textures")

# flat single-colour maps are re-encoded as tiny PNGs inside the GLB, and the file must still load
import struct
glb = os.path.join(OUT, "exp", "GLB", "Plate.glb")
raw = open(glb, "rb").read()
gl = json.loads(raw[20:20 + struct.unpack_from("<I", raw, 12)[0]])
R["image_types"] = sorted(im.get("mimeType") for im in gl.get("images", []))
if "image/png" not in R["image_types"]:
    problems.append(f"flat maps not stored as PNG: {R['image_types']}")
n0 = len(bpy.data.objects)
bpy.ops.import_scene.gltf(filepath=glb)
if len(bpy.data.objects) <= n0:
    problems.append("rewritten GLB does not import")

# blocky normal maps: a brushed normal map through Blender's JPEG (always half-resolution colour) gets blocks;
# the full-colour re-encode must remove them, and a near-flat map must not be "fixed" into something worse
import numpy as np
rng = np.random.default_rng(1)
W = 512
streak = np.cumsum(rng.normal(0, 1, (W, W)), axis=1)  # brushed: long horizontal streaks, varying per row
streak = (streak - streak.mean(1, keepdims=True)) / (streak.std(1, keepdims=True) + 1e-6)
nx = 0.5 + 0.08 * streak
ny = 0.5 + 0.08 * np.roll(streak, 7, axis=0)
brushed = np.dstack([nx, ny, np.full((W, W), 0.95), np.ones((W, W))]).astype(np.float32)


def enc(pixels, fmt, q=75):
    im = bpy.data.images.new("t_" + fmt, W, W)
    im.colorspace_settings.name = "Non-Color"
    im.pixels.foreach_set(pixels.ravel())
    sc = bpy.context.scene.render.image_settings
    sc.file_format, sc.color_mode, sc.quality = fmt, "RGB", q
    path = os.path.join(OUT, f"t.{fmt.lower()}")
    im.save_render(path, scene=bpy.context.scene)
    bpy.data.images.remove(im)
    return open(path, "rb").read()


low = ab._jpeg_blockiness(enc(brushed, "JPEG", 75))
fixed = ab._jpeg_encode(enc(brushed, "PNG"), ab.NORMAL_JPEG_Q, "4:4:4")
R["normal_blocks"] = {"blender_q75": round(low, 2),
                      "reencoded_444": round(ab._jpeg_blockiness(fixed), 2) if fixed else None}
if low <= ab.BLOCKY:
    problems.append(f"test normal map not blocky enough to test ({low:.2f})")
if fixed is None or ab._jpeg_blockiness(fixed) > low * ab.BLOCKY_GAIN:
    problems.append(f"4:4:4 re-encode does not remove normal-map blocks: {R['normal_blocks']}")

R["problems"] = problems
print(json.dumps(R, indent=1, default=str))
sys.exit(1 if problems else 0)
