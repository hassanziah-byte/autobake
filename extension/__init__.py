"""AutoBake: bake procedural / multi-material objects to textures, check them live, then export FBX or GLB.

Bake (per selected object, in place):
  - "Plain" materials (a Principled BSDF with nothing plugged in) are left alone.
  - Other materials are baked onto a new non-overlapping "BakeUV" map while all texture lookups stay pinned to
    the ORIGINAL UVs, so overlapping islands, materials sharing UV space, per-material scales and islands outside
    the 0-1 tile bake exactly as they render. Mix Shader / Color Ramp masks are kept (emission trick, no lighting).
  - Each baked slot gets a '<material>_Baked' copy wired to the saved textures. The original materials and UVs are
    kept, so Original/Baked can be toggled any time.
Export (selection): FBX + textures folder at full detail, and/or an optimized GLB (texture cap, JPEG,
triangle budget, optional Draco) that can auto-fit under a size target. The scene is never changed by export.
"""
import bpy, bmesh, os, math, re, json, shutil, time
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from bpy.props import StringProperty, EnumProperty, IntProperty, BoolProperty, FloatProperty, PointerProperty

PRINCIPLED = "ShaderNodeBsdfPrincipled"
BAKE_UV = "BakeUV"
FINAL_UV = "UVMap"
CHANNELS = ("BaseColor", "Metallic", "Roughness", "Alpha", "Emission")
DEFAULT = {"BaseColor": (0.8, 0.8, 0.8, 1.0), "Metallic": 0.0, "Roughness": 0.5, "Alpha": 1.0,
           "Emission": (0.0, 0.0, 0.0, 1.0)}
SRGB_CHANNELS = {"BaseColor", "Emission"}
NOTHING = "nothing"  # shader contributes nothing to this channel (e.g. Emission shader -> Roughness)

# shader node -> where each channel comes from: input name, constant, NOTHING; missing key = channel default
SHADER_MAP = {
    PRINCIPLED: {"BaseColor": "Base Color", "Metallic": "Metallic", "Roughness": "Roughness", "Alpha": "Alpha",
                 "Emission": ("Emission Color", "Emission Strength")},
    "ShaderNodeBsdfDiffuse": {"BaseColor": "Color", "Metallic": 0.0, "Roughness": 1.0, "Emission": NOTHING},
    "ShaderNodeBsdfGlossy": {"BaseColor": "Color", "Metallic": 1.0, "Roughness": "Roughness", "Emission": NOTHING},
    "ShaderNodeBsdfAnisotropic": {"BaseColor": "Color", "Metallic": 1.0, "Roughness": "Roughness",
                                  "Emission": NOTHING},
    "ShaderNodeBsdfMetallic": {"BaseColor": "Base Color", "Metallic": 1.0, "Roughness": "Roughness",
                               "Emission": NOTHING},
    "ShaderNodeBsdfGlass": {"BaseColor": "Color", "Metallic": 0.0, "Roughness": "Roughness", "Emission": NOTHING},
    "ShaderNodeBsdfRefraction": {"BaseColor": "Color", "Metallic": 0.0, "Roughness": "Roughness",
                                 "Emission": NOTHING},
    "ShaderNodeBsdfTranslucent": {"BaseColor": "Color", "Metallic": 0.0, "Roughness": 1.0, "Emission": NOTHING},
    "ShaderNodeSubsurfaceScattering": {"BaseColor": "Color", "Metallic": 0.0, "Roughness": 1.0,
                                       "Emission": NOTHING},
    "ShaderNodeBsdfSheen": {"BaseColor": "Color", "Metallic": 0.0, "Roughness": 1.0, "Emission": NOTHING},
    "ShaderNodeBsdfToon": {"BaseColor": "Color", "Metallic": 0.0, "Emission": NOTHING},
    "ShaderNodeBsdfTransparent": {"BaseColor": NOTHING, "Metallic": NOTHING, "Roughness": NOTHING, "Alpha": 0.0,
                                  "Emission": NOTHING},
    "ShaderNodeHoldout": {"BaseColor": NOTHING, "Metallic": NOTHING, "Roughness": NOTHING, "Alpha": 0.0,
                          "Emission": NOTHING},
    "ShaderNodeEmission": {"BaseColor": NOTHING, "Metallic": NOTHING, "Roughness": NOTHING, "Alpha": 1.0,
                           "Emission": ("Color", "Strength")},
}
VIEW_DEPENDENT = {"ShaderNodeFresnel", "ShaderNodeLayerWeight", "ShaderNodeLightPath", "ShaderNodeCameraData"}
TRANSMISSIVE = {"ShaderNodeBsdfGlass", "ShaderNodeBsdfRefraction"}


# ------------------------------------------------------------------------------------------------ node helpers
def follow(sock):
    """Output socket feeding input `sock` (through reroutes), or None if unlinked / muted link."""
    for _ in range(64):
        if not sock.is_linked:
            return None
        link = sock.links[0]
        if link.is_muted or not link.is_valid:
            return None
        out = link.from_socket
        if out.node.bl_idname == "NodeReroute":
            sock = out.node.inputs[0]
            continue
        return out
    return None


def sock_value(sock):
    """Linked output socket, or the input's constant (float or tuple)."""
    src = follow(sock)
    if src is not None:
        return src
    v = sock.default_value
    try:
        return tuple(v)
    except TypeError:
        return float(v)


def output_node(mat):
    nt = getattr(mat, "node_tree", None)
    return nt.get_output_node("CYCLES") if nt else None


def upstream_nodes(sock, seen=None):
    """All nodes feeding `sock` (recursing into node groups)."""
    seen = set() if seen is None else seen
    src = follow(sock)
    if src is None or src.node in seen:
        return seen
    node = src.node
    seen.add(node)
    for i in node.inputs:
        upstream_nodes(i, seen)
    if node.bl_idname == "ShaderNodeGroup" and node.node_tree:
        for n in node.node_tree.nodes:
            seen.add(n)
    return seen


def shader_leaves(sock, out=None):
    """BSDF/emission nodes reachable through Mix/Add shaders from a shader input."""
    out = [] if out is None else out
    src = follow(sock)
    if src is None:
        return out
    n = src.node
    if n.bl_idname in ("ShaderNodeMixShader", "ShaderNodeAddShader"):
        for i in n.inputs:
            if i.type == "SHADER":
                shader_leaves(i, out)
    else:
        out.append(n)
    return out


def emission_only(out, depth=0):
    """True if this shader output is pure emission (Emission nodes combined by Mix/Add)."""
    if out is None or depth > 64:
        return False
    t = out.node.bl_idname
    if t == "ShaderNodeEmission":
        return True
    if t in ("ShaderNodeMixShader", "ShaderNodeAddShader"):
        ins = [follow(i) for i in out.node.inputs if i.type == "SHADER"]
        ins = [i for i in ins if i is not None]
        return bool(ins) and all(emission_only(i, depth + 1) for i in ins)
    return False


# ------------------------------------------------------------------------------------------------ analysis
def analyze_material(mat):
    """-> dict(plain, needs:set, warnings:list). Plain = Principled with nothing plugged in (already 'baked')."""
    info = {"plain": True, "needs": set(), "warnings": []}
    if mat is None or not getattr(mat, "use_nodes", True):
        return info
    out = output_node(mat)
    if out is None:
        return info
    surf_in, disp_in = out.inputs["Surface"], out.inputs["Displacement"]
    surf = follow(surf_in)
    if surf is None:
        return info
    sh = surf.node
    if (sh.bl_idname == PRINCIPLED and follow(disp_in) is None
            and not any(follow(i) for i in sh.inputs if i.enabled)):
        return info
    info["plain"] = False
    leaves = shader_leaves(surf_in)
    for n in leaves:
        t = n.bl_idname
        nrm = n.inputs.get("Normal")
        if nrm is not None and follow(nrm):
            info["needs"].add("Normal")
        if t in ("ShaderNodeBsdfTransparent", "ShaderNodeHoldout"):
            info["needs"].add("Alpha")
        if t == PRINCIPLED:
            a = n.inputs["Alpha"]
            if follow(a) or a.default_value < 0.999:
                info["needs"].add("Alpha")
            s = n.inputs["Emission Strength"]
            if follow(s) or s.default_value > 0:
                info["needs"].add("Emission")
            tw = n.inputs.get("Transmission Weight")
            if tw is not None and follow(tw):
                info["warnings"].append(f"'{mat.name}': transmission map is not baked (kept as one flat value)")
        if t == "ShaderNodeEmission":
            info["needs"].add("Emission")
        if t == "ShaderNodeGroup":
            info["warnings"].append(f"'{mat.name}': shader node group '{n.name}' is baked as plain grey "
                                    f"(ungroup it for an exact bake)")
        if t not in SHADER_MAP and t not in ("ShaderNodeGroup",) and "Color" not in n.inputs:
            info["warnings"].append(f"'{mat.name}': unsupported shader '{n.bl_label}' baked with defaults")
    if follow(disp_in):
        info["needs"].add("Normal")
    for n in upstream_nodes(surf_in):
        t = n.bl_idname
        if t in VIEW_DEPENDENT:
            info["warnings"].append(f"'{mat.name}': '{n.name}' is view-dependent; bakes as seen head-on")
        if t == "ShaderNodeBump":
            info["needs"].add("Normal")
        if t == "ShaderNodeTexCoord":
            for o in ("Camera", "Window", "Reflection"):
                if n.outputs[o].is_linked:
                    info["warnings"].append(f"'{mat.name}': '{o}' coordinates are view-dependent")
    info["warnings"] = list(dict.fromkeys(info["warnings"]))
    return info


def material_transmission(mat):
    """(weight, ior) of the most transmissive shader in the material, or None. Glass stays glass after baking
    (exported as KHR_materials_transmission + KHR_materials_ior, which Amazon asks for on glass)."""
    out = output_node(mat) if mat else None
    if out is None:
        return None
    best = None
    for n in shader_leaves(out.inputs["Surface"]):
        if n.bl_idname == PRINCIPLED:
            tw = n.inputs.get("Transmission Weight")
            if tw is None:
                continue
            w = tw.default_value if not follow(tw) else 0.5
            cand = (float(w), float(n.inputs["IOR"].default_value))
        elif n.bl_idname in TRANSMISSIVE:
            cand = (1.0, float(n.inputs["IOR"].default_value))
        else:
            continue
        if cand[0] > 0 and (best is None or cand[0] > best[0]):
            best = cand
    return best


def bakeable_objects(context):
    return [o for o in context.selected_objects if o.type in {"MESH", "CURVE", "SURFACE", "FONT", "META"}]


# ------------------------------------------------------------------------------------------------ UV pinning
def pin_uv(nt, uvname, made_groups, depth=0):
    """Make every implicit-UV lookup in `nt` explicitly read `uvname` (copies node groups first)."""
    for node in list(nt.nodes):
        t = node.bl_idname
        if t == "ShaderNodeTexImage" and node.projection == "FLAT" and not node.inputs["Vector"].is_linked:
            uv = nt.nodes.new("ShaderNodeUVMap")
            uv.uv_map, uv.location = uvname, (node.location.x - 220, node.location.y)
            nt.links.new(uv.outputs[0], node.inputs["Vector"])
        elif t == "ShaderNodeTexCoord" and node.outputs["UV"].is_linked:
            uv = nt.nodes.new("ShaderNodeUVMap")
            uv.uv_map, uv.location = uvname, (node.location.x, node.location.y - 260)
            for link in list(node.outputs["UV"].links):
                nt.links.new(uv.outputs[0], link.to_socket)
        elif t == "ShaderNodeUVMap" and not node.uv_map:
            node.uv_map = uvname
        elif t == "ShaderNodeNormalMap" and node.space == "TANGENT" and not node.uv_map:
            node.uv_map = uvname
        elif t == "ShaderNodeTangent" and node.direction_type == "UV_MAP" and not node.uv_map:
            node.uv_map = uvname
        elif t == "ShaderNodeGroup" and node.node_tree and depth < 8:
            cp = node.node_tree.copy()
            made_groups.append(cp)
            node.node_tree = cp
            pin_uv(cp, uvname, made_groups, depth + 1)


# ------------------------------------------------------------------------------------------------ channel graph
class ChannelBuilder:
    """Rebuilds a material's shader tree as emission nodes carrying one channel, keeping Mix/Add structure."""

    def __init__(self, nt):
        self.nt, self.made = nt, []

    def new(self, t):
        n = self.nt.nodes.new(t)
        self.made.append(n)
        return n

    def put(self, sock, v, color=False):
        if isinstance(v, bpy.types.NodeSocket):
            self.nt.links.new(v, sock)
            return
        if color:
            if isinstance(v, (int, float)):
                v = (v, v, v, 1.0)
            elif len(v) == 3:
                v = (*v, 1.0)
        sock.default_value = v

    def emit(self, color, strength=1.0):
        em = self.new("ShaderNodeEmission")
        self.put(em.inputs["Color"], color, color=True)
        self.put(em.inputs["Strength"], strength)
        return em.outputs[0]

    def mix(self, fac, a, b, ch):
        if a is None and b is None:
            return None
        if a is None or b is None:
            if ch != "Emission":
                return a if a is not None else b
            blank = self.emit((0, 0, 0, 1))
            a, b = (a if a is not None else blank), (b if b is not None else blank)
        m = self.new("ShaderNodeMixShader")
        self.put(m.inputs[0], fac)
        self.nt.links.new(a, m.inputs[1])
        self.nt.links.new(b, m.inputs[2])
        return m.outputs[0]

    def convert(self, out, ch, depth=0):
        if out is None or depth > 64:
            return None
        node, t = out.node, out.node.bl_idname
        if t == "ShaderNodeMixShader":
            a = self.convert(follow(node.inputs[1]), ch, depth + 1)
            b = self.convert(follow(node.inputs[2]), ch, depth + 1)
            return self.mix(sock_value(node.inputs[0]), a, b, ch)
        if t == "ShaderNodeAddShader":
            sa, sb = follow(node.inputs[0]), follow(node.inputs[1])
            if ch == "Alpha":  # added light never blocks: alpha comes from the non-emissive branch
                if emission_only(sa):
                    return self.convert(sb, ch, depth + 1)
                if emission_only(sb):
                    return self.convert(sa, ch, depth + 1)
            a = self.convert(sa, ch, depth + 1)
            b = self.convert(sb, ch, depth + 1)
            if a is None or b is None:
                return a if a is not None else b
            if ch == "Emission":
                add = self.new("ShaderNodeAddShader")
                self.nt.links.new(a, add.inputs[0])
                self.nt.links.new(b, add.inputs[1])
                return add.outputs[0]
            return self.mix(0.5, a, b, ch)
        spec = SHADER_MAP.get(t)
        if spec is None:
            spec = {"BaseColor": "Color"} if "Color" in node.inputs else {}
            spec = dict(spec, Emission=NOTHING)
        entry = spec.get(ch, DEFAULT[ch])
        if entry == NOTHING:
            return None
        if isinstance(entry, tuple) and entry and isinstance(entry[0], str):
            return self.emit(sock_value(node.inputs[entry[0]]), sock_value(node.inputs[entry[1]]))
        if isinstance(entry, str):
            return self.emit(sock_value(node.inputs[entry]))
        return self.emit(entry)

    def wire(self, out_node, ch, surface_src):
        root = self.convert(surface_src, ch)
        if root is None:
            root = self.emit(DEFAULT[ch])
        self.nt.links.new(root, out_node.inputs["Surface"])

    def clear(self):
        for n in self.made:
            self.nt.nodes.remove(n)
        self.made = []


# ------------------------------------------------------------------------------------------------ image helpers
def new_image(name, res, srgb):
    img = bpy.data.images.new(name, res, res, alpha=True, float_buffer=False)
    img.generated_color = (0, 0, 0, 0)
    img.colorspace_settings.name = "sRGB" if srgb else "Non-Color"
    return img


def pixels(img):
    a = np.empty(img.size[0] * img.size[1] * 4, np.float32)
    img.pixels.foreach_get(a)
    return a.reshape(-1, 4)


def write_png(path, px, w, h):
    """Write float pixels (N x 3|4, Blender bottom-up order) as an 8-bit PNG. RGB stays RGB (no stray alpha)."""
    import zlib, struct
    c = px.shape[1]
    a = (np.clip(px, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8).reshape(h, w, c)[::-1]
    raw = np.empty((h, w * c + 1), np.uint8)
    raw[:, 0] = 0  # filter: none
    raw[:, 1:] = a.reshape(h, w * c)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6 if c == 4 else 2, 0, 0, 0)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw.tobytes(), 6))
                + chunk(b"IEND", b""))


def srgb_to_linear(c):
    c = np.asarray(c, np.float64)
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|]+', "_", s).strip() or "object"


# ------------------------------------------------------------------------------------------------ settings
TEX_SIZES = [("0", "Original", "Keep the baked resolution"), ("4096", "4K", ""), ("2048", "2K", ""),
             ("1024", "1K", ""), ("512", "512", "")]


class AUTOBAKE_Settings(bpy.types.PropertyGroup):
    # bake
    tex_dir: StringProperty(name="Texture Folder", subtype="DIR_PATH", default="//AutoBake_Textures/",
                            description="Where baked textures are saved (they stay linked in this .blend)")
    resolution: EnumProperty(name="Resolution", default="4096", items=[
        ("1024", "1K", "1024 x 1024"), ("2048", "2K", "2048 x 2048"), ("4096", "4K", "4096 x 4096")])
    margin: IntProperty(name="Margin (px)", default=16, min=2, max=64,
                        description="Pixels the bake bleeds past each UV island, so edges never show seams")
    samples: IntProperty(name="Samples", default=4, min=1, max=256,
                         description="Anti-aliasing samples per texel (lighting is never baked)")
    # export
    output_dir: StringProperty(name="Export Folder", subtype="DIR_PATH", default="//AutoBake_Export/",
                               description="FBX packages go in <folder>/FBX/<name>/, GLBs in <folder>/GLB/")
    export_name: StringProperty(name="Name", default="",
                                description="Package / file name (empty = the Blender scene's name)")
    c4d_renderer: EnumProperty(name="C4D Renderer", default="VRAY", items=[
        ("REDSHIFT", "Redshift / Standard", "Setup guide for Redshift Standard Material or C4D Standard/Physical"),
        ("VRAY", "V-Ray", "Setup guide for the V-Ray Material (Use Roughness workflow), plus Opacity maps")],
        description="Which Cinema 4D renderer the package's README_C4D.txt is written for")
    export_fbx: BoolProperty(name="FBX package (Cinema 4D)", default=True,
                             description="Full detail FBX + Textures/<Part>/ maps + a C4D setup guide")
    export_glb: BoolProperty(name="GLB (web AR / 360 / Amazon)", default=True,
                             description="One lightweight file per product: decimated mesh, compressed textures")
    glb_profile: EnumProperty(name="GLB For", default="AMAZON", items=[
        ("AMAZON", "Amazon", "Follow Amazon's 3D model rules: square 2K/4K textures, full PBR maps on every "
                             "material, <= 200K triangles, single-sided, resting on the floor. Checked after export"),
        ("WEB", "Web / 360 viewer", "Smallest file: texture cap, JPEG, auto-fit to a size target")])
    amazon_tex: EnumProperty(name="Texture Size", default="2048", items=[
        ("2048", "2K", "2048 x 2048 (Amazon minimum)"), ("4096", "4K", "4096 x 4096 (Amazon maximum)")])
    amazon_tris: IntProperty(name="Triangle Limit", default=200000, min=1000, max=200000,
                             description="Amazon: models should not exceed 200K triangles (all copies counted)")
    amazon_align: EnumProperty(name="Alignment", default="FLOOR", items=[
        ("FLOOR", "Floor / Tabletop", "Rests on Y = 0, centred at the base (jewelry, drinkware, shoes...)"),
        ("WALL", "Wall", "Back side on Z = 0, geometry towards +Z, centred on X/Y"),
        ("CEILING", "Ceiling", "Hangs below Y = 0 from the top surface, centred"),
        ("NONE", "Keep as is", "Export at the scene position")],
        description="Amazon alignment type. Model front must face Blender's Front view (-Y), which becomes +Z")
    amazon_size_cap: BoolProperty(name="Limit file size", default=True,
                                  description="If the GLB is over the size, retry with lower JPEG quality, Draco, "
                                              "2K textures, then fewer triangles (never below Amazon's 2K)")
    amazon_target_mb: FloatProperty(name="Max Size (MB)", default=5.0, min=1.0)
    glb_tex_size: EnumProperty(name="Max Texture", items=TEX_SIZES, default="1024",
                               description="Textures larger than this are downscaled inside the GLB only")
    glb_jpeg: BoolProperty(name="JPEG Textures", default=True,
                           description="Much smaller than PNG. Textures with transparency stay PNG")
    jpeg_quality: IntProperty(name="Quality", default=85, min=40, max=100)
    glb_tri_budget: IntProperty(name="Triangle Budget", default=300000, min=0, soft_max=2000000,
                                description="Decimate the GLB copy down to about this many triangles (0 = off). "
                                            "Your scene is never changed")
    glb_target_mb: FloatProperty(name="Target Size (MB)", default=50.0, min=0.1)
    glb_auto_fit: BoolProperty(name="Auto-fit to target", default=True,
                               description="If the GLB is over target, re-export with smaller textures, "
                                           "then fewer triangles, until it fits")
    glb_draco: BoolProperty(name="Draco mesh compression", default=True,
                            description="Shrinks geometry a lot, but not every viewer or marketplace accepts "
                                        "Draco GLBs - check the platform's 3D spec before uploading")
    refresh_old_bakes: BoolProperty(
        name="Update old bakes", default=True,
        description="Before exporting, re-bake parts baked with an older AutoBake (bake UV after Subdivision) into "
                    "the same texture folder, so the GLB can use clean lower subdivision levels instead of "
                    "jagged decimation")


# ------------------------------------------------------------------------------------------------ core bake
class BakeError(Exception):
    pass


STATE_KEY = "autobake"  # on the mesh: json {"slots": {i: [original, baked]}, "shown": "baked"|"original"}
DUPLICATORS = {"ARRAY", "MIRROR", "NODES", "SCREW", "PARTICLE_INSTANCE"}


def get_state(mesh):
    raw = mesh.get(STATE_KEY) if mesh else None
    try:
        return json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None


def set_state(mesh, st):
    if st is None:
        if STATE_KEY in mesh:
            del mesh[STATE_KEY]
    else:
        mesh[STATE_KEY] = json.dumps(st)


def missing_originals(obj):
    """Names of this object's original (pre-bake) materials that no longer exist in the file."""
    st = get_state(getattr(obj, "data", None)) if obj.type == "MESH" else None
    if not st:
        return []
    return sorted({orig for orig, _b in st["slots"].values() if bpy.data.materials.get(orig) is None})


def protect_originals(obj):
    """Fake user on the original materials: once baked nothing uses them, and Blender deletes unused data on save."""
    st = get_state(getattr(obj, "data", None)) if obj.type == "MESH" else None
    for orig, _b in (st or {}).get("slots", {}).values():
        m = bpy.data.materials.get(orig)
        if m is not None and not m.use_fake_user:
            m.use_fake_user = True


def show(obj, which):
    """Swap an object's baked slots between 'baked' and 'original' materials. Returns False if the object has no
    bake, or if a needed material is missing from the file."""
    st = get_state(getattr(obj, "data", None)) if obj.type == "MESH" else None
    if not st:
        return False
    ok = True
    for i, (orig, baked) in st["slots"].items():
        m = bpy.data.materials.get(baked if which == "baked" else orig)
        i = int(i)
        if m is None:
            ok = False
        elif i < len(obj.material_slots):
            obj.material_slots[i].material = m
    st["shown"] = which
    set_state(obj.data, st)
    protect_originals(obj)
    return ok


def select_only(context, obj):
    for o in context.view_layer.objects:
        o.select_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj


PLAIN_UV_SCALE = 0.2  # plain-material islands at 1/5 size (1/25 area): kept in 0-1, little texture space


def unwrap(context, obj, face_mats, island_margin):
    select_only(context, obj)
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_mode(type="FACE")
    """Unwrap EVERY face into one 0-1 layout (FBX/GLB need a clean UV set). Faces of baked materials get full
    texel density; faces of plain materials (flat colour, no texture) get small islands so they barely use space."""
    bm = bmesh.from_edit_mesh(obj.data)
    for f in bm.faces:
        f.select_set(True)
    bm.select_flush_mode()
    bmesh.update_edit_mesh(obj.data)
    bpy.ops.uv.smart_project(angle_limit=math.radians(66.0), island_margin=island_margin,
                             area_weight=0.0, correct_aspect=True, scale_to_bounds=False)
    bm = bmesh.from_edit_mesh(obj.data)
    uvl = bm.loops.layers.uv.active
    plain = [f for f in bm.faces if f.material_index not in face_mats]
    if plain and len(plain) < len(bm.faces):
        for f in plain:  # shrink plain-material faces (a similarity transform keeps their islands' shapes)
            for lp in f.loops:
                lp[uvl].uv = lp[uvl].uv * PLAIN_UV_SCALE
        bmesh.update_edit_mesh(obj.data)
        ts = context.scene.tool_settings
        sync = ts.use_uv_select_sync
        ts.use_uv_select_sync = True  # UV ops then act on the mesh selection (all faces) - no per-loop UV select API
        try:
            bpy.ops.uv.pack_islands(rotate=True, scale=True, margin=island_margin)
        finally:
            ts.use_uv_select_sync = sync
    bpy.ops.object.mode_set(mode="OBJECT")


def _mat_indices(mesh):
    a = np.empty(len(mesh.polygons), np.int32)
    mesh.polygons.foreach_get("material_index", a)
    return a


def _run_bake(kind, margin):
    kw = dict(margin=margin, margin_type="EXTEND", use_clear=True, target="IMAGE_TEXTURES",
              use_selected_to_active=False)
    if kind == "Normal":
        bpy.ops.object.bake(type="NORMAL", normal_space="TANGENT", normal_r="POS_X", normal_g="POS_Y",
                            normal_b="POS_Z", **kw)
    else:
        bpy.ops.object.bake(type="EMIT", **kw)


def load_or_reload(path, colorspace, straight_alpha):
    ap = os.path.normcase(os.path.abspath(path))
    img = next((i for i in bpy.data.images
                if i.source == "FILE" and os.path.normcase(os.path.abspath(bpy.path.abspath(i.filepath))) == ap),
               None)
    if img is None:
        img = bpy.data.images.load(path, check_existing=False)
    else:
        img.reload()
    img.colorspace_settings.name = colorspace
    img.alpha_mode = "STRAIGHT" if straight_alpha else "NONE"
    return img


def save_maps(maps, tex_dir, base):
    """Bake buffers -> PNG files. Returns {channel: Image | constant tuple, 'Alpha': 'BaseColorAlpha'?}."""
    px = {ch: pixels(img) for ch, img in maps.items()}
    cover = px["BaseColor"][:, 3] > 0.5
    has_alpha = False
    if "Alpha" in px:  # alpha lives in the base colour's alpha channel
        av = px.pop("Alpha")
        vals = av[cover, 0]
        if vals.size and vals.min() < 0.996:
            has_alpha = True
            px["BaseColor"][:, 3] = np.where(cover, av[:, 0], 0.0)
    final = {}
    part_dir = os.path.join(tex_dir, base)  # <Texture Folder>/<Part>/<Part>_<Map>.png
    os.makedirs(part_dir, exist_ok=True)
    for ch, a in px.items():
        img = maps[ch]
        rgb = a[cover, :3]
        keep_alpha = ch == "BaseColor" and has_alpha
        if not keep_alpha and (rgb.size == 0 or (rgb.max(0) - rgb.min(0)).max() < 1.5 / 255.0):
            if rgb.size:
                v = rgb.mean(0)
                v = srgb_to_linear(v) if ch in SRGB_CHANNELS else v
            else:
                d = DEFAULT[ch]
                v = d[:3] if isinstance(d, tuple) else (d, d, d)
            final[ch] = tuple(float(x) for x in v)  # constant -> stored on the material, no texture
            continue
        path = os.path.join(part_dir, f"{base}_{ch}.png")
        write_png(path, a if keep_alpha else a[:, :3], img.size[0], img.size[1])
        final[ch] = load_or_reload(path, img.colorspace_settings.name, keep_alpha)
    if has_alpha:
        final["Alpha"] = "BaseColorAlpha"
    return final


def build_material(name, final, uv_name, reuse=None, use_alpha=True):
    """use_alpha=False: this slot is opaque even when another slot on the same atlas is see-through (glass,
    clear coat...). Linking the shared alpha would make the whole part 'Blended', and EEVEE / web viewers then
    draw hidden inner faces (magnets, cavities) through the surface."""
    alpha = use_alpha and final.get("Alpha") == "BaseColorAlpha"
    mat = reuse or bpy.data.materials.new(name)
    if mat.node_tree is None:
        mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (400, 0)
    p = nt.nodes.new(PRINCIPLED)
    nt.links.new(p.outputs[0], out.inputs["Surface"])
    uv = nt.nodes.new("ShaderNodeUVMap")
    uv.uv_map, uv.location = uv_name, (-900, 0)
    y = [300]

    def tex(img):
        t = nt.nodes.new("ShaderNodeTexImage")
        t.image, t.location = img, (-600, y[0])
        nt.links.new(uv.outputs[0], t.inputs["Vector"])
        y[0] -= 300
        return t

    sock = {"BaseColor": "Base Color", "Metallic": "Metallic", "Roughness": "Roughness",
            "Emission": "Emission Color"}
    for ch, inp in sock.items():
        v = final.get(ch)
        if v is None:
            continue
        target = p.inputs[inp]
        if isinstance(v, bpy.types.Image):
            t = tex(v)
            nt.links.new(t.outputs["Color"], target)
            if ch == "BaseColor" and alpha:
                nt.links.new(t.outputs["Alpha"], p.inputs["Alpha"])
        elif target.type == "RGBA":
            target.default_value = (*v[:3], 1.0)
        else:
            target.default_value = v[0]
    e = final.get("Emission")
    black = e is None or (not isinstance(e, bpy.types.Image) and max(e[:3]) < 1e-4)
    p.inputs["Emission Strength"].default_value = 0.0 if black else 1.0
    n = final.get("Normal")
    if isinstance(n, bpy.types.Image):
        t = tex(n)
        nm = nt.nodes.new("ShaderNodeNormalMap")
        nm.location, nm.uv_map = (-250, y[0] + 300), uv_name
        nt.links.new(t.outputs["Color"], nm.inputs["Color"])
        nt.links.new(nm.outputs[0], p.inputs["Normal"])
    if hasattr(mat, "surface_render_method"):
        mat.surface_render_method = "BLENDED" if alpha else "DITHERED"
    return mat


GN_MOD = "AutoBake UV"
DATA_COLL = "AutoBake Data"


def needs_rig(obj):
    """Modifiers that create copies (Mirror, Array, GN...) would stack every copy onto the same bake pixels if
    the bake UV lived on the base mesh, so those objects get their bake UV after the modifier stack."""
    return any(m.type in DUPLICATORS and m.show_render and m.name != GN_MOD for m in obj.modifiers)


def rig_index(obj):
    """Where the bake-UV rig goes: right after the last modifier that makes copies. Subdivision / Curve / deforms
    after it carry the UV along, so the bake UV belongs to the 'cage' (like an artist unwrapping before
    subdividing) and the GLB can later use fewer subdivision levels with the same textures."""
    last = -1
    for i, m in enumerate(obj.modifiers):
        if m.type in DUPLICATORS and m.show_render and m.name != GN_MOD:
            last = i
    return last + 1


class _StackCut:
    """Temporarily turn off every modifier from index `start` on (to evaluate the mesh at the rig point)."""

    def __init__(self, obj, start):
        self.mods = [m for m in list(obj.modifiers)[start:] if m.show_viewport]

    def __enter__(self):
        for m in self.mods:
            m.show_viewport = False
        return self

    def __exit__(self, *exc):
        for m in self.mods:
            m.show_viewport = True
        return False


def rig_point_loops(context, obj):
    """Corner count where the rig reads its proxy (the modifiers after the rig are switched off for this)."""
    md = obj.modifiers.get(GN_MOD)
    k = list(obj.modifiers).index(md) if md is not None else len(obj.modifiers)
    with _StackCut(obj, k + 1 if md is not None else k):
        dg = context.evaluated_depsgraph_get()
        dg.update()
        n = len(obj.evaluated_get(dg).data.loops)
    context.evaluated_depsgraph_get().update()
    return n


def lowerable_subsurfs(obj):
    """Subdivision modifiers whose levels can drop without breaking the bake UV: all of them when the bake UV is
    on the mesh itself, else only those after the rig. Rigs from AutoBake < 0.9.2 sit last (re-bake to fix)."""
    md = obj.modifiers.get(GN_MOD)
    start = list(obj.modifiers).index(md) + 1 if md is not None else 0
    return [m for m in list(obj.modifiers)[start:] if m.type == "SUBSURF" and m.show_viewport and m.levels > 0]


def outdated_bake(obj):
    """Baked with AutoBake < 0.9.2: the bake-UV rig sits after a Subdivision that follows the last copy modifier,
    so the GLB can't lower that Subdivision (the bake UV was unwrapped on the subdivided mesh). A re-bake fixes it.
    A Subdivision *before* Mirror/Array is not counted: no bake can move the rig in front of it."""
    if obj.type != "MESH":
        return False
    md = obj.modifiers.get(GN_MOD)
    if md is None:
        return False
    mods = list(obj.modifiers)
    return any(m.type == "SUBSURF" and m.show_viewport and m.levels > 0
               for m in mods[rig_index(obj):mods.index(md)])


def bake_location(obj):
    """(texture folder, part folder name, resolution) of an existing bake, read from its saved texture files
    (<Texture Folder>/<Part>/<Part>_<Map>.png)."""
    for sl in obj.material_slots:
        m = sl.material
        if m is None or not m.get("autobake_source") or m.node_tree is None:
            continue
        for n in m.node_tree.nodes:
            img = getattr(n, "image", None)
            if n.bl_idname == "ShaderNodeTexImage" and img is not None and img.filepath:
                path = bpy.path.abspath(img.filepath, library=img.library)
                part_dir = os.path.dirname(path)
                if os.path.isdir(part_dir):
                    return os.path.dirname(part_dir), os.path.basename(part_dir), str(img.size[0])
    return None, None, None


def remove_uv_rig(obj):
    md = obj.modifiers.get(GN_MOD)
    if md is not None:
        ng = md.node_group
        obj.modifiers.remove(md)
        if ng is not None and ng.users == 0:
            bpy.data.node_groups.remove(ng)
    px = bpy.data.objects.get(obj.get("autobake_proxy", "") or "")
    if px is not None and not any(o.get("autobake_proxy") == px.name for o in bpy.data.objects if o != obj):
        me = px.data
        bpy.data.objects.remove(px)
        if me.users == 0:
            bpy.data.meshes.remove(me)
    if "autobake_proxy" in obj:
        del obj["autobake_proxy"]


def attach_uv_rig(obj, proxy, ng):
    md = obj.modifiers.get(GN_MOD) or obj.modifiers.new(GN_MOD, "NODES")
    md.node_group = ng
    md.show_in_editmode = False
    cur, want = list(obj.modifiers).index(md), rig_index(obj)
    want = want - 1 if want > cur else want  # rig_index counts past itself when it sits before a duplicator
    if cur != want:
        obj.modifiers.move(cur, want)
    obj["autobake_proxy"] = proxy.name


def build_uv_rig(context, obj, complex_idx, island_margin):
    """Unwrap the bake UV on the evaluated (post-modifier) mesh, keep it on a hidden proxy mesh, and feed it
    back into the live object with a Geometry Nodes modifier at the end of its stack. Mirror / Array /
    Subdivision / Curve stay live; every mirrored or arrayed copy gets its own texture space."""
    remove_uv_rig(obj)
    k = rig_index(obj)
    with _StackCut(obj, k):
        dg = context.evaluated_depsgraph_get()
        dg.update()
        pm = bpy.data.meshes.new_from_object(obj.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
    pm.name = f"{obj.name}_AutoBakeUV"
    if BAKE_UV not in pm.uv_layers:
        pm.uv_layers.new(name=BAKE_UV, do_init=False)
    pm.uv_layers.active = pm.uv_layers[BAKE_UV]
    proxy = bpy.data.objects.new(pm.name, pm)
    context.scene.collection.objects.link(proxy)
    unwrap(context, proxy, complex_idx, island_margin)
    context.scene.collection.objects.unlink(proxy)
    coll = bpy.data.collections.get(DATA_COLL) or bpy.data.collections.new(DATA_COLL)
    if coll.name not in context.scene.collection.children:
        context.scene.collection.children.link(coll)
    coll.hide_render = True
    coll.hide_viewport = True
    coll.objects.link(proxy)
    proxy.hide_render = True

    ng = bpy.data.node_groups.new(f"AutoBake UV {obj.name}", "GeometryNodeTree")
    ng.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    ng.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    N, L = ng.nodes, ng.links
    gi, go = N.new("NodeGroupInput"), N.new("NodeGroupOutput")
    info = N.new("GeometryNodeObjectInfo")
    info.transform_space = "ORIGINAL"
    info.inputs["Object"].default_value = proxy
    attr = N.new("GeometryNodeInputNamedAttribute")
    attr.data_type = "FLOAT_VECTOR"
    attr.inputs["Name"].default_value = BAKE_UV
    idx = N.new("GeometryNodeInputIndex")
    samp = N.new("GeometryNodeSampleIndex")
    samp.data_type, samp.domain = "FLOAT_VECTOR", "CORNER"
    store = N.new("GeometryNodeStoreNamedAttribute")
    store.data_type, store.domain = "FLOAT2", "CORNER"
    store.inputs["Name"].default_value = BAKE_UV
    L.new(info.outputs["Geometry"], samp.inputs["Geometry"])
    L.new(attr.outputs["Attribute"], samp.inputs["Value"])
    L.new(idx.outputs["Index"], samp.inputs["Index"])
    L.new(gi.outputs[0], store.inputs["Geometry"])
    L.new(samp.outputs[0], store.inputs["Value"])
    L.new(store.outputs["Geometry"], go.inputs[0])
    for i, n in enumerate((gi, info, attr, idx, samp, store, go)):
        n.location = (i * 200 - 600, 0)
    attach_uv_rig(obj, proxy, ng)
    n_live = rig_point_loops(context, obj)
    if n_live != len(pm.loops):
        remove_uv_rig(obj)
        raise BakeError(f"{obj.name}: modifier result changed while building the bake UV "
                        f"({n_live} vs {len(pm.loops)} corners)")
    return proxy, ng


TOPOLOGY_SAFE = {  # modifiers that only move vertices: twins may differ here and still share one bake UV
    "ARMATURE", "CAST", "CURVE", "DISPLACE", "HOOK", "LAPLACIANDEFORM", "LATTICE", "MESH_DEFORM", "SHRINKWRAP",
    "SIMPLE_DEFORM", "SMOOTH", "CORRECTIVE_SMOOTH", "LAPLACIANSMOOTH", "SURFACE_DEFORM", "WARP", "WAVE",
    "MESH_CACHE", "MESH_SEQUENCE_CACHE", "NORMAL_EDIT", "WEIGHTED_NORMAL", "UV_PROJECT", "UV_WARP",
    "VERTEX_WEIGHT_EDIT", "VERTEX_WEIGHT_MIX", "VERTEX_WEIGHT_PROXIMITY", "DATA_TRANSFER"}


def topology_key(o):
    """Modifiers that can change the face / corner layout, with their settings. Two objects on the same mesh with
    the same key produce the same corners in the same order, so one bake UV (by corner index) fits both."""
    sig = []
    for m in o.modifiers:
        if not (m.show_render and m.show_viewport) or m.name == GN_MOD or m.type in TOPOLOGY_SAFE:
            continue
        vals = []
        for p in m.bl_rna.properties:
            if p.identifier in {"rna_type", "name", "show_expanded", "is_active", "show_on_cage", "show_in_editmode",
                                "show_viewport", "show_render", "is_override_data", "persistent_uid",
                                "use_pin_to_last"} or p.type == "COLLECTION":
                continue
            v = getattr(m, p.identifier, None)
            if isinstance(v, bpy.types.ID):
                v = v.name
            elif p.type == "POINTER":
                continue
            elif hasattr(v, "__len__") and not isinstance(v, str):
                v = tuple(v)
            vals.append((p.identifier, v))
        sig.append((m.type, tuple(vals)))
    return tuple(sig)


def share_bake(context, o, log):
    """After baking o: every other object in the file that uses the same mesh shows the same baked materials (they
    live on the mesh). If o's bake UV lives after the modifier stack (rig), each twin needs that rig too, or it
    reads the plain mesh UVs and the textures land scrambled. Twins whose modifiers change the layout are reported."""
    twins = [x for x in bpy.data.objects if x is not o and x.type == "MESH" and x.data == o.data]
    if not twins:
        return
    md = o.modifiers.get(GN_MOD)
    if md is None:
        bad = [x.name for x in twins if needs_rig(x)]
        if bad:
            log.append(f"{o.name}: {len(bad)} object(s) sharing this mesh have Mirror/Array/GN copies that "
                       f"{o.name} doesn't, so their copies overlap in the texture: {', '.join(bad[:5])}"
                       f"{' ...' if len(bad) > 5 else ''} - make them single-user and bake them")
        return
    px = bpy.data.objects.get(o.get("autobake_proxy", "") or "")
    key, n_ok, bad = topology_key(o), 0, []
    dg = context.evaluated_depsgraph_get()
    for x in twins:
        if topology_key(x) != key:
            bad.append(x.name)
            continue
        if x.get("autobake_proxy") != o["autobake_proxy"]:
            remove_uv_rig(x)
        attach_uv_rig(x, px, md.node_group)
        n_ok += 1
    n = len(px.data.loops)
    for x in twins:
        if x.name not in bad and rig_point_loops(context, x) != n:  # safety net: never show scrambled
            remove_uv_rig(x)
            bad.append(x.name)
            n_ok -= 1
    if n_ok:
        log.append(f"{o.name}: bake shared with {n_ok} other object(s) using the same mesh")
    if bad:
        log.append(f"{o.name}: {len(bad)} object(s) share this mesh but their modifiers change its layout, so the "
                   f"bake can't fit them: {', '.join(bad[:5])}{' ...' if len(bad) > 5 else ''} - make them "
                   f"single-user (Object > Relations) and bake them")


def run_steps(gen):
    """Drive a step generator to the end (no UI) and return its result."""
    while True:
        try:
            next(gen)
        except StopIteration as e:
            return e.value


def bake_in_place(context, obj, s, tex_dir, log):
    return run_steps(bake_steps(context, obj, s, tex_dir, log))


def bake_steps(context, obj, s, tex_dir, log):
    """Bake obj's procedural materials; slots get '<material>_Baked' copies wired to saved textures.
    The mesh gains a 'BakeUV' map; original materials and UVs are kept (toggle back any time).
    Generator: yields (fraction 0-1, label) between steps so the UI can show progress; returns True/False."""
    if obj.type != "MESH":
        log.append(f"{obj.name}: skipped ({obj.type.lower()} - convert to mesh first)")
        return False
    mesh = obj.data
    if get_state(mesh):
        gone = missing_originals(obj)
        if gone:  # re-baking the baked textures onto a new UV layout would produce garbage
            log.append(f"{obj.name}: skipped - original material(s) missing from this file: {', '.join(gone)}. "
                       f"Use 'Recover Originals' in the AutoBake panel to bring them back from another .blend")
            return False
        show(obj, "original")  # always re-bake from the real materials
    mats = [sl.material for sl in obj.material_slots]
    infos = [analyze_material(m) for m in mats]
    for inf in infos:
        for w in inf["warnings"]:
            log.append(f"{obj.name}: {w}")
    used = set(np.unique(_mat_indices(mesh)).tolist()) if mesh.polygons and mats else set()
    complex_idx = {i for i, inf in enumerate(infos) if not inf["plain"]} & used
    if not complex_idx:
        log.append(f"{obj.name}: nothing to bake (plain materials)")
        return False
    yield 0.02, "unwrapping bake UV"
    remove_uv_rig(obj)  # a previous bake's rig is rebuilt below if still needed
    rigged = needs_rig(obj)

    res, mpx = int(s.resolution), s.margin
    if not mesh.uv_layers:
        mesh.uv_layers.new(name="UVMap", do_init=False)
    orig_uv = next((l.name for l in mesh.uv_layers if l.active_render and l.name != BAKE_UV),
                   next((l.name for l in mesh.uv_layers if l.name != BAKE_UV), None))
    if orig_uv is None:  # only a BakeUV left from an old bake: treat it as the original
        mesh.uv_layers[BAKE_UV].name = orig_uv = "UVMap"
    if BAKE_UV not in mesh.uv_layers:
        mesh.uv_layers.new(name=BAKE_UV, do_init=True)
    mesh.uv_layers.active = mesh.uv_layers[BAKE_UV]
    mesh.uv_layers[orig_uv].active_render = True
    if rigged:  # unwrap after Mirror / Array / GN so copies don't overlap; fed back by a GN modifier
        build_uv_rig(context, obj, complex_idx, (2.0 * mpx + 2.0) / res)
        log.append(f"{obj.name}: bake UV unwrapped after Mirror/Array copies, before Subdivision "
                   f"('{GN_MOD}' modifier)")
    else:
        unwrap(context, obj, complex_idx, (2.0 * mpx + 2.0) / res)
    mesh.uv_layers.active = mesh.uv_layers[BAKE_UV]
    mesh.uv_layers[orig_uv].active_render = True

    created = {"materials": [], "images": [], "node_groups": []}
    base = safe_name(obj.name)
    maps = {}
    try:
        dummy = new_image(f"AB_dummy_{base}", 16, False)
        created["images"].append(dummy)
        work = []  # (material, output node, original surface source)
        for i, m in enumerate(mats):
            w = m.copy() if m is not None else bpy.data.materials.new(f"AB_empty_{i}")
            created["materials"].append(w)
            if w.node_tree is None:
                w.use_nodes = True
            obj.material_slots[i].material = w
            if i in complex_idx:
                pin_uv(w.node_tree, orig_uv, created["node_groups"])
            out = output_node(w) or w.node_tree.nodes.new("ShaderNodeOutputMaterial")
            work.append((w, out, follow(out.inputs["Surface"])))

        needs = {"BaseColor", "Metallic", "Roughness"}
        for i in complex_idx:
            needs |= infos[i]["needs"]
        channels = [c for c in (*CHANNELS, "Normal") if c in needs]
        scene = context.scene
        scene.cycles.samples = s.samples
        if hasattr(scene.cycles, "use_adaptive_sampling"):
            scene.cycles.use_adaptive_sampling = False
        select_only(context, obj)
        for k, ch in enumerate(channels):
            yield 0.1 + 0.8 * k / len(channels), f"baking {ch} ({k + 1}/{len(channels)})"
            select_only(context, obj)
            img = new_image(f"AB_{base}_{ch}", res, ch in SRGB_CHANNELS)
            created["images"].append(img)
            tmp = []
            try:
                for i, (w, out, surf) in enumerate(work):
                    nt = w.node_tree
                    tn = nt.nodes.new("ShaderNodeTexImage")
                    tn.image = img if i in complex_idx else dummy
                    for n in nt.nodes:
                        n.select = False
                    tn.select = True
                    nt.nodes.active = tn
                    b = None
                    if ch != "Normal" and i in complex_idx:
                        b = ChannelBuilder(nt)
                        b.wire(out, ch, surf)
                    tmp.append((nt, b, tn))
                _run_bake(ch, mpx)
            finally:
                for (nt, b, tn), (w, out, surf) in zip(tmp, work):
                    if b:
                        b.clear()
                        if surf is not None:
                            nt.links.new(surf, out.inputs["Surface"])
                    nt.nodes.remove(tn)
            maps[ch] = img
        yield 0.92, "saving textures"
        final = save_maps(maps, tex_dir, base)
    finally:
        for i, m in enumerate(mats):
            obj.material_slots[i].material = m
        for m in created["materials"]:
            bpy.data.materials.remove(m)
        for g in created["node_groups"]:
            bpy.data.node_groups.remove(g)
        for img in created["images"]:
            bpy.data.images.remove(img)

    slots = {}
    for i in sorted(complex_idx):
        src = mats[i]
        old = bpy.data.materials.get(f"{src.name}_Baked")
        reuse = old if old is not None and old.get("autobake_mesh") == mesh.name else None
        bm = build_material(f"{src.name}_Baked", final, BAKE_UV, reuse, use_alpha="Alpha" in infos[i]["needs"])
        bm["autobake_source"], bm["autobake_mesh"] = src.name, mesh.name
        tr = material_transmission(src)
        pb = next((n for n in bm.node_tree.nodes if n.bl_idname == PRINCIPLED), None)
        if pb is not None:
            pb.inputs["Transmission Weight"].default_value = tr[0] if tr else 0.0
            pb.inputs["IOR"].default_value = tr[1] if tr else 1.5
        if tr:
            log.append(f"{obj.name}: '{src.name}' kept as glass (transmission {tr[0]:.2f}, IOR {tr[1]:.2f})")
        slots[str(i)] = [src.name, bm.name]
        src.use_fake_user = True  # keep the original in the .blend (nothing uses it once the slot shows the bake)
    set_state(mesh, {"slots": slots, "shown": "original", "uv": orig_uv})
    show(obj, "baked")
    log.append(f"{obj.name}: " + ", ".join(
        f"{k}={'texture' if isinstance(v, bpy.types.Image) else 'value'}" for k, v in final.items()
        if k != "Alpha") + (" + alpha" if "Alpha" in final else ""))
    return True


def clear_bake(obj):
    st = get_state(obj.data) if obj.type == "MESH" else None
    if not st:
        return False
    show(obj, "original")
    mesh = obj.data
    for _, baked in st["slots"].values():
        m = bpy.data.materials.get(baked)
        if m is not None and m.users == 0:
            bpy.data.materials.remove(m)
    for x in [o for o in bpy.data.objects if o.type == "MESH" and o.data == mesh]:  # twins share the bake
        remove_uv_rig(x)
    if BAKE_UV in mesh.uv_layers:
        mesh.uv_layers.remove(mesh.uv_layers[BAKE_UV])
    if st.get("uv") in mesh.uv_layers:
        mesh.uv_layers.active = mesh.uv_layers[st["uv"]]
        mesh.uv_layers[st["uv"]].active_render = True
    set_state(mesh, None)
    return True


# ------------------------------------------------------------------------------------------------ export
EXPORT_TYPES = {"MESH", "CURVE", "SURFACE", "FONT", "META"}


def op_kwargs(op, **kw):
    """Drop keyword arguments this Blender's exporter doesn't have (keeps us working across versions)."""
    props = op.get_rna_type().properties.keys()
    return {k: v for k, v in kw.items() if k in props}


def tri_count(mesh):
    mesh.calc_loop_triangles()
    return len(mesh.loop_triangles)


def mesh_images(meshes):
    imgs = []
    for me in meshes:
        for m in me.materials:
            if m and m.node_tree:
                for n in m.node_tree.nodes:
                    if n.bl_idname == "ShaderNodeTexImage" and n.image and n.image not in imgs:
                        imgs.append(n.image)
    return imgs


def modifier_key(o):
    """Hashable key: objects with the same mesh + identical, self-contained modifier stacks evaluate to the same
    local geometry, so the export can store it once (a chain of linked-duplicate links -> one mesh).
    None = not shareable (modifiers that read other objects or world position)."""
    if o.type != "MESH":
        return None
    # materials too: slots linked to the OBJECT can differ between objects sharing one mesh
    sig = [o.data.name, tuple(sl.material.name if sl.material else None for sl in o.material_slots)]
    for m in o.modifiers:
        if not m.show_render:
            continue
        if m.name == GN_MOD and m.type == "NODES":  # bake-UV rig: reads only its own proxy -> deterministic
            sig.append(("AB_UV", o.get("autobake_proxy"), getattr(m.node_group, "name", None)))
            continue
        vals = []
        for p in m.bl_rna.properties:
            if p.identifier in {"rna_type", "name", "show_expanded", "is_active", "show_on_cage", "show_in_editmode",
                                "show_viewport", "is_override_data", "persistent_uid", "use_pin_to_last"}:
                continue
            v = getattr(m, p.identifier, None)
            if p.type == "POINTER":
                if isinstance(v, bpy.types.Object):
                    return None  # depends on another object's transform
                v = getattr(v, "name", None) if isinstance(v, bpy.types.ID) else None
            elif p.type == "COLLECTION":
                continue
            elif hasattr(v, "__len__") and not isinstance(v, str):
                v = tuple(v)
            vals.append((p.identifier, v))
        if m.type in {"NODES", "SURFACE_DEFORM", "MESH_DEFORM", "LAPLACIANDEFORM", "PARTICLE_SYSTEM", "CLOTH",
                      "SOFT_BODY", "FLUID", "DYNAMIC_PAINT", "OCEAN"}:
            return None  # can read the scene / time; keep unique
        sig.append((m.type, tuple(vals)))
    try:
        hash(tuple(sig))
    except TypeError:
        return None
    return tuple(sig)


LOW_SHARP_ANGLE = math.radians(70.0)  # tuned on flat + rounded link tests (tests/verify_decimate_shading.py)
LOW_WN_WEIGHT = 20


def fix_low_normals(context, me):
    """Reduction leaves long fan triangles from corners to holes/rims. Smooth shading then drags the rim's
    tilted normal across the whole face -> a dark wedge. Split edges sharper than ~70 degrees and let large
    faces dominate the vertex normals (Weighted Normal, face area), so flat faces shade flat again.
    Returns a new mesh and frees `me`."""
    if not me.polygons:
        return me
    if hasattr(me, "set_sharp_from_angle"):
        me.set_sharp_from_angle(angle=LOW_SHARP_ANGLE)
    tmp = bpy.data.objects.new("__ab_wn", me)
    context.scene.collection.objects.link(tmp)
    wn = tmp.modifiers.new("Weighted Normal", "WEIGHTED_NORMAL")
    wn.mode, wn.weight, wn.keep_sharp = "FACE_AREA", LOW_WN_WEIGHT, True
    dg = context.evaluated_depsgraph_get()
    dg.update()
    out = bpy.data.meshes.new_from_object(tmp.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
    bpy.data.objects.remove(tmp)
    if me.users == 0:
        bpy.data.meshes.remove(me)
    return out


class ExportCopies:
    """Modifier-applied copies of the selection, named like the originals while exporting.
    Objects that share a mesh and have no modifiers keep sharing it (GLB stores it once)."""

    def __init__(self, context, objs, log):
        self.context, self.log = context, log
        self.pairs, self.base, self.cache, self.extra, self.pair_base = [], [], {}, [], []
        self.src, self.levels, self.clean, self.old_rig = {}, {}, None, []
        self.decimated, self.detail = {}, {}  # reduced meshes; high-to-low normal bakes per reduced mesh
        self.collapsed = set()  # reduced meshes that had to be decimated (lost shape) -> get a detail bake
        dg = context.evaluated_depsgraph_get()
        for o in objs:
            key = modifier_key(o)
            mesh = self.cache.get(key) if key is not None else None
            if mesh is None:
                mesh = bpy.data.meshes.new_from_object(o.evaluated_get(dg), preserve_all_data_layers=True,
                                                       depsgraph=dg)
                for i, slot in enumerate(o.material_slots):
                    if i < len(mesh.materials):
                        mesh.materials[i] = slot.material
                if BAKE_UV in mesh.uv_layers:  # baked objects ship one UV set: the bake UV
                    for n in [l.name for l in mesh.uv_layers if l.name != BAKE_UV]:
                        mesh.uv_layers.remove(mesh.uv_layers[n])
                    mesh.uv_layers[BAKE_UV].active_render = True
                self.base.append(mesh)
                self.src[mesh.name] = o
                if outdated_bake(o):
                    self.old_rig.append(o.name)
                if key is not None:
                    self.cache[key] = mesh
            dup = bpy.data.objects.new(o.name + "__abx", mesh)
            dup.matrix_world = o.matrix_world.copy()
            context.scene.collection.objects.link(dup)
            self.pairs.append((o, dup))
            self.pair_base.append(mesh.name)
            for sl in o.material_slots:
                m = sl.material
                if m and not analyze_material(m)["plain"] and not m.get("autobake_source"):
                    log.append(f"{o.name}: material '{m.name}' is not baked; exported with base values only")
        if self.old_rig:
            log.append(f"Baked with AutoBake < 0.9.2, so the GLB has to decimate them instead of using fewer "
                       f"subdivision levels (rougher edges): {', '.join(self.old_rig[:6])}"
                       f"{' ...' if len(self.old_rig) > 6 else ''} - re-bake them for a cleaner GLB")
        self.log[:] = list(dict.fromkeys(self.log))
        self.tris = sum(tri_count(m) for m in self.base)

    def _like_base(self, me, base):
        """Give a re-evaluated mesh the export state of its base mesh: same materials, bake UV only, cleaned."""
        for i in range(min(len(me.materials), len(base.materials))):
            me.materials[i] = base.materials[i]
        if BAKE_UV in me.uv_layers:
            for n in [l.name for l in me.uv_layers if l.name != BAKE_UV]:
                me.uv_layers.remove(me.uv_layers[n])
            me.uv_layers[BAKE_UV].active_render = True
        if self.clean is not None:
            self.clean(me)
        return me

    def _level(self, base, drop):
        """Base mesh's object re-evaluated with `drop` fewer subdivision levels (cached)."""
        k = (base.name, drop)
        if k not in self.levels:
            o = self.src[base.name]
            subs = lowerable_subsurfs(o)
            keep = [m.levels for m in subs]
            try:
                for m in subs:
                    m.levels = max(0, m.levels - drop)
                dg = self.context.evaluated_depsgraph_get()
                dg.update()
                me = bpy.data.meshes.new_from_object(o.evaluated_get(dg), preserve_all_data_layers=True,
                                                     depsgraph=dg)
            finally:
                for m, lv in zip(subs, keep):
                    m.levels = lv
                self.context.evaluated_depsgraph_get().update()
            self.levels[k] = self._like_base(me, base)
        else:
            self._like_base(self.levels[k], base)  # materials may have been swapped since
        return self.levels[k]

    def _dissolve(self, src, deg):
        """Planar reduction: merge neighbouring faces that are flat to within `deg` degrees. Curved edges, rims,
        silhouettes, material borders and UV seams are left exactly as they are."""
        tmp = bpy.data.objects.new("__ab_flat", src)
        self.context.scene.collection.objects.link(tmp)
        mod = tmp.modifiers.new("Planar", "DECIMATE")
        mod.decimate_type, mod.angle_limit = "DISSOLVE", math.radians(deg)
        mod.delimit = {"MATERIAL", "SEAM", "SHARP", "UV"}
        dg = self.context.evaluated_depsgraph_get()
        dg.update()
        low = bpy.data.meshes.new_from_object(tmp.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
        bpy.data.objects.remove(tmp)
        return low

    @staticmethod
    def _shape_error(src, low):
        """Largest distance from src's vertices to low's surface, as a fraction of src's size."""
        co = np.empty(len(low.vertices) * 3, np.float32)
        low.vertices.foreach_get("co", co)
        tree = BVHTree.FromPolygons([Vector(v) for v in co.reshape(-1, 3)], [tuple(p.vertices) for p in low.polygons])
        pts = np.empty(len(src.vertices) * 3, np.float32)
        src.vertices.foreach_get("co", pts)
        pts = pts.reshape(-1, 3)
        if len(pts) > 60000:
            pts = pts[::len(pts) // 60000 + 1]
        size = float(np.linalg.norm(pts.max(0) - pts.min(0))) or 1.0
        worst = 0.0
        for p in pts:
            hit = tree.find_nearest(Vector(p))
            if hit[0] is not None:
                worst = max(worst, hit[3])
        return worst / size

    def _planar(self, src, target):
        """Smallest planar reduction of src that fits `target` triangles without changing its shape, or None."""
        m = self._dissolve(src, PLANAR_MAX_DEG)
        if tri_count(m) > target:
            bpy.data.meshes.remove(m)
            return None
        lo, hi, best = 0.0, PLANAR_MAX_DEG, m
        for _ in range(6):  # least flattening that still fits
            mid = (lo + hi) / 2
            c = self._dissolve(src, mid)
            if tri_count(c) <= target:
                bpy.data.meshes.remove(best)
                best, hi = c, mid
            else:
                bpy.data.meshes.remove(c)
                lo = mid
        if self._shape_error(src, best) > PLANAR_TOL:
            bpy.data.meshes.remove(best)
            return None
        return fix_low_normals(self.context, best)

    def _reduce(self, me, ratio):
        """Fewer triangles, best shape first (finest subdivision level that fits):
        1. a subdivision level that fits as is, or one made to fit by merging only its flat faces (planar: crisp
           panel edges, round rims, exact material borders and UVs - nothing curved moves);
        2. only when no level can be made to fit that way: the level just above the target, flat faces merged,
           then a light decimate for the rest."""
        target = ratio * tri_count(me)
        k = (me.name, round(target))
        if k in self.decimated:
            return self.decimated[k]
        o = self.src.get(me.name)
        n_lv = max((m.levels for m in lowerable_subsurfs(o)), default=0) if o is not None else 0
        above, res = me, None
        for drop in range(0, n_lv + 1):
            lv = me if drop == 0 else self._level(me, drop)
            t = tri_count(lv)
            if t <= target:
                if t >= LEVEL_MIN_FILL * target or drop == 0:
                    return lv
                break  # this level is far too coarse: shape the finer one down instead
            res = self._planar(lv, target)
            if res is not None:
                break
            above = lv
        if res is None:
            pre = self._dissolve(above, PLANAR_MAX_DEG)
            if self._shape_error(above, pre) > PLANAR_TOL:
                bpy.data.meshes.remove(pre)
                pre = above
            r = target / max(1, tri_count(pre))
            if r >= 0.98:
                res = pre if pre is above else fix_low_normals(self.context, pre)
            else:
                tmp = bpy.data.objects.new("__ab_dec", pre)
                self.context.scene.collection.objects.link(tmp)
                mod = tmp.modifiers.new("Decimate", "DECIMATE")
                mod.ratio = r
                dg = self.context.evaluated_depsgraph_get()
                dg.update()
                low = bpy.data.meshes.new_from_object(tmp.evaluated_get(dg), preserve_all_data_layers=True,
                                                      depsgraph=dg)
                bpy.data.objects.remove(tmp)
                if pre is not above and pre.users == 0:
                    bpy.data.meshes.remove(pre)
                res = fix_low_normals(self.context, low)
                self.collapsed.add(res.name)
        self.decimated[k] = res
        return res

    def set_ratio(self, ratio):
        """Point every copy at a decimated version of its base mesh (ratio 1 = full detail)."""
        swap = {}
        for me in self.base:
            if ratio >= 0.999 or not me.polygons:
                swap[me.name] = me
                continue
            swap[me.name] = self._reduce(me, ratio)
        for (o, dup), b in zip(self.pairs, self.pair_base):
            dup.data = swap[b]
        keep = set(self.base) | set(self.levels.values()) | set(self.decimated.values())
        old, self.extra = self.extra, [m for m in swap.values() if m not in keep]
        for m in old:
            if m.users == 0 and m not in keep:
                bpy.data.meshes.remove(m)
        return sum(tri_count(m) for m in swap.values())

    def total_tris(self):
        """Triangles as a viewer draws them: every copy counted (shared meshes counted per object)."""
        per = {}
        return sum(per.setdefault(d.data.name, tri_count(d.data)) for _, d in self.pairs)

    def use_materials(self, mapping):
        """Swap materials on the export meshes only (call before set_ratio so decimated meshes inherit)."""
        for me in self.base:
            for i, m in enumerate(me.materials):
                if m in mapping:
                    me.materials[i] = mapping[m]

    def select(self):
        for o in self.context.view_layer.objects:
            o.select_set(False)
        for _, d in self.pairs:
            d.select_set(True)
        self.context.view_layer.objects.active = self.pairs[0][1]

    def meshes(self):
        return list({d.data for _, d in self.pairs})

    def __enter__(self):
        self.renamed = []
        for src, dup in self.pairs:
            orig = src.name
            src.name = orig + "__ab_src"
            dup.name = orig
            self.renamed.append((src, dup, orig))
        return self

    def __exit__(self, *exc):
        for src, dup, orig in self.renamed:
            dup.name = orig + "__abx"
            src.name = orig
        self.renamed = []
        return False

    def free(self):
        for _, d in self.pairs:
            bpy.data.objects.remove(d)
        for m in self.base + self.extra + list(self.levels.values()) + list(self.decimated.values()):
            if m.name in bpy.data.meshes and m.users == 0:
                bpy.data.meshes.remove(m)


MAP_SUFFIXES = ("BaseColor", "Metallic", "Roughness", "Normal", "Emission")


def image_part(img, src_path):
    """Part folder for an image: baked maps live in <library>/<Part>/<Part>_<Map>.png; anything else -> 'Other'."""
    if src_path:
        stem = os.path.splitext(os.path.basename(src_path))[0]
        parent = os.path.basename(os.path.dirname(src_path))
        if parent and any(stem == f"{parent}_{m}" for m in MAP_SUFFIXES):
            return parent
    return "Other"


def split_ngons(me):
    """Triangulate only faces with more than 4 corners (C4D would split them its own way and shift face numbers)."""
    bm = bmesh.new()
    bm.from_mesh(me)
    big = [f for f in bm.faces if len(f.verts) > 4]
    if big:
        bmesh.ops.triangulate(bm, faces=big, quad_method="BEAUTY", ngon_method="BEAUTY")
        bm.to_mesh(me)
        me.update()
    bm.free()


def face_runs(me):
    """Per-face material slot as run-length pairs [[slot, count], ...] in face order."""
    idx = _mat_indices(me)
    runs = []
    for v in idx.tolist():
        if runs and runs[-1][0] == v:
            runs[-1][1] += 1
        else:
            runs.append([v, 1])
    lt = np.empty(len(me.polygons), np.int32)
    me.polygons.foreach_get("loop_total", lt)
    # points + triangles let the C4D script tell apart different parts that share a name and face count
    return {"count": int(len(idx)), "runs": runs, "points": len(me.vertices), "tris": int((lt == 3).sum())}


def export_fbx(context, s, ec, folder, name):
    """Full-detail FBX in folder/, maps copied to folder/Textures/<Part>/ and referenced relatively.
    Returns (fbx path, {material: (objects, [relative map paths], uses_alpha)})."""
    tex_root = os.path.join(folder, "Textures")
    os.makedirs(tex_root, exist_ok=True)
    ec.set_ratio(1.0)
    for me in ec.base:  # export copies only: split 5+ sided faces so C4D keeps Blender's face numbering 1:1
        split_ngons(me)
    moved, rel = [], {}
    try:
        for img in mesh_images(ec.meshes()):
            src = bpy.path.abspath(img.filepath, library=img.library) if img.filepath else ""
            part = image_part(img, src)
            fname = safe_name(os.path.basename(src) or img.name)
            if not fname.lower().endswith((".png", ".jpg", ".jpeg", ".tga", ".tif", ".tiff", ".exr", ".bmp")):
                fname += ".png"
            os.makedirs(os.path.join(tex_root, part), exist_ok=True)
            dst = os.path.join(tex_root, part, fname)
            if src and os.path.isfile(src) and not img.packed_file:
                if os.path.normcase(os.path.abspath(src)) != os.path.normcase(os.path.abspath(dst)):
                    shutil.copy2(src, dst)
            elif img.has_data or img.size[0]:
                write_png(dst, pixels(img), img.size[0], img.size[1])
            else:
                continue
            moved.append((img, img.filepath))
            rel[img] = f"Textures/{part}/{fname}"
            img.filepath = dst
        fp = os.path.join(folder, f"{name}.fbx")
        ec.select()
        with ec:
            bpy.ops.export_scene.fbx(**op_kwargs(
                bpy.ops.export_scene.fbx, filepath=fp, use_selection=True, object_types={"MESH"},
                use_mesh_modifiers=True, path_mode="RELATIVE", embed_textures=False, bake_anim=False,
                add_leaf_bones=False))
    finally:
        for img, p in moved:
            img.filepath = p
    usage = {}
    for src_obj, dup in ec.pairs:
        for m in dup.data.materials:
            if m is None:
                continue
            if m.name not in usage:
                usage[m.name] = {"objects": [], **material_channels(m, rel, tex_root)}
            usage[m.name]["objects"].append(src_obj.name)
    usage["__slots__"] = {src_obj.name: [m.name if m else None for m in dup.data.materials] for src_obj, dup in ec.pairs}
    usage["__faces__"] = {src_obj.name: face_runs(dup.data) for src_obj, dup in ec.pairs}
    return fp, usage


def _tex_feeding(sock):
    """Image node feeding a socket directly or through a Normal Map node."""
    src = follow(sock)
    if src is None:
        return None
    n = src.node
    if n.bl_idname == "ShaderNodeNormalMap":
        src = follow(n.inputs["Color"])
        n = src.node if src is not None else None
    return n if n is not None and n.bl_idname == "ShaderNodeTexImage" and n.image else None


def _srgb255(rgb):
    return tuple(int(round(float(v) * 255)) for v in linear_to_srgb(np.clip(np.asarray(rgb[:3], float), 0, 1)))


def material_channels(m, rel, tex_root):
    """{'ch': {channel: ('map', 'Textures/..') | ('value', v)}, 'alpha': bool, 'glass': (weight, ior)|None}.
    Writes <Part>_Opacity.png next to the base colour map when the material uses its alpha (V-Ray's Opacity slot
    and Redshift's Opacity both want a separate black/white map)."""
    out = {"ch": {}, "num": {}, "alpha": False, "glass": None}

    def col(rgb):  # flat colour for scripts: linear (render space) and sRGB 0-255
        lin = [round(float(x), 5) for x in rgb[:3]]
        return {"color": {"linear": lin, "srgb255": list(_srgb255(rgb))}}
    p = find_principled(m) if m.node_tree else None
    if p is None:
        return out
    spec = (("BaseColor", "Base Color"), ("Metallic", "Metallic"), ("Roughness", "Roughness"),
            ("Normal", "Normal"), ("Emission", "Emission Color"))
    for ch, inp in spec:
        n = _tex_feeding(p.inputs[inp])
        if n is not None and n.image in rel:
            out["ch"][ch] = ("map", rel[n.image])
        elif ch == "BaseColor":
            out["ch"][ch] = ("value", "RGB %d, %d, %d" % _srgb255(p.inputs[inp].default_value))
            out["num"][ch] = col(p.inputs[inp].default_value)
        elif ch in ("Metallic", "Roughness"):
            out["ch"][ch] = ("value", f"{p.inputs[inp].default_value:.2f}")
            out["num"][ch] = {"value": round(float(p.inputs[inp].default_value), 4)}
        elif ch == "Emission" and p.inputs["Emission Strength"].default_value > 0 and \
                max(p.inputs[inp].default_value[:3]) > 1e-4:
            out["ch"][ch] = ("value", "RGB %d, %d, %d" % _srgb255(p.inputs[inp].default_value))
            out["num"][ch] = col(p.inputs[inp].default_value)
    an = _tex_feeding(p.inputs["Alpha"])
    if an is not None and an.image in rel:
        out["alpha"] = True
        img = an.image
        base_rel = rel[img]
        op_rel = base_rel.rsplit("_", 1)[0] + "_Opacity.png" if "_" in os.path.basename(base_rel) else \
            base_rel.rsplit(".", 1)[0] + "_Opacity.png"
        op_abs = os.path.join(os.path.dirname(tex_root), *op_rel.split("/"))
        if not os.path.isfile(op_abs) and img.size[0]:
            px = pixels(img)
            write_png(op_abs, np.repeat(px[:, 3:4], 3, axis=1), img.size[0], img.size[1])
        out["ch"]["Opacity"] = ("map", op_rel)
    elif p.inputs["Alpha"].default_value < 0.999:
        out["alpha"] = True
        out["ch"]["Opacity"] = ("value", f"{p.inputs['Alpha'].default_value:.2f}")
        out["num"]["Opacity"] = {"value": round(float(p.inputs["Alpha"].default_value), 4)}
    tw = p.inputs.get("Transmission Weight")
    if tw is not None and tw.default_value > 0:
        out["glass"] = (tw.default_value, p.inputs["IOR"].default_value)
    return out


C4D_HEAD = """{name} - Cinema 4D package ({renderer})
{rule}
{name}.fbx            the model (File > Open, or File > Merge into a scene)
Textures/<Part>/      baked maps, one folder per part. Keep Textures/ next to the FBX:
                      the FBX finds the maps through relative paths.
"""

C4D_RENDERER = {
    "REDSHIFT": ("Redshift / C4D Standard", """
Setup (Redshift Standard Material, or C4D Standard/Physical)
  Base colour and normal usually connect on FBX import; check roughness and metalness and connect them
  by hand where needed, using the per-material list below.
  Colour space: BaseColor / Emission = sRGB. Roughness / Metallic / Normal / Opacity = Raw (linear).
  Normal maps are OpenGL style (+Y). If the relief looks inverted, flip Y (green).
""", {"BaseColor": "Base Color", "Roughness": "Reflection Roughness", "Metallic": "Metalness",
      "Normal": "Bump: tangent-space normal map", "Emission": "Emission Color", "Opacity": "Opacity"}),
    "VRAY": ("V-Ray", """
Setup (V-Ray for Cinema 4D - V-Ray Material)
  The FBX imports with Cinema 4D standard materials; V-Ray needs its own. For each material listed below:
   FASTEST: Extensions > User Scripts > Run Script... > pick "AutoBake_C4D_VRay.py" (in this folder),
   then pick autobake_materials.json. (Script Manager > Import + Execute fails with "Unknown script file".) It builds every V-Ray Material below and swaps them in (Ctrl+Z undoes).
   By hand:
   1. Create a V-Ray Material and drag it onto the objects listed under "used by" (replace the imported one).
   2. Reflection: set Color to white, enable "Use Roughness" (Glossiness then works as roughness),
      leave Fresnel Reflections on.
   3. Load each map with a bitmap texture into the slot named below. Colour space: BaseColor / Emission =
      sRGB; Roughness, Metallic, Normal and Opacity are data maps = linear (gamma 1.0 / Raw).
   4. Bump: put the Normal map in "Bump Map" and set "Bump Type" to "Normal Map in Tangent Space",
      Bump Amount 1.0. The maps are OpenGL style (+Y), which V-Ray uses by default; only if the relief
      looks inverted, load it through a VRayNormalMap texture with "Flip Green" enabled.
   5. Flat values (no map) are listed as numbers: type them in. Colours are given in sRGB 0-255.
   6. Glass materials: Refraction Color white, "Refraction IOR" as listed, "Trace Refractions" on.
""", {"BaseColor": "Diffuse > Color", "Roughness": "Reflection > Glossiness (Use Roughness ON)",
      "Metallic": "Reflection > Metalness", "Normal": "Bump > Bump Map (Normal Map in Tangent Space)",
      "Emission": "Self-Illumination > Color", "Opacity": "Opacity > Color (white = opaque)"}),
}


def write_c4d_guide(folder, name, usage, renderer="REDSHIFT"):
    usage = dict(usage)
    object_slots = usage.pop("__slots__", {})
    object_faces = usage.pop("__faces__", {})
    label, setup, slots = C4D_RENDERER.get(renderer, C4D_RENDERER["REDSHIFT"])
    lines = []
    for mat, e in sorted(usage.items()):
        uniq = sorted(set(e["objects"]))
        who = ", ".join(uniq[:6]) + (f" (+{len(uniq) - 6} more)" if len(uniq) > 6 else "")
        lines.append(f"  {mat}{'   [uses alpha]' if e['alpha'] else ''}")
        lines.append(f"    used by: {who}")
        for ch in ("BaseColor", "Roughness", "Metallic", "Normal", "Emission", "Opacity"):
            if ch in e["ch"]:
                kind, v = e["ch"][ch]
                lines.append(f"    {slots[ch]:<46} {v}" + ("" if kind == "map" else "   (flat value)"))
        if e["glass"]:
            w, ior = e["glass"]
            lines.append(f"    {'Glass / refraction':<46} weight {w:.2f}, IOR {ior:.2f}")
        if not e["ch"]:
            lines.append("    (not a Principled material - set up by hand)")
        lines.append("")
    manifest = {"format": "autobake-materials", "version": 1, "fbx": f"{name}.fbx", "normal_maps": "OpenGL (+Y)",
                 "materials": {mat: {"objects": sorted(set(e["objects"])),
                                     "channels": {ch: ({"map": v} if k == "map" else e["num"].get(ch, {"text": v}))
                                                  for ch, (k, v) in e["ch"].items()},
                                     "alpha": e["alpha"],
                                     "glass": ({"weight": round(e["glass"][0], 3), "ior": round(e["glass"][1], 3)}
                                               if e["glass"] else None)}
                               for mat, e in sorted(usage.items())},
                 # material slot order per object = the order C4D's FBX import creates its texture tags
                 "object_slots": object_slots,
                 # which material slot each face uses, run-length encoded, in FBX face order
                 "object_faces": object_faces}
    with open(os.path.join(folder, "autobake_materials.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=1)
    with open(os.path.join(folder, "README_C4D.txt"), "w", encoding="utf-8") as f:
        f.write(C4D_HEAD.format(name=name, renderer=label, rule="=" * (len(name) + len(label) + 25)))
        f.write(setup + "\nMaterials\n" + "\n".join(lines))


PLANAR_MAX_DEG = 2.0  # planar reduction: only faces this flat to each other are merged
PLANAR_TOL = 0.002  # ... and the shape may move at most 0.2% of the part's size
LEVEL_MIN_FILL = 0.5  # a coarser subdivision level is used as is only if it fills half the triangle budget
GEO_MIN_GAIN = 0.9  # a triangle cut must shrink the file by 10%+, or it's undone (textures dominate the size)


PNG_SIG = bytes([137, 80, 78, 71, 13, 10, 26, 10])


def _png_solid(w, h, rgba):
    """A w x h single-colour PNG (8-bit RGB or RGBA), a few KB however large."""
    import zlib, struct
    ch = 4 if rgba[3] < 255 else 3
    row = b"\x00" + bytes(rgba[:ch]) * w
    raw = zlib.compress(row * h, 9)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6 if ch == 4 else 2, 0, 0, 0)
    return PNG_SIG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


def _glb_read(fp):
    """(json, list of bufferView bytes) of a .glb, or None."""
    import struct
    with open(fp, "rb") as f:
        data = f.read()
    if data[:4] != b"glTF":
        return None
    jlen = struct.unpack_from("<I", data, 12)[0]
    gl = json.loads(data[20:20 + jlen])
    off = 20 + jlen
    blen = struct.unpack_from("<I", data, off)[0]
    bin_ = data[off + 8:off + 8 + blen]
    views = [bin_[v.get("byteOffset", 0):v.get("byteOffset", 0) + v["byteLength"]] for v in gl.get("bufferViews", [])]
    return gl, views


def _glb_write(fp, gl, views):
    """Write a .glb from json + bufferView bytes (offsets rebuilt, 4-byte aligned). Returns the file size."""
    import struct
    out = bytearray()
    for v, chunk in zip(gl.get("bufferViews", []), views):
        while len(out) % 4:
            out.append(0)
        v["byteOffset"], v["byteLength"] = len(out), len(chunk)
        out += chunk
    while len(out) % 4:
        out.append(0)
    if gl.get("buffers"):
        gl["buffers"][0]["byteLength"] = len(out)
    js = json.dumps(gl, separators=(",", ":")).encode()
    js += b" " * (-len(js) % 4)
    body = struct.pack("<I", len(js)) + b"JSON" + js + struct.pack("<I", len(out)) + b"BIN" + bytes([0]) + bytes(out)
    blob = b"glTF" + struct.pack("<II", 2, 12 + len(body)) + body
    with open(fp, "wb") as f:
        f.write(blob)
    return len(blob)


def _normal_images(gl):
    return {gl["textures"][m["normalTexture"]["index"]]["source"] for m in gl.get("materials", [])
            if "normalTexture" in m and m["normalTexture"].get("index") is not None}


def _decode(raw):
    """Pixels (h, w, 3 float) of an encoded image, via Blender's loader."""
    import tempfile
    fd, path = tempfile.mkstemp(suffix=".png" if raw[:4] == PNG_SIG[:4] else ".jpg")
    os.close(fd)
    img = None
    try:
        with open(path, "wb") as f:
            f.write(raw)
        img = bpy.data.images.load(path)
        img.colorspace_settings.name = "Non-Color"
        w, h = img.size
        px = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(px)
        return px.reshape(h, w, 4)[:, :, :3]
    finally:
        if img is not None:
            bpy.data.images.remove(img)
        os.remove(path)


def _jpeg_blockiness(raw):
    """How much stronger pixel steps are on JPEG block edges (8 px; 16 px for half-resolution colour) than inside
    the blocks, worst of brightness and the two colour differences (1.0 = no blocks). Normal maps keep their
    direction in the colour channels, which JPEG stores at half resolution - brightness alone misses that."""
    p = _decode(raw)
    if p.shape[0] < 32 or p.shape[1] < 32:
        return 1.0
    worst = 1.0
    for c in (p.mean(2), p[:, :, 0] - p[:, :, 1], p[:, :, 2] - p[:, :, 1]):
        dx = np.abs(np.diff(c, axis=1))
        col = np.arange(dx.shape[1])
        for n in (8, 16):
            edge = (col % n) == n - 1
            worst = max(worst, float(dx[:, edge].mean() / max(float(dx[:, ~edge].mean()), 1e-7)))
    return worst


def _jpeg_encode(raw, quality, subsampling):
    """Re-encode an image as JPEG with the given colour subsampling ("4:4:4" = full-resolution colour; Blender's own
    JPEG writer always uses "4:2:0", which can turn normal-map detail into blocks). Uses OpenImageIO (bundled with
    Blender 4.1+); returns None when it isn't available."""
    try:
        import OpenImageIO as oiio
    except ImportError:
        return None
    import tempfile
    d = tempfile.mkdtemp(prefix="ab_444_")
    try:
        src = os.path.join(d, "in.png" if raw[:4] == PNG_SIG[:4] else "in.jpg")
        with open(src, "wb") as f:
            f.write(raw)
        buf = oiio.ImageBuf(src)
        if buf.spec().nchannels > 3:
            buf = oiio.ImageBufAlgo.channels(buf, (0, 1, 2))
        spec = oiio.ImageSpec(buf.spec())
        spec.set_format(oiio.UINT8)
        spec.attribute("Compression", f"jpeg:{quality}")
        spec.attribute("jpeg:subsampling", subsampling)
        dst = os.path.join(d, "out.jpg")
        out = oiio.ImageOutput.create(dst)
        if out is None or not out.open(dst, spec):
            return None
        out.write_image(buf.get_pixels(oiio.UINT8))
        out.close()
        with open(dst, "rb") as f:
            return f.read()
    except Exception:
        return None
    finally:
        shutil.rmtree(d, ignore_errors=True)


BLOCKY = 1.5  # block-edge ratio above which a normal map gets the high-quality version (a visibly blocky
#               brushed logo plate measured 2.4; noisy or near-flat maps sit at 1.1-1.6 and look fine)
BLOCKY_GAIN = 0.75  # ...and only when the high-quality version is clearly less blocky


def splice_normal_maps(fp, donor):
    """Replace the normal-map images of GLB `fp` that came out blocky with the exact pixels from `donor` (the same
    export, lossless), re-encoded at JPEG q98 - with full-resolution colour (4:4:4) or the usual half-resolution
    colour, whichever comes out less blocky (4:4:4 fixes brushed / patterned maps; near-flat maps are cleaner and
    smaller at 4:2:0). Smooth normal maps hold very gentle gradients that polished metal shows clearly; colour /
    roughness maps and noisy normal maps look fine at much lower quality, so they keep the small version.
    Returns the number of images swapped."""
    a, b = _glb_read(fp), _glb_read(donor)
    if a is None or b is None:
        return 0
    (gl, views), (gl2, views2) = a, b
    ims, ims2 = gl.get("images", []), gl2.get("images", [])
    n = 0
    for i in _normal_images(gl):
        if not (i < len(ims) and i < len(ims2) and ims[i].get("name") == ims2[i].get("name")
                and "bufferView" in ims[i] and "bufferView" in ims2[i] and ims[i].get("mimeType") == "image/jpeg"):
            continue
        cur = _jpeg_blockiness(views[ims[i]["bufferView"]])
        if cur <= BLOCKY:
            continue
        hq = views2[ims2[i]["bufferView"]]
        cands = [e for e in (_jpeg_encode(hq, NORMAL_JPEG_Q, sub) for sub in ("4:2:0", "4:4:4")) if e is not None]
        if cands:
            scored = sorted(((len(e), _jpeg_blockiness(e), e) for e in cands), key=lambda c: c[0])
            best = min(c[1] for c in scored)
            if best > cur * BLOCKY_GAIN:
                continue  # re-encoding gains nothing visible - keep the small version
            hq = next(c[2] for c in scored if c[1] <= best * 1.1)  # smallest of the cleanest
            mime = "image/jpeg"
        else:  # no OpenImageIO: the lossless image as is
            mime = ims2[i].get("mimeType", "image/png")
        views[ims[i]["bufferView"]] = hq
        ims[i]["mimeType"] = mime
        n += 1
    if n:
        _glb_write(fp, gl, views)
    return n


NORMAL_JPEG_Q = 98  # brushed logo plate normal map: block edges 1.3x at 4:4:4 vs 2.4x with Blender's own JPEG (which
#                     always halves colour resolution - still 1.7x at q100); below q98 blocks return either way


def export_gltf_glb(fp, quality, jpeg, draco, **extra):
    """Write the selection as GLB. Blocky normal maps are re-encoded at NORMAL_JPEG_Q with full colour resolution
    (from a lossless twin export), single-colour maps become tiny PNGs."""
    kw = dict(filepath=fp, export_format="GLB", use_selection=True, export_apply=True,
              export_image_format="JPEG" if jpeg else "AUTO", export_jpeg_quality=quality,
              export_image_quality=quality, export_draco_mesh_compression_enable=draco, export_animations=False,
              use_active_scene=True)
    kw.update(extra)
    bpy.ops.export_scene.gltf(**op_kwargs(bpy.ops.export_scene.gltf, **kw))
    if jpeg:
        hi = fp[:-4] + "__ab_hq.glb"
        try:
            kw.update(filepath=hi, export_image_format="AUTO", export_draco_mesh_compression_enable=False)
            bpy.ops.export_scene.gltf(**op_kwargs(bpy.ops.export_scene.gltf, **kw))
            splice_normal_maps(fp, hi)
        finally:
            if os.path.exists(hi):
                os.remove(hi)
    shrink_flat_images(fp)


def shrink_flat_images(fp):
    """In a written GLB, re-encode every single-colour texture (plain materials baked to flat maps) as a tiny lossless
    PNG of the same size: a flat 2K JPEG still costs ~70 KB, the PNG a few KB, and the saved space lets the size cap
    keep a higher JPEG quality for the textures with real detail. Returns the bytes saved."""
    import tempfile
    r = _glb_read(fp)
    if r is None:
        return 0
    gl, views = r
    before = os.path.getsize(fp)
    new = {}
    tmpdir = tempfile.mkdtemp(prefix="ab_glb_")
    try:
        for i, im in enumerate(gl.get("images", [])):
            if "bufferView" not in im or im.get("mimeType") not in ("image/jpeg", "image/png"):
                continue
            raw = views[im["bufferView"]]
            if len(raw) < 16384:
                continue  # already tiny
            path = os.path.join(tmpdir, f"{i}.{'jpg' if im['mimeType'] == 'image/jpeg' else 'png'}")
            with open(path, "wb") as f:
                f.write(raw)
            img = bpy.data.images.load(path)
            try:
                img.colorspace_settings.name = "Non-Color"  # raw stored values
                w, h = img.size
                if w * h == 0:
                    continue
                px = np.empty(w * h * 4, np.float32)
                img.pixels.foreach_get(px)
                px = px.reshape(-1, 4)
                if float((px.max(0) - px.min(0)).max()) > 3.0 / 255.0:
                    continue  # real texture detail
                rgba = tuple(int(round(c * 255)) for c in px.mean(0))
                new[i] = _png_solid(w, h, rgba)
            finally:
                bpy.data.images.remove(img)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if not new:
        return 0
    for i, png in new.items():
        views[gl["images"][i]["bufferView"]] = png
        gl["images"][i]["mimeType"] = "image/png"
    return before - _glb_write(fp, gl, views)


def export_glb(context, s, ec, folder, name, log):
    """Optimized GLB. With auto-fit, retries with smaller textures, then fewer triangles, until under target."""
    if s.glb_profile == "AMAZON":
        return export_glb_amazon(context, s, ec, folder, name, log)
    fp = os.path.join(folder, f"{name}.glb")
    target = s.glb_target_mb * 1024 * 1024
    ratio = min(1.0, s.glb_tri_budget / ec.tris) if s.glb_tri_budget and ec.tris else 1.0
    imgs = mesh_images(ec.meshes())
    biggest = max((max(i.size) for i in imgs), default=0)
    cap = int(s.glb_tex_size) or biggest
    size, geo_prev, last_pass = 0, None, False
    dmats, dimgs = [], []
    for attempt in range(8):
        tris = ec.set_ratio(ratio)
        bake_low_detail(context, ec, int(cap or biggest or 2048), s.margin, log, dmats, dimgs)
        swaps, scaled = [], []
        try:
            for img in mesh_images(ec.meshes()):
                if cap and max(img.size) > cap:
                    k = cap / max(img.size)
                    sc = img.copy()
                    sc.name = img.name + "__ab_small"
                    sc.scale(max(1, round(img.size[0] * k)), max(1, round(img.size[1] * k)))
                    scaled.append(sc)
                    for me in ec.meshes():
                        for m in me.materials:
                            for n in (m.node_tree.nodes if m and m.node_tree else []):
                                if n.bl_idname == "ShaderNodeTexImage" and n.image == img:
                                    n.image = sc
                                    swaps.append((n, img))
            ec.select()
            with ec:
                export_gltf_glb(fp, s.jpeg_quality, s.glb_jpeg, s.glb_draco)
        finally:
            for n, img in swaps:
                n.image = img
            for sc in scaled:
                bpy.data.images.remove(sc)
        size = os.path.getsize(fp)
        log.append(f"GLB try {attempt + 1}: {size / 1048576:.1f} MB, {tris:,} triangles, "
                   f"textures <= {cap or 'original'} px")
        if not s.glb_auto_fit or size <= target or last_pass:
            break
        if geo_prev is not None and size > geo_prev[0] * GEO_MIN_GAIN:
            log.append(f"GLB: fewer triangles barely shrank the file - keeping the detail of try {attempt}")
            ratio, geo_prev, last_pass = geo_prev[1], None, True
            continue
        geo_prev = None
        if cap > 512:
            cap //= 2
        elif ratio > 0.06:
            geo_prev = (size, ratio)
            ratio *= 0.5
        else:
            log.append(f"GLB still over {s.glb_target_mb:g} MB at minimum settings")
            break
    ec.detail.clear()
    for m in dmats:
        bpy.data.materials.remove(m)
    for img in dimgs:
        bpy.data.images.remove(img)
    return fp, size


AMAZON_EXTENSIONS = {"KHR_materials_sheen", "KHR_materials_transmission", "KHR_materials_clearcoat",
                     "KHR_materials_ior", "KHR_materials_volume", "KHR_draco_mesh_compression", "KHR_interactivity"}
AMAZON_SOURCE = ("Rules: Amazon 'General 3D guidelines' (Dec 2026): "
                 "GLB/glTF, <= 200K triangles, square power-of-two 2K-4K PNG/JPG textures, PBR metal-rough with "
                 "BaseColor/Metallic/Roughness maps, UVs in 0-1, no double-sided, no animation/cameras/lights, "
                 "listed extensions only, floor/wall/ceiling alignment, +Y up, front +Z, real-world scale.")


def linear_to_srgb(c):
    c = np.asarray(c, np.float64)
    return np.where(c <= 0.0031308, c * 12.92, 1.055 * np.power(np.clip(c, 0, None), 1 / 2.4) - 0.055)


def flat_image(name, size, rgb, srgb):
    img = bpy.data.images.new(name, size, size, alpha=False, float_buffer=False)
    img.colorspace_settings.name = "sRGB" if srgb else "Non-Color"
    v = linear_to_srgb(rgb) if srgb else np.asarray(rgb, np.float64)
    px = np.empty((size * size, 4), np.float32)
    px[:, :3] = v[:3]
    px[:, 3] = 1.0
    img.pixels.foreach_set(px.ravel())
    img.pack()
    return img


def find_principled(mat):
    out = output_node(mat)
    src = follow(out.inputs["Surface"]) if out else None
    return src.node if src is not None and src.node.bl_idname == PRINCIPLED else None


def amazon_materials(ec, size, log):
    """Temporary export-only material copies: single-sided, every Base Color / Metallic / Roughness is a
    texture (flat values become flat textures), every texture square at `size`. Returns datablocks to free."""
    mats, imgs, mapping, scaled = [], [], {}, {}
    default = None
    for me in ec.base:  # parts with no / empty material slots still need full PBR textures on Amazon
        if not me.materials or any(m is None for m in me.materials):
            if default is None:
                default = bpy.data.materials.new("AutoBake Default")
                if default.node_tree is None:
                    default.use_nodes = True
                mats.append(default)
                log.append("Amazon: parts without a material got a plain grey 'AutoBake Default' material")
            if not me.materials:
                me.materials.append(default)
            for i, m in enumerate(me.materials):
                if m is None:
                    me.materials[i] = default
    for me in ec.base:
        for m in me.materials:
            if m is None or m in mapping:
                continue
            c = m.copy()
            mats.append(c)
            mapping[m] = c
            c.use_backface_culling = True
            p = find_principled(c)
            if p is None:
                log.append(f"Amazon: material '{m.name}' is not a Principled BSDF; bake it first")
                continue
            nt = c.node_tree
            for inp, dv in (("Specular IOR Level", 0.5), ("Specular Tint", (1.0, 1.0, 1.0, 1.0))):
                sock = p.inputs.get(inp)  # glTF default -> no KHR_materials_specular (not on Amazon's list)
                if sock is not None:
                    for l in list(sock.links):
                        nt.links.remove(l)
                    sock.default_value = dv
            for inp, srgb in (("Base Color", True), ("Metallic", False), ("Roughness", False)):
                sock = p.inputs[inp]
                if follow(sock) is None:
                    v = sock.default_value
                    rgb = tuple(v)[:3] if sock.type == "RGBA" else (float(v),) * 3
                    img = flat_image(f"{c.name}_{inp.replace(' ', '')}", size, rgb, srgb)
                    imgs.append(img)
                    tn = nt.nodes.new("ShaderNodeTexImage")
                    tn.image = img
                    nt.links.new(tn.outputs["Color"], sock)
            for n in nt.nodes:
                if n.bl_idname == "ShaderNodeTexImage" and n.image and tuple(n.image.size) != (size, size):
                    src = n.image
                    if src not in scaled:
                        sc = src.copy()
                        sc.name = src.name + f"__ab_{size}"
                        sc.scale(size, size)
                        scaled[src] = sc
                        imgs.append(sc)
                    n.image = scaled[src]
    ec.use_materials(mapping)
    return mats, imgs, mapping


def place_on_floor(ec, mode="FLOOR"):
    """Move the export copies to Amazon's alignment (Blender Z-up; glTF Y = Blender Z, glTF Z = -Blender Y).
    FLOOR: base on Z=0, centred X/Y.  CEILING: top on Z=0.  WALL: back at Y=0 with the model towards -Y
    (glTF +Z), centred on X and Z. Returns the size (x, y, z) in metres."""
    from mathutils import Matrix, Vector
    lo, hi = np.full(3, np.inf), np.full(3, -np.inf)
    for _, d in ec.pairs:
        me = d.data
        if not me.vertices:
            continue
        co = np.empty(len(me.vertices) * 3, np.float64)
        me.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3)
        mw = np.array(d.matrix_world)
        w = co @ mw[:3, :3].T + mw[:3, 3]
        lo, hi = np.minimum(lo, w.min(0)), np.maximum(hi, w.max(0))
    if not np.isfinite(lo).all():
        return None
    cx, cy, cz = (lo + hi) / 2
    off = {"FLOOR": Vector((-cx, -cy, -lo[2])), "CEILING": Vector((-cx, -cy, -hi[2])),
           "WALL": Vector((-cx, -hi[1], -cz))}[mode]
    for _, d in ec.pairs:
        d.matrix_world = Matrix.Translation(off) @ d.matrix_world
    return tuple(float(x) for x in hi - lo)


def read_glb(fp):
    import struct
    d = open(fp, "rb").read()
    off, js, bin_ = 12, {}, b""
    while off + 8 <= len(d):
        clen, ctype = struct.unpack("<II", d[off:off + 8])
        chunk = d[off + 8:off + 8 + clen]
        if ctype == 0x4E4F534A:
            js = json.loads(chunk)
        elif ctype == 0x004E4942:
            bin_ = chunk
        off += 8 + clen
    return js, bin_


def image_dims(data):
    import struct
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return struct.unpack(">II", data[16:24])
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            mk = data[i + 1]
            if mk in (0xD8, 0x01) or 0xD0 <= mk <= 0xD7:
                i += 2
                continue
            seg = struct.unpack(">H", data[i + 2:i + 4])[0]
            if 0xC0 <= mk <= 0xCF and mk not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return w, h
            i += 2 + seg
    return None


def check_amazon(fp, tri_limit, floor_dims, align="FLOOR"):
    """Re-read the exported GLB and check it against Amazon's 3D model rules. -> [(PASS|FAIL|WARN|INFO, text)]"""
    js, bin_ = read_glb(fp)
    res = []
    ok = lambda c, txt_ok, txt_bad, bad="FAIL": res.append(("PASS", txt_ok) if c else (bad, txt_bad))
    ext = set(js.get("extensionsUsed", []))
    ok(ext <= AMAZON_EXTENSIONS, f"glTF extensions allowed ({', '.join(sorted(ext)) or 'none'})",
       f"extensions Amazon doesn't list: {', '.join(sorted(ext - AMAZON_EXTENSIONS))}")
    ok(not js.get("animations") and not js.get("cameras") and "KHR_lights_punctual" not in ext,
       "no animations / cameras / lights", "file contains animations, cameras or lights")
    acc, meshes = js.get("accessors", []), js.get("meshes", [])
    tris = 0
    for node in js.get("nodes", []):
        if "mesh" not in node:
            continue
        for prim in meshes[node["mesh"]].get("primitives", []):
            if prim.get("mode", 4) != 4:
                continue
            a = prim.get("indices", prim.get("attributes", {}).get("POSITION"))
            tris += acc[a]["count"] // 3 if a is not None else 0
    ok(tris <= tri_limit, f"{tris:,} triangles (limit {tri_limit:,})", f"{tris:,} triangles > {tri_limit:,}")
    bad_img = []
    for im in js.get("images", []):
        nm = im.get("name", "?")
        if im.get("uri", "").startswith("data:"):
            bad_img.append(f"{nm}: embedded as data URI")
            continue
        if im.get("mimeType") not in ("image/png", "image/jpeg"):
            bad_img.append(f"{nm}: {im.get('mimeType')} (PNG/JPG only)")
        bv = js["bufferViews"][im["bufferView"]] if "bufferView" in im else None
        dims = image_dims(bin_[bv.get("byteOffset", 0):bv.get("byteOffset", 0) + bv["byteLength"]]) if bv else None
        if dims is None:
            bad_img.append(f"{nm}: size unreadable")
        else:
            w, h = dims
            if w != h or w & (w - 1) or not 2048 <= w <= 4096:
                bad_img.append(f"{nm}: {w}x{h} (needs square 2048-4096, power of two)")
    ok(not bad_img, f"{len(js.get('images', []))} textures: square, power of two, 2K-4K, PNG/JPG",
       "; ".join(bad_img))
    miss, dbl = [], []
    no_mat = sum(1 for mesh in js.get("meshes", []) for pr in mesh.get("primitives", []) if "material" not in pr)
    if no_mat:
        miss.append(f"{no_mat} mesh part(s) with no material")
    if not js.get("images"):
        miss.append("file has no textures at all")
    for m in js.get("materials", []):
        pbr = m.get("pbrMetallicRoughness", {})
        if "baseColorTexture" not in pbr or "metallicRoughnessTexture" not in pbr:
            miss.append(m.get("name", "?"))
        if m.get("doubleSided"):
            dbl.append(m.get("name", "?"))
    ok(not miss, "every material has BaseColor + Metallic/Roughness textures",
       f"missing BaseColor or Metallic/Roughness texture: {', '.join(miss)}")
    ok(not dbl, "materials single-sided", f"double-sided materials: {', '.join(dbl)}", bad="WARN")
    where = {"FLOOR": "resting on the floor (Y = 0), centred at the base",
             "WALL": "back side on Z = 0, centred (wall)", "CEILING": "hanging below Y = 0, centred (ceiling)"}
    if floor_dims:
        res.append(("PASS", f"{where.get(align, align)}; size "
                    + " x ".join(f"{v * 100:.2f}" for v in floor_dims) + " cm (W x D x H) - must match the real "
                    "assembled product"))
    else:
        res.append(("WARN", "alignment 'Keep as is' - Amazon expects floor / wall / ceiling alignment at 0,0,0"))
    res.append(("INFO", "front of the product must face Blender's Front view (-Y); it becomes +Z in the GLB"))
    us = bpy.context.scene.unit_settings
    if abs(us.scale_length - 1.0) > 1e-6:
        res.append(("WARN", f"scene Unit Scale is {us.scale_length:g}; check the real size in a viewer"))
    mb = os.path.getsize(fp) / 1048576
    res.append(("INFO", f"file size {mb:.1f} MB (Amazon's page states no limit; some guides cite 5 MB)"))
    res.append(("INFO", "also run the Khronos glTF-Validator (github.khronos.org/glTF-Validator) - Amazon "
                        "requires zero errors"))
    return res


def _bake_target(mat, img):
    """Add an active image node (bake target) to a material; returns the node (remove it afterwards)."""
    nt = mat.node_tree
    t = nt.nodes.new("ShaderNodeTexImage")
    t.image = img
    for n in nt.nodes:
        n.select = False
    t.select = True
    nt.nodes.active = t
    return t


def _bake_one(context, ob, space, margin):
    sc = context.scene
    for o in sc.objects:
        o.select_set(False)
    ob.select_set(True)
    context.view_layer.objects.active = ob
    bpy.ops.object.bake(type="NORMAL", normal_space=space, normal_r="POS_X", normal_g="POS_Y", normal_b="POS_Z",
                        use_selected_to_active=False, margin=margin, margin_type="EXTEND", use_clear=True,
                        target="IMAGE_TEXTURES")


def bake_low_detail(context, ec, size, margin, log, mats, imgs):
    """High-to-low: give every reduced GLB mesh a normal map made FROM its full-detail mesh, so the lighter mesh
    shades like the original (round magnet domes, soft rims, brushed detail, no facets).
    No ray casting (rays hit the wrong layer on stacked parts like a clear coat over a magnet): full and reduced
    mesh share one bake-UV layout, so 1) the full mesh's shading normal (its normal maps included) is baked per
    texel in object space, 2) the reduced mesh shades with exactly that normal and bakes it into its own tangent
    space. Only meshes with an AutoBake UV that had to be decimated qualify: planar / subdivision-level reductions
    keep the true shape, and on them a full-surface 8-bit JPEG normal map only adds blocky noise to smooth metal
    (seen in web viewers) and replaces the material's own normal map. New materials / images are appended to mats / imgs."""
    sc = context.scene
    todo = {}
    for (o, d), b in zip(ec.pairs, ec.pair_base):
        base = bpy.data.meshes.get(b)
        if (d.data is not base and base is not None and d.data.name in ec.collapsed  # planar / level: true shape
                and BAKE_UV in d.data.uv_layers and BAKE_UV in base.uv_layers):
            todo[d.data] = base
    if not todo:
        return 0
    sc.render.engine = "CYCLES"
    sc.cycles.samples = 4
    if hasattr(sc.cycles, "use_adaptive_sampling"):
        sc.cycles.use_adaptive_sampling = False
    done = 0
    for low, base in todo.items():
        key = (low.name, size, tuple(m.name if m else "" for m in base.materials))
        if key not in ec.detail:
            label = ec.src[base.name].name
            hi_img = bpy.data.images.new(f"__ab_hiN_{label}", size, size, alpha=False, float_buffer=True)
            hi_img.colorspace_settings.name = "Non-Color"
            img = bpy.data.images.new(f"{label}_DetailNormal", size, size, alpha=False)
            img.colorspace_settings.name = "Non-Color"
            imgs.append(img)
            hi_o = bpy.data.objects.new("__ab_hi", base)
            lo_o = bpy.data.objects.new("__ab_lo", low)
            sc.collection.objects.link(hi_o)
            sc.collection.objects.link(lo_o)
            temp, copies, wire = [], [], []
            try:
                # 1) full detail -> object-space normals, per texel of the shared bake UV
                for m in {m for m in base.materials if m is not None}:
                    temp.append((m, _bake_target(m, hi_img)))
                _bake_one(context, hi_o, "OBJECT", margin)
                for m, t in temp:
                    m.node_tree.nodes.remove(t)
                temp = []
                # 2) reduced mesh shades with exactly that normal -> bake it in its own tangent space
                for m in base.materials:
                    c = m.copy() if m is not None else None
                    copies.append(c)
                    if c is None:
                        continue
                    mats.append(c)
                    nt, p = c.node_tree, find_principled(c)
                    if p is not None:
                        for l in list(p.inputs["Normal"].links):
                            nt.links.remove(l)
                        uv = nt.nodes.new("ShaderNodeUVMap")
                        uv.uv_map = BAKE_UV
                        hn = nt.nodes.new("ShaderNodeTexImage")
                        hn.image, hn.interpolation = hi_img, "Linear"
                        nt.links.new(uv.outputs[0], hn.inputs["Vector"])
                        ma = nt.nodes.new("ShaderNodeVectorMath")
                        ma.operation = "MULTIPLY_ADD"
                        ma.inputs[1].default_value = (2.0, 2.0, 2.0)
                        ma.inputs[2].default_value = (-1.0, -1.0, -1.0)
                        nt.links.new(hn.outputs["Color"], ma.inputs[0])
                        # bake objects sit at the origin, so object space == world space. (A Vector Transform
                        # node here gives wrong results while baking - measured, don't add one.)
                        nt.links.new(ma.outputs[0], p.inputs["Normal"])
                        wire.append((c, p, (uv, hn, ma)))
                    _bake_target(c, img)
                for i, c in enumerate(copies):
                    if i < len(low.materials):
                        low.materials[i] = c
                _bake_one(context, lo_o, "TANGENT", margin)
                img.pack()
                for c, p, nodes in wire:  # final wiring: the baked tangent-space map
                    nt = c.node_tree
                    for n in nodes[1:]:
                        nt.nodes.remove(n)
                    t = nt.nodes.active
                    nt.links.new(nodes[0].outputs[0], t.inputs["Vector"])
                    nm = nt.nodes.new("ShaderNodeNormalMap")
                    nm.uv_map = BAKE_UV
                    nt.links.new(t.outputs["Color"], nm.inputs["Color"])
                    nt.links.new(nm.outputs[0], p.inputs["Normal"])
                ec.detail[key] = copies
                done += 1
            except RuntimeError as e:
                log.append(f"GLB: detail bake skipped for {label} ({e})")
                ec.detail[key] = list(base.materials)
            finally:
                for m, t in temp:
                    m.node_tree.nodes.remove(t)
                bpy.data.objects.remove(hi_o)
                bpy.data.objects.remove(lo_o)
                bpy.data.images.remove(hi_img)
        for i, c in enumerate(ec.detail[key]):
            if i < len(low.materials):
                low.materials[i] = c
    return done


def amazon_prepare_meshes(ec, mapping, s):
    """Export copies only: remove degenerate faces / loose geometry (Amazon: no invalid triangles, edges,
    vertices); squeeze UVs of flat-textured faces into 0-1 (Amazon: UVs inside one 0-1 atlas). Also applied to
    every reduced mesh made later (ec.clean)."""
    flat = {c for o, c in mapping.items()
            if not any(n.bl_idname == "ShaderNodeTexImage" for n in (o.node_tree.nodes if o.node_tree else []))}
    count = [0, 0]

    def clean(me):
        bm = bmesh.new()
        bm.from_mesh(me)
        nf = len(bm.faces)
        bmesh.ops.dissolve_degenerate(bm, dist=1e-7, edges=bm.edges[:])
        le = [e for e in bm.edges if not e.link_faces]
        lv = [v for v in bm.verts if not v.link_edges]
        count[1] += len(lv) + len(le)
        if le:
            bmesh.ops.delete(bm, geom=le, context="EDGES")
        lv = [v for v in bm.verts if not v.link_edges]
        if lv:
            bmesh.ops.delete(bm, geom=lv, context="VERTS")
        count[0] += max(0, nf - len(bm.faces))
        uvl = bm.loops.layers.uv.active
        if uvl is not None and flat:
            flat_idx = {i for i, m in enumerate(me.materials) if m in flat}
            for f in bm.faces:
                if f.material_index in flat_idx:
                    for lp in f.loops:
                        u, v = lp[uvl].uv
                        lp[uvl].uv = (min(max(u, 0.0), 1.0), min(max(v, 0.0), 1.0))
        bm.to_mesh(me)
        bm.free()
        me.update()

    for me in ec.base:
        clean(me)
    degen, loose = count
    ec.clean = clean
    return [("PASS", "mesh cleaned: " + (f"{degen} degenerate faces / {loose} loose elements removed"
                                         if degen or loose else "no degenerate faces or loose geometry"))]


def uv_ranges(ec):
    out = {}
    for _, d in ec.pairs:
        me = d.data
        if me.name in out:
            continue
        lay = next((l for l in me.uv_layers if l.active_render), None)
        if lay is None or not len(me.loops):
            out[me.name] = None
            continue
        uv = np.empty(len(me.loops) * 2, np.float32)
        lay.data.foreach_get("uv", uv)
        out[me.name] = (float(uv.min()), float(uv.max()))
    return out


def uv_check(ranges):
    bad = [f"{n} ({lo:.2f}..{hi:.2f})" for n, r in ranges.items() if r for lo, hi in [r]
           if lo < -1e-4 or hi > 1 + 1e-4]
    none = [n for n, r in ranges.items() if r is None]
    res = [("PASS", "UVs inside 0-1") if not bad else
           ("FAIL", "UVs outside 0-1 on: " + ", ".join(bad) + " - bake these parts first")]
    if none:
        res.append(("FAIL", "no UV map on: " + ", ".join(none)))
    return res


def export_glb_amazon(context, s, ec, folder, name, log):
    """Amazon GLB. Triangles always fit the limit; with a size cap, retries: JPEG -> lower JPEG quality ->
    Draco -> 4K to 2K textures -> fewer triangles, until the file fits (textures never below Amazon's 2K)."""
    fp = os.path.join(folder, f"{name}.glb")
    limit, size = s.amazon_tris, int(s.amazon_tex)
    target = s.amazon_target_mb * 1048576 if s.amazon_size_cap else None
    jpeg, quality, draco = s.glb_jpeg, s.jpeg_quality, s.glb_draco
    mats, imgs, mapping, prepared, pre, dims = [], [], {}, None, None, None
    ratio, full, tris, ec_uvs = 1.0, 0, 0, {}
    geo_prev, last_pass = None, False  # (MB, ratio) before a triangle cut; final re-export after undoing one

    def release():
        ec.set_ratio(1.0)
        ec.detail.clear()
        ec.use_materials({c: o for o, c in mapping.items()})
        for m in mats:
            if m.name in bpy.data.materials:
                bpy.data.materials.remove(m)
        for img in imgs:
            if img.name in bpy.data.images:
                bpy.data.images.remove(img)

    try:
        ec.set_ratio(1.0)
        dims = place_on_floor(ec, s.amazon_align) if s.amazon_align != "NONE" else None
        for attempt in range(1, 21):
            if prepared != size:  # (re)build export materials at this texture size
                if prepared is not None:
                    release()
                mats, imgs, mapping = amazon_materials(ec, size, log if prepared is None else [])
                if pre is None:
                    pre = amazon_prepare_meshes(ec, mapping, s)
                    full = ec.total_tris()
                prepared = size
            r = ratio
            ec.set_ratio(r)
            tris = ec.total_tris()
            for _ in range(8):  # every copy together must fit the triangle limit
                if tris <= limit:
                    break
                r = max(0.01, r * limit * 0.97 / tris)
                ec.set_ratio(r)
                tris = ec.total_tris()
            ratio = r
            nd = bake_low_detail(context, ec, size, max(4, s.margin * size // 2048), [], mats, imgs)
            if nd and attempt == 1:
                log.append(f"GLB: full-detail surface baked into the normal map of {nd} reduced part(s)")
            ec_uvs = uv_ranges(ec)
            ec.select()
            with ec:
                export_gltf_glb(fp, quality, jpeg, draco, export_cameras=False, export_lights=False,
                                export_extras=False, export_yup=True)
            mb = os.path.getsize(fp) / 1048576
            log.append(f"Amazon try {attempt}: {mb:.1f} MB, {tris:,} triangles (of {full:,}), textures {size}px, "
                       + (f"JPEG q{quality}" + f" (smooth normal maps q{NORMAL_JPEG_Q})"
                          if jpeg else "PNG")
                       + (", Draco" if draco else ""))
            if target is None or mb * 1048576 <= target or last_pass:
                break
            if geo_prev is not None and mb > geo_prev[0] * GEO_MIN_GAIN:
                log.append(f"Amazon: fewer triangles saved only {geo_prev[0] - mb:.1f} MB (textures make up the "
                           f"file) - keeping the detail of try {attempt - 1}")
                ratio, geo_prev, last_pass = geo_prev[1], None, True
                continue
            geo_prev = None
            if not jpeg:
                jpeg = True
            elif quality > 60:  # small steps: stop at the best quality that fits
                quality = max(60, quality - 5)
            elif not draco:
                draco = True
            elif size > 2048:
                size = 2048
            elif ratio > 0.02:
                geo_prev = (mb, ratio)
                ratio *= 0.7
            else:
                log.append(f"Amazon: still over {s.amazon_target_mb:g} MB at the smallest Amazon-legal settings")
                break
    finally:
        release()
    report = (pre or []) + uv_check(ec_uvs) + check_amazon(fp, limit, dims, s.amazon_align)
    if target is not None:
        mb = os.path.getsize(fp) / 1048576
        report.append(("PASS" if mb * 1048576 <= target else "WARN",
                       f"file size {mb:.1f} MB (your cap {s.amazon_target_mb:g} MB)"))
    log += [f"Amazon check {st}: {txt}" for st, txt in report]
    return fp, os.path.getsize(fp)


GLB_README = """{name}.glb - web AR / 360 / marketplace model
Single file: mesh + PBR materials + textures embedded (glTF 2.0 binary).
Optimized by AutoBake. Profile "{profile}". Repeated parts are stored once.
{source}
Log:
"""


# ------------------------------------------------------------------------------------------------ operators / UI
WARN_WORDS = ("not baked", "view-dependent", "grey", "unsupported", "skipped", "still over", "check FAIL",
              "check WARN", "bake it first")


class _SceneState:
    """Remember render engine / samples / selection and restore them afterwards."""

    def __init__(self, context):
        self.c = context

    def __enter__(self):
        sc, vl = self.c.scene, self.c.view_layer
        if self.c.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        self.engine, self.samples = sc.render.engine, sc.cycles.samples
        self.adaptive = getattr(sc.cycles, "use_adaptive_sampling", None)
        self.active, self.selected = vl.objects.active, list(self.c.selected_objects)
        return self

    def __exit__(self, *exc):
        sc, vl = self.c.scene, self.c.view_layer
        sc.render.engine, sc.cycles.samples = self.engine, self.samples
        if self.adaptive is not None:
            sc.cycles.use_adaptive_sampling = self.adaptive
        for o in vl.objects:
            o.select_set(o in self.selected)
        vl.objects.active = self.active
        return False


def _folder(op, path):
    if path.startswith("//") and not bpy.data.filepath:
        op.report({"ERROR"}, "Save the .blend first, or choose an absolute folder")
        return None
    return bpy.path.abspath(path)


def _finish(op, log, msg):
    for line in log:
        print("AutoBake:", line)
    warn = [l for l in log if any(w in l for w in WARN_WORDS)]
    if warn:
        msg += f" ({len(warn)} warning(s): " + warn[0] + (" ..." if len(warn) > 1 else "") + ")"
    op.report({"WARNING"} if warn else {"INFO"}, msg)


_RUNNING = set()  # live job runners; the progress UI is drawn only while one exists


def job_running():
    return bool(_RUNNING)


def _redraw():
    """Repaint editors AND the status bar. The status bar is a global area that screen.areas doesn't list;
    status_text_set(None) is the API call that tags it for redraw."""
    wm = bpy.context.window_manager
    for win in wm.windows:
        for area in win.screen.areas:
            area.tag_redraw()
        try:
            with bpy.context.temp_override(window=win, screen=win.screen):
                bpy.context.workspace.status_text_set(None)
        except Exception:
            pass


def bake_job(s, tex_dir, objs, sel, log, out):
    """All selected meshes, one after another. Yields (fraction, label)."""
    ctx = bpy.context
    with _SceneState(ctx):
        ctx.scene.render.engine = "CYCLES"
        n = len(objs)
        baked_meshes = {}  # mesh -> object it was baked on (twins share that bake instead of re-baking it)
        for k, o in enumerate(objs):
            tag = f"{o.name} ({k + 1}/{n})"
            g = None
            try:
                first = baked_meshes.get(o.data) if o.type == "MESH" else None
                if first is not None:
                    if first.modifiers.get(GN_MOD) is None or o.modifiers.get(GN_MOD) is not None:
                        log.append(f"{o.name}: shares its mesh with {first.name} - uses that bake")
                    continue
                g = bake_steps(bpy.context, o, s, tex_dir, log)
                ok = False
                while True:
                    try:
                        f, label = next(g)
                    except StopIteration as e:
                        ok = bool(e.value)
                        break
                    yield (k + f) / n, f"{tag}: {label}"
                out["done"] += ok
                if ok:
                    baked_meshes[o.data] = o
                    share_bake(bpy.context, o, log)
            except Exception as e:  # keep going with the rest of the selection
                if bpy.context.mode != "OBJECT":
                    bpy.ops.object.mode_set(mode="OBJECT")
                log.append(f"{o.name}: bake failed - {e} (skipped)")
            finally:
                if g is not None:
                    g.close()  # on cancel: runs bake_steps' cleanup (original materials back, temp data removed)


def refresh_old_bakes(s, objs, log):
    """Re-bake parts whose bake predates 0.9.2 (see outdated_bake), into the folder and at the resolution of their
    existing textures. Yields (fraction, label)."""
    todo, seen = [], set()
    for o in objs:
        if o.type == "MESH" and o.data not in seen and outdated_bake(o):
            seen.add(o.data)
            todo.append(o)
    groups = {}
    for o in todo:
        gone = missing_originals(o)
        where, part_name, res = bake_location(o)
        if part_name and safe_name(o.name) != part_name:  # bake the twin the textures are named after
            o = next((x for x in bpy.context.scene.objects if x.type == "MESH" and x.data == o.data
                      and safe_name(x.name) == part_name and outdated_bake(x)), o)
        if gone or where is None:
            why = f"original material(s) missing: {', '.join(gone)}" if gone else "its texture folder is missing"
            log.append(f"{o.name}: baked with an older AutoBake but can't be updated ({why}) - the GLB decimates it")
            continue
        groups.setdefault((where, res), []).append(o)
    if not groups:
        return
    n_all, k, keep = sum(len(v) for v in groups.values()), 0, s.resolution
    try:
        for (where, res), part in groups.items():
            if res in ("1024", "2048", "4096"):
                s.resolution = res
            sub, got = [], {"done": 0}
            for f, label in bake_job(s, where, part, part, sub, got):
                yield (k + f * len(part)) / n_all, f"updating old bake - {label}"
            k += len(part)
            log += [l for l in sub if any(w in l for w in WARN_WORDS)]
            log.append(f"Updated {got['done']} part(s) baked with an older AutoBake ({', '.join(o.name for o in part[:4])}"
                       f"{' ...' if len(part) > 4 else ''}) - textures re-saved in {where}")
    finally:
        s.resolution = keep


def export_job(s, root, objs, name, log, out):
    ctx = bpy.context
    fbx_dir = os.path.join(root, "FBX", name)
    glb_dir = os.path.join(root, "GLB")
    lo = 0.0
    if s.refresh_old_bakes and s.export_glb and any(outdated_bake(o) for o in objs):
        lo = 0.45
        for f, label in refresh_old_bakes(s, objs, log):
            yield lo * f, label
    for f, label in _export_steps(ctx, s, objs, name, log, out, fbx_dir, glb_dir):
        yield lo + (1.0 - lo) * f, label


def _export_steps(ctx, s, objs, name, log, out, fbx_dir, glb_dir):
    with _SceneState(ctx):
        yield 0.02, "preparing export copies"
        ec = ExportCopies(bpy.context, objs, log)
        try:
            if s.export_fbx:
                yield 0.15, "writing FBX package"
                os.makedirs(fbx_dir, exist_ok=True)
                fp, usage = export_fbx(bpy.context, s, ec, fbx_dir, name)
                write_c4d_guide(fbx_dir, name, usage, s.c4d_renderer)
                if s.c4d_renderer == "VRAY":  # one-click V-Ray material builder for the C4D artist
                    shutil.copy2(os.path.join(os.path.dirname(__file__), "c4d", "AutoBake_C4D_VRay.py"),
                                 os.path.join(fbx_dir, "AutoBake_C4D_VRay.py"))
                out["files"].append(fp)
            if s.export_glb:
                yield 0.5, "writing GLB (" + ("Amazon checks" if s.glb_profile == "AMAZON" else "auto-fit") + ")"
                os.makedirs(glb_dir, exist_ok=True)
                glog = []
                fp, size = export_glb(bpy.context, s, ec, glb_dir, name, glog)
                with open(os.path.join(glb_dir, f"{name}_README.txt"), "w", encoding="utf-8") as f:
                    f.write(GLB_README.format(
                        name=name, profile=s.glb_profile,
                        source=AMAZON_SOURCE if s.glb_profile == "AMAZON" else "")
                        + "  " + "\n  ".join(glog + log) + "\n")
                log += glog
                out["files"].append(fp)
        finally:
            ec.free()


class _JobRunner:
    """Mixin: run a step generator. In the UI it runs modally (status-bar progress bar, Esc cancels);
    in background / scripts it runs straight through."""
    _timer = None

    def run_job(self, context, job, title, modal):
        self._job, self._title, self._cancelled = job, title, False
        if not modal or bpy.app.background or context.window is None:
            for _ in job:
                pass
            return self.job_done(context, cancelled=False)
        wm = context.window_manager
        wm.autobake_busy, wm.autobake_progress, wm.autobake_status = True, 0.0, f"{title}: starting"
        _RUNNING.add(self)
        self._timer = wm.event_timer_add(0.05, window=context.window)
        wm.modal_handler_add(self)
        _redraw()
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        wm = context.window_manager
        if getattr(self, "_abort", False) or (event.type == "ESC" and event.value == "PRESS"):
            self._job.close()
            return self._stop(context, cancelled=True)
        # Step on our timer, but also on any other event once the interval has passed, so progress can never
        # stall waiting for one particular timer event.
        now = time.monotonic()
        if event.type != "TIMER" and now - getattr(self, "_last", 0.0) < 0.25:
            return {"RUNNING_MODAL"}  # block edits while baking; the UI still redraws
        self._last = now
        try:
            f, label = next(self._job)
        except StopIteration:
            return self._stop(context, cancelled=False)
        except Exception as e:
            try:
                self._job.close()
            finally:
                self.report({"ERROR"}, f"{self._title} failed: {e}")
                self._stop(context, cancelled=True, quiet=True)
            return {"CANCELLED"}
        wm.autobake_progress, wm.autobake_status = f, f"{self._title}: {label}"
        print(f"AutoBake [{time.strftime('%H:%M:%S')}] {f * 100:5.1f}%  {label}")
        _redraw()
        return {"RUNNING_MODAL"}

    def _stop(self, context, cancelled, quiet=False):
        wm = context.window_manager
        try:
            if self._timer is not None:
                wm.event_timer_remove(self._timer)
        finally:  # whatever happens, the progress UI is cleared
            self._timer = None
            _RUNNING.discard(self)
            wm.autobake_busy, wm.autobake_progress, wm.autobake_status = False, 0.0, ""
            _redraw()
        print(f"AutoBake [{time.strftime('%H:%M:%S')}] {self._title}: {'cancelled' if cancelled else 'finished'}")
        if quiet:
            return {"CANCELLED"}
        return self.job_done(context, cancelled)


class AUTOBAKE_OT_reset(bpy.types.Operator):
    bl_idname = "wm.autobake_reset"
    bl_label = "Reset Progress"
    bl_description = "Stop waiting on an AutoBake job and clear the progress bar (use if it ever looks stuck)"

    def execute(self, context):
        for r in list(_RUNNING):
            r._abort = True  # the job stops at its next event
        _RUNNING.clear()
        wm = context.window_manager
        wm.autobake_busy, wm.autobake_progress, wm.autobake_status = False, 0.0, ""
        _redraw()
        return {"FINISHED"}


def draw_statusbar(self, context):
    wm = context.window_manager
    if not job_running():
        return
    row = self.layout.row(align=True)
    row.ui_units_x = 22
    if hasattr(row, "progress"):
        row.progress(factor=wm.autobake_progress, type="BAR", text=wm.autobake_status)
    else:
        row.label(text=f"{wm.autobake_status} ({wm.autobake_progress * 100:.0f}%)")
    self.layout.label(text="Esc: cancel", icon="EVENT_ESC")


def draw_progress(layout, wm):
    box = layout.box()
    if hasattr(box, "progress"):
        box.progress(factor=wm.autobake_progress, type="BAR", text=f"{wm.autobake_progress * 100:.0f}%")
    box.label(text=wm.autobake_status, icon="TIME")
    row = box.row()
    row.label(text="Esc: cancel")
    row.operator(AUTOBAKE_OT_reset.bl_idname, text="Reset", icon="LOOP_BACK")


class AUTOBAKE_OT_bake(_JobRunner, bpy.types.Operator):
    bl_idname = "object.autobake_bake"
    bl_label = "Bake Selected"
    bl_description = ("Bake the selected objects' materials to textures and swap in '<material>_Baked' "
                      "copies, so you can check the result right away")
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return not job_running() and any(o.type == "MESH" for o in context.selected_objects)

    def invoke(self, context, event):
        return self.start(context, modal=True)

    def execute(self, context):
        return self.start(context, modal=False)

    def start(self, context, modal):
        s = context.scene.autobake
        tex_dir = _folder(self, s.tex_dir)
        if tex_dir is None:
            return {"CANCELLED"}
        objs, seen = [], set()
        for o in context.selected_objects:  # linked duplicates share a mesh: bake it once
            if o.type == "MESH" and o.data not in seen:
                seen.add(o.data)
                objs.append(o)
        self._log, self._out = [], {"done": 0}
        job = bake_job(s, tex_dir, objs, list(context.selected_objects), self._log, self._out)
        return self.run_job(context, job, "AutoBake", modal)

    def job_done(self, context, cancelled):
        msg = f"AutoBake: baked {self._out['done']} object(s)"
        if cancelled:
            msg = f"AutoBake cancelled after {self._out['done']} object(s); the interrupted one was left unchanged"
        _finish(self, self._log, msg)
        return {"CANCELLED"} if cancelled else {"FINISHED"}


class AUTOBAKE_OT_show(bpy.types.Operator):
    bl_idname = "object.autobake_show"
    bl_label = "Show"
    bl_description = "Switch the selected baked objects between their original and baked materials"
    bl_options = {"REGISTER", "UNDO"}
    which: EnumProperty(items=[("original", "Original", ""), ("baked", "Baked", "")])

    def execute(self, context):
        objs = context.selected_objects or list(context.scene.objects)
        baked = [o for o in objs if o.type == "MESH" and get_state(o.data)]
        ok = sum(show(o, self.which) for o in baked)
        gone = sorted({n for o in baked for n in missing_originals(o)}) if self.which == "original" else []
        if gone:
            self.report({"WARNING"}, f"{len(gone)} original material(s) are missing from this file "
                                     f"({', '.join(gone[:4])}{' ...' if len(gone) > 4 else ''}). "
                                     f"Click 'Recover Originals' and pick a .blend that still has them")
        elif not baked:
            self.report({"WARNING"}, "No baked objects in the selection")
        else:
            self.report({"INFO"}, f"{ok} object(s) showing {self.which} materials")
        return {"FINISHED"}


class AUTOBAKE_OT_recover(bpy.types.Operator):
    bl_idname = "object.autobake_recover"
    bl_label = "Recover Originals"
    bl_description = ("Bring back original (pre-bake) materials that were deleted on save, by name, from another "
                      ".blend file (an earlier version, another product file, or a .blend1 backup)")
    bl_options = {"REGISTER", "UNDO"}
    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.blend;*.blend1;*.blend2;*.blend3", options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        return any(missing_originals(o) for o in context.scene.objects if o.type == "MESH")

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        need = sorted({n for o in context.scene.objects if o.type == "MESH" for n in missing_originals(o)})
        path = bpy.path.abspath(self.filepath)
        if not os.path.isfile(path):
            self.report({"ERROR"}, "Pick a .blend file")
            return {"CANCELLED"}
        if bpy.data.filepath and os.path.normcase(os.path.abspath(path)) == \
                os.path.normcase(os.path.abspath(bpy.data.filepath)):
            self.report({"ERROR"}, "Pick a different .blend (this file no longer has them)")
            return {"CANCELLED"}
        with bpy.data.libraries.load(path, link=False) as (src, dst):
            have = set(src.materials)
            dst.materials = [n for n in need if n in have]
        got = []
        for m in dst.materials:
            if m is None:
                continue
            m.use_fake_user = True
            if m.name not in need:  # appended with a suffix because of a clash; the bake looks originals up by name
                want = next((n for n in need if m.name.startswith(n)), None)
                if want and bpy.data.materials.get(want) is None:
                    m.name = want
            got.append(m.name)
        still = sorted(set(need) - set(got))
        msg = f"Recovered {len(got)} material(s) from {os.path.basename(path)}"
        if still:
            msg += f"; still missing: {', '.join(still)}"
        self.report({"WARNING"} if still else {"INFO"}, msg)
        return {"FINISHED"}


class AUTOBAKE_OT_clear(bpy.types.Operator):
    bl_idname = "object.autobake_clear"
    bl_label = "Clear Bake"
    bl_description = "Put the original materials back and remove the BakeUV map (texture files stay on disk)"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        n = sum(clear_bake(o) for o in context.selected_objects)
        self.report({"INFO"}, f"Cleared bake on {n} object(s)")
        return {"FINISHED"}


class AUTOBAKE_OT_export(_JobRunner, bpy.types.Operator):
    bl_idname = "object.autobake_export"
    bl_label = "Export Selected"
    bl_description = ("Export the selection: FBX package for Cinema 4D (FBX/<name>/) and/or an optimized GLB "
                      "for web AR / Amazon (GLB/<name>.glb)")
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return not job_running() and any(o.type in EXPORT_TYPES
                                                                for o in context.selected_objects)

    def invoke(self, context, event):
        return self.start(context, modal=True)

    def execute(self, context):
        return self.start(context, modal=False)

    def start(self, context, modal):
        s = context.scene.autobake
        if not (s.export_fbx or s.export_glb):
            self.report({"ERROR"}, "Pick at least one export format")
            return {"CANCELLED"}
        root = _folder(self, s.output_dir)
        if root is None:
            return {"CANCELLED"}
        objs = [o for o in context.selected_objects if o.type in EXPORT_TYPES]
        name = safe_name(s.export_name or context.scene.name)
        self._root, self._log, self._out = root, [], {"files": []}
        return self.run_job(context, export_job(s, root, objs, name, self._log, self._out), "AutoBake Export",
                            modal)

    def job_done(self, context, cancelled):
        files = [f for f in self._out["files"] if os.path.isfile(f)]
        if cancelled:
            _finish(self, self._log, "AutoBake export cancelled" + (f" ({len(files)} file(s) written)" if files
                                                                     else ""))
            return {"CANCELLED"}
        sizes = ", ".join(f"{os.path.basename(p)} {os.path.getsize(p) / 1048576:.1f} MB" for p in files)
        _finish(self, self._log, f"AutoBake: {sizes} -> {self._root}")
        return {"FINISHED"}


class AUTOBAKE_OT_analyze(bpy.types.Operator):
    bl_idname = "object.autobake_analyze"
    bl_label = "Analyze Selection"
    bl_description = "Show which materials will be baked, kept as is, and any warnings"

    @classmethod
    def poll(cls, context):
        return bool(bakeable_objects(context))

    def execute(self, context):
        lines = []
        for o in bakeable_objects(context):
            for m in [sl.material for sl in o.material_slots] or [None]:
                if m is not None and m.get("autobake_source"):
                    lines.append(("CHECKMARK", f"{o.name} / {m.name}: already baked"))
                    continue
                inf = analyze_material(m)
                state = "keep (plain Principled)" if inf["plain"] else "bake: " + ", ".join(
                    sorted(inf["needs"] | {"BaseColor", "Metallic", "Roughness"}))
                lines.append(("INFO", f"{o.name} / {m.name if m else '(empty)'}: {state}"))
                lines += [("ERROR", w) for w in inf["warnings"]]
        for _, t in lines:
            print("AutoBake:", t)
        if not bpy.app.background:
            def draw(menu, _ctx):
                for icon, text in lines:
                    menu.layout.label(text=text, icon=icon)
            context.window_manager.popup_menu(draw, title="AutoBake Analysis", icon="INFO")
        return {"FINISHED"}


class AUTOBAKE_PT_bake(bpy.types.Panel):
    bl_label = "AutoBake"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "AutoBake"

    def draw(self, context):
        s, lay = context.scene.autobake, self.layout
        wm = context.window_manager
        busy = job_running()
        if busy:
            draw_progress(lay, wm)
        lay = lay.column()
        lay.enabled = not busy
        lay.prop(s, "tex_dir")
        col = lay.column(align=True)
        col.prop(s, "resolution")
        col.prop(s, "margin")
        col.prop(s, "samples")
        lay.operator(AUTOBAKE_OT_analyze.bl_idname, icon="VIEWZOOM")
        row = lay.row()
        row.scale_y = 1.5
        row.operator(AUTOBAKE_OT_bake.bl_idname, icon="RENDER_STILL")
        row = lay.row(align=True)
        row.operator(AUTOBAKE_OT_show.bl_idname, text="Original", icon="MATERIAL").which = "original"
        row.operator(AUTOBAKE_OT_show.bl_idname, text="Baked", icon="TEXTURE").which = "baked"
        if any(missing_originals(o) for o in context.scene.objects if o.type == "MESH"):
            box = lay.box()
            box.label(text="Original materials missing from this file", icon="ERROR")
            box.operator(AUTOBAKE_OT_recover.bl_idname, icon="FILE_FOLDER")
        lay.operator(AUTOBAKE_OT_clear.bl_idname, icon="TRASH")


class AUTOBAKE_PT_export(bpy.types.Panel):
    bl_label = "Export"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "AutoBake"

    def draw(self, context):
        s, lay = context.scene.autobake, self.layout
        lay = lay.column()
        lay.enabled = not job_running()
        lay.prop(s, "output_dir")
        lay.prop(s, "export_name", placeholder=context.scene.name) if bpy.app.version >= (4, 1, 0) \
            else lay.prop(s, "export_name")
        nm = safe_name(s.export_name or context.scene.name)
        col = lay.column(align=True)
        col.scale_y = 0.8
        if s.export_fbx:
            col.label(text=f"FBX/{nm}/{nm}.fbx + Textures/", icon="FILE_FOLDER")
        if s.export_glb:
            col.label(text=f"GLB/{nm}.glb", icon="FILE_3D")
        lay.prop(s, "export_fbx")
        if s.export_fbx:
            lay.prop(s, "c4d_renderer")
        lay.prop(s, "export_glb")
        if s.export_glb:
            box = lay.box()
            box.prop(s, "glb_profile")
            if s.glb_profile == "AMAZON":
                box.prop(s, "amazon_tex")
                box.prop(s, "amazon_tris")
                box.prop(s, "amazon_align")
                row = box.row(align=True)
                row.prop(s, "amazon_size_cap", text="Limit Size")
                sub = row.row()
                sub.enabled = s.amazon_size_cap
                sub.prop(s, "amazon_target_mb")
                row = box.row(align=True)
                row.prop(s, "glb_jpeg")
                sub = row.row()
                sub.enabled = s.glb_jpeg
                sub.prop(s, "jpeg_quality")
                box.prop(s, "glb_draco")
                box.prop(s, "refresh_old_bakes")
                col = box.column(align=True)
                col.scale_y = 0.75
                col.label(text="Rules: Amazon General 3D guidelines.", icon="INFO")
                col.label(text="Then run the Khronos glTF-Validator.")
            else:
                self.draw_web(box, s)
        row = lay.row()
        row.scale_y = 1.5
        row.operator(AUTOBAKE_OT_export.bl_idname, icon="EXPORT")

    @staticmethod
    def draw_web(box, s):
        if True:
            box.prop(s, "glb_tex_size")
            row = box.row(align=True)
            row.prop(s, "glb_jpeg")
            sub = row.row()
            sub.enabled = s.glb_jpeg
            sub.prop(s, "jpeg_quality")
            box.prop(s, "glb_tri_budget")
            row = box.row(align=True)
            row.prop(s, "glb_target_mb")
            row.prop(s, "glb_auto_fit", text="Auto-fit")
            box.prop(s, "glb_draco")
            box.prop(s, "refresh_old_bakes")
            if s.glb_draco:
                box.label(text="Check the platform accepts Draco", icon="ERROR")


CLASSES = (AUTOBAKE_Settings, AUTOBAKE_OT_reset, AUTOBAKE_OT_bake, AUTOBAKE_OT_show, AUTOBAKE_OT_recover, AUTOBAKE_OT_clear, AUTOBAKE_OT_export,
           AUTOBAKE_OT_analyze, AUTOBAKE_PT_bake, AUTOBAKE_PT_export)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Scene.autobake = PointerProperty(type=AUTOBAKE_Settings)
    bpy.types.WindowManager.autobake_busy = BoolProperty(default=False, options={"SKIP_SAVE"})
    bpy.types.WindowManager.autobake_progress = FloatProperty(default=0.0, min=0.0, max=1.0, subtype="FACTOR",
                                                              options={"SKIP_SAVE"})
    bpy.types.WindowManager.autobake_status = StringProperty(default="", options={"SKIP_SAVE"})
    bpy.types.STATUSBAR_HT_header.append(draw_statusbar)


def unregister():
    bpy.types.STATUSBAR_HT_header.remove(draw_statusbar)
    for k in ("autobake_busy", "autobake_progress", "autobake_status"):
        delattr(bpy.types.WindowManager, k)
    del bpy.types.Scene.autobake
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
