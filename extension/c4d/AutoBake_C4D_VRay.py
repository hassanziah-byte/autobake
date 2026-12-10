"""AutoBake -> Cinema 4D: build V-Ray Materials from an AutoBake FBX package.

HOW TO USE (Cinema 4D with V-Ray for Cinema 4D installed)
  1. Extensions > User Scripts > Run Script... and pick this file (it ships in every AutoBake FBX package).
     (Not Script Manager > Import + Execute: Cinema 4D answers "Unknown script file" for scripts imported from
     outside its scripts folder. To keep it in the menu, copy this file into Extensions > User Scripts >
     Script Folder... and restart Cinema 4D; it then shows up under Extensions > User Scripts.)
  2. Pick the package's  autobake_materials.json  (or the .fbx next to it).
  3. If the model isn't in the scene yet, the script merges the FBX first.
  4. For every material in the package it creates a V-Ray Material with all maps in the right slots
     (Diffuse, Reflection Glossiness with Use Roughness, Metalness, Bump as tangent-space normal map, Opacity,
     glass Refraction) and swaps it onto every object that used the imported material. Ctrl+Z undoes it.
  5. It writes two files into the package folder:
        autobake_c4d_log.txt             what it did, and anything it could not find
        autobake_vray_description.txt    the V-Ray Material's parameter list (send it to the Blender side if
                                         anything was not found - slot names differ between V-Ray versions)

The script finds V-Ray parameters by their names in the UI instead of hard-coded IDs, so it adapts to
V-Ray 5/6/7. Nothing in the scene is deleted: the imported materials stay (renamed "... [FBX]").
"""
import c4d
import json
import os
import re
import traceback

SCRIPT_VERSION = "0.8"
VRAY_MATERIAL_NAMES = ("V-Ray Material", "VRayMtl", "V-Ray Mtl", "V-Ray Advanced Material", "VrayAdvancedMaterial")


# --------------------------------------------------------------------------------------------- log
class Log:
    def __init__(self):
        self.lines = []
        self.problems = 0

    def __call__(self, msg, problem=False):
        self.lines.append(("!! " if problem else "   ") + msg)
        self.problems += bool(problem)
        print("AutoBake:", msg)

    def save(self, folder):
        try:
            with open(os.path.join(folder, "autobake_c4d_log.txt"), "w", encoding="utf-8") as f:
                f.write("AutoBake C4D V-Ray import, script %s, Cinema 4D %s\n\n" % (SCRIPT_VERSION, c4d.GetC4DVersion()))
                f.write("\n".join(self.lines) + "\n")
        except Exception:
            pass


# --------------------------------------------------------------------------------------------- description lookup
def _key(descid):
    try:
        return tuple(descid[i].id for i in range(descid.GetDepth()))
    except Exception:
        return ()


def _norm(s):
    return " ".join((s or "").replace("_", " ").split()).lower()


class Params:
    """A material's UI parameters as (group path, name, dtype, DescID) - found by name, not by hard-coded ID."""

    def __init__(self, mat):
        desc = mat.GetDescription(c4d.DESCFLAGS_DESC_NONE)
        items = [(bc, pid, gid) for bc, pid, gid in desc]
        groups = {}
        for bc, pid, gid in items:
            if pid[0].dtype == c4d.DTYPE_GROUP:
                groups[_key(pid)] = (bc[c4d.DESC_NAME] or "", _key(gid))

        def path(gkey):
            out, n = [], 0
            while gkey in groups and n < 32:
                name, gkey = groups[gkey]
                out.append(name)
                n += 1
            return list(reversed(out))

        self.entries = []
        for i, (bc, pid, gid) in enumerate(items):
            dt = pid[0].dtype
            if dt == c4d.DTYPE_GROUP:
                continue
            cyc = {}
            try:
                cb = bc.GetContainer(c4d.DESC_CYCLE)
                for k, v in cb:
                    cyc[k] = v
            except Exception:
                pass
            self.entries.append({"i": i, "path": path(_key(gid)), "name": bc[c4d.DESC_NAME] or "",
                                 "dtype": dt, "id": pid, "cycle": cyc})

    def find(self, group, names, dtypes=None):
        """First parameter whose name matches one of `names` inside a group whose path contains `group`."""
        names = [_norm(n) for n in names]
        for exact in (True, False):
            for e in self.entries:
                if dtypes and e["dtype"] not in dtypes:
                    continue
                if group and not any(_norm(group) in _norm(g) for g in e["path"]):
                    continue
                n = _norm(e["name"])
                if (exact and n in names) or (not exact and any(x in n for x in names)):
                    return e
        return None

    def link_after(self, e):
        """Texture link that belongs to value parameter `e`: a shader link in the same group, named after it
        or directly following it."""
        if e is None:
            return None
        if e["dtype"] == c4d.DTYPE_BASELISTLINK:
            return e
        same = [x for x in self.entries if x["path"] == e["path"] and x["dtype"] == c4d.DTYPE_BASELISTLINK]
        for x in same:
            if _norm(e["name"]) in _norm(x["name"]):
                return x
        for x in self.entries:
            if x["i"] > e["i"] and x["path"] == e["path"]:
                if x["dtype"] == c4d.DTYPE_BASELISTLINK:
                    return x
                if x["dtype"] in (c4d.DTYPE_COLOR, c4d.DTYPE_REAL):
                    break
        return None

    def dump(self, filename):
        names = {getattr(c4d, a): a for a in dir(c4d) if a.startswith("DTYPE_")}
        with open(filename, "w", encoding="utf-8") as f:
            for e in self.entries:
                f.write("%-60s | %-34s | %-18s | %s%s\n" % (
                    " > ".join(e["path"]), e["name"], names.get(e["dtype"], e["dtype"]), _key(e["id"]),
                    ("  options: " + "; ".join("%s=%s" % kv for kv in e["cycle"].items())) if e["cycle"] else ""))


# --------------------------------------------------------------------------------------------- building
def find_plugin(kind, wanted):
    plugs = c4d.plugins.FilterPluginList(kind, True)
    for w in wanted:
        for p in plugs:
            if _norm(p.GetName()) == _norm(w):
                return p, plugs
    for p in plugs:
        n = _norm(p.GetName())
        if ("v-ray" in n or "vray" in n) and "material" in n and "node" not in n:
            return p, plugs
    return None, plugs


def bitmap(path, linear):
    sh = c4d.BaseShader(c4d.Xbitmap)
    sh[c4d.BITMAPSHADER_FILENAME] = path
    if linear and hasattr(c4d, "BITMAPSHADER_COLORPROFILE_LINEAR"):
        try:
            sh[c4d.BITMAPSHADER_COLORPROFILE] = c4d.BITMAPSHADER_COLORPROFILE_LINEAR
        except Exception:
            pass
    return sh


class Builder:
    def __init__(self, mat, params, folder, log, label):
        self.m, self.p, self.folder, self.log, self.label = mat, params, folder, log, label

    def set(self, group, names, value, dtypes=None, quiet=False):
        e = self.p.find(group, names, dtypes)
        if e is None:
            if not quiet:
                self.log("%s: no '%s' parameter in '%s'" % (self.label, names[0], group), problem=True)
            return None
        try:
            self.m[e["id"]] = value
        except Exception as ex:
            self.log("%s: could not set %s > %s (%s)" % (self.label, group, e["name"], ex), problem=True)
        return e

    def choose(self, group, names, option_words):
        e = self.p.find(group, names, (c4d.DTYPE_LONG,))
        if e is None or not e["cycle"]:
            self.log("%s: no '%s' option list in '%s'" % (self.label, names[0], group), problem=True)
            return
        for k, v in e["cycle"].items():
            if all(w.lower() in str(v).lower() for w in option_words):
                self.m[e["id"]] = k
                return
        self.log("%s: '%s' has no option like %s (has: %s)" % (self.label, e["name"], option_words,
                                                             ", ".join(map(str, e["cycle"].values()))), problem=True)

    def channel(self, group, names, spec, linear, kind):
        """spec: {"map": rel} | {"value": float} | {"color": {"linear": [...]}}"""
        e = self.p.find(group, names, (c4d.DTYPE_COLOR, c4d.DTYPE_REAL, c4d.DTYPE_BASELISTLINK))
        if e is None:
            self.log("%s: no '%s' slot in '%s' for %s" % (self.label, names[0], group, kind), problem=True)
            return
        if "map" in spec:
            path = os.path.join(self.folder, *spec["map"].split("/"))
            if not os.path.isfile(path):
                self.log("%s: %s map missing on disk: %s" % (self.label, kind, path), problem=True)
                return
            link = self.p.link_after(e)
            if link is None:
                self.log("%s: found %s > %s but no texture slot next to it for %s" % (
                    self.label, group, e["name"], kind), problem=True)
                return
            sh = bitmap(path, linear)
            self.m.InsertShader(sh)
            self.m[link["id"]] = sh
            if e["dtype"] == c4d.DTYPE_COLOR:
                self.m[e["id"]] = c4d.Vector(1, 1, 1)  # texture multiplier
            elif e["dtype"] == c4d.DTYPE_REAL and kind in ("Roughness", "Metallic"):
                self.m[e["id"]] = 1.0
            self.log("%s: %s -> %s > %s (%s)" % (self.label, os.path.basename(path), " > ".join(link["path"]),
                                                link["name"], "linear" if linear else "sRGB"))
        else:
            if "color" in spec:
                v = c4d.Vector(*spec["color"]["linear"])
            else:
                v = float(spec.get("value", 0.0))
            target = e
            if e["dtype"] == c4d.DTYPE_BASELISTLINK:  # no plain value slot: find the colour/value one
                target = self.p.find(group, names, (c4d.DTYPE_COLOR, c4d.DTYPE_REAL))
                if target is None:
                    self.log("%s: no value slot for %s" % (self.label, kind), problem=True)
                    return
            if target["dtype"] == c4d.DTYPE_COLOR and not isinstance(v, c4d.Vector):
                v = c4d.Vector(v, v, v)
            if target["dtype"] == c4d.DTYPE_REAL and isinstance(v, c4d.Vector):
                v = (v.x + v.y + v.z) / 3.0
            self.m[target["id"]] = v
            self.log("%s: %s = %s (flat value)" % (self.label, kind, v))


def clear_shaders(mat):
    """Drop the bitmap shaders an earlier run put inside this material (they get rebuilt)."""
    try:
        sh = mat.GetFirstShader()
        while sh:
            nxt = sh.GetNext()
            if sh.GetType() == c4d.Xbitmap:
                sh.Remove()
            sh = nxt
    except Exception:
        pass


def build_vray(mat, spec, params, folder, log, label):
    b = Builder(mat, params, folder, log, label)
    ch = spec.get("channels", {})
    # V-Ray's "Basic Properties" switches turn whole sections on/off: make sure the ones we fill are on
    on = ["Diffuse", "Reflection"] + (["Bump"] if "Normal" in ch else []) + (["Refraction"] if spec.get("glass") else [])
    for sec in on:
        b.set("Basic Properties", [sec], True, (c4d.DTYPE_BOOL,), quiet=True)
    b.channel("Diffuse", ["Color", "Diffuse Color", "Diffuse"], ch.get("BaseColor", {"value": 0.8}), False,
              "BaseColor")
    b.set("Reflection", ["Color", "Reflection Color", "Reflect"], c4d.Vector(1, 1, 1), (c4d.DTYPE_COLOR,))
    b.set("Reflection", ["Use Roughness"], True, (c4d.DTYPE_BOOL,))
    b.set("Reflection", ["Fresnel Reflections", "Fresnel"], True, (c4d.DTYPE_BOOL,), quiet=True)
    b.channel("Reflection", ["Glossiness", "Reflection Glossiness", "Roughness"], ch.get("Roughness", {"value": 0.5}),
              True, "Roughness")
    b.channel("Reflection", ["Metalness", "Metallic"], ch.get("Metallic", {"value": 0.0}), True, "Metallic")
    if "Normal" in ch:
        b.channel("Bump", ["Bump Map", "Bump", "Map"], ch["Normal"], True, "Normal")
        b.choose("Bump", ["Bump Type", "Type", "Map Type"], ["tangent"])
        b.set("Bump", ["Bump Amount", "Amount", "Bump Mult", "Strength"], 1.0, (c4d.DTYPE_REAL,), quiet=True)
    if "Opacity" in ch:
        b.channel("Opacity", ["Color", "Opacity"], ch["Opacity"], True, "Opacity")
    if "Emission" in ch:
        grp = "Self-Illumination" if params.find("Self-Illumination", ["Color"]) else "Illumination"
        b.channel(grp, ["Color", "Self-Illumination"], ch["Emission"], False, "Emission")
    glass = spec.get("glass")
    if glass:
        w = float(glass.get("weight", 1.0))
        b.set("Refraction", ["Color", "Refraction Color", "Refract"], c4d.Vector(w, w, w), (c4d.DTYPE_COLOR,))
        b.set("Refraction", ["Refraction IOR", "IOR"], float(glass.get("ior", 1.5)), (c4d.DTYPE_REAL,))
        b.set("Refraction", ["Trace Refractions"], True, (c4d.DTYPE_BOOL,), quiet=True)


# --------------------------------------------------------------------------------------------- scene helpers
def walk(op):
    while op:
        yield op
        for c in walk(op.GetDown()):
            yield c
        op = op.GetNext()


def materials(doc):
    m = doc.GetFirstMaterial()
    while m:
        yield m
        m = m.GetNext()


def _loose(n):
    return "".join(ch for ch in (n or "").lower() if ch.isalnum())


def _unsuffix(n):
    """Blender adds '.001' style endings; Cinema 4D's FBX import drops them ('Mag Cavity.007' -> 'Mag Cavity')."""
    return re.sub(r"\.\d+$", "", (n or "").strip())


def same_name(a, b):
    a, b = a or "", b or ""
    if a == b or a.lower() == b.lower() or _loose(a) == _loose(b):
        return True
    ua, ub = _unsuffix(a), _unsuffix(b)
    return bool(ua) and (ua == ub or _loose(ua) == _loose(ub))


def name_for(s, names):
    """Which package material name `s` refers to (exact first, then forgiving). None if no match."""
    for test in (lambda n: n == s, lambda n: n.lower() == (s or "").lower(), lambda n: same_name(n, s)):
        for n in names:
            if test(n):
                return n
    for n in names:  # copies made by the importer: "Name.1", "Name 1", "Name_1"
        for sep in (".", " ", "_"):
            if (s or "").startswith(n + sep) or (s or "").startswith(_unsuffix(n) + sep):
                return n
    return None


def texture_tags(obj):
    return [t for t in obj.GetTags() if t.CheckType(c4d.Ttexture)]


def is_instance(o):
    return hasattr(c4d, "Oinstance") and o.CheckType(c4d.Oinstance)


def is_poly(o):
    return o is not None and o.CheckType(c4d.Opolygon)


def faces_of(o):
    try:
        return o.GetPolygonCount()
    except Exception:
        return None


def descendants(o):
    return list(walk(o.GetDown())) if o.GetDown() else []


def resolve(o, faces=None, taken=()):
    """The editable polygon object that actually carries the faces for scene object `o`:
       - a polygon object: itself;
       - an Instance: the object it points to (followed through chains of instances);
       - a Null / generator (Subdivision Surface, Symmetry, ...): the polygon object inside it, preferring
         one with the expected face count.
    Returns (polygon object or None, how it was reached)."""
    seen = 0
    via = []
    while o is not None and is_instance(o) and seen < 32:
        link = None
        for key in ("INSTANCEOBJECT_LINK",):
            if hasattr(c4d, key):
                try:
                    link = o[getattr(c4d, key)]
                except Exception:
                    link = None
        if link is None and hasattr(o, "GetReferenceObject"):
            try:
                link = o.GetReferenceObject(o.GetDocument())
            except Exception:
                link = None
        via.append("instance '%s'" % o.GetName())
        o, seen = link, seen + 1
    if o is None:
        return None, " via ".join(via) or "nothing"
    if is_poly(o):
        return o, " via ".join(via)
    inner = [c for c in descendants(o) if is_poly(c) and c not in taken]
    if not inner:
        return None, "'%s' is a %s with no polygon object inside" % (o.GetName(), type_name(o))
    fit = [c for c in inner if faces is not None and faces_of(c) == faces]
    via.append("inside %s '%s'" % (type_name(o), o.GetName()))
    if fit:
        return fit[0], " via ".join(via)
    if len(inner) == 1:
        return inner[0], " via ".join(via)
    return None, "'%s' holds %d polygon objects and none has %s faces" % (o.GetName(), len(inner), faces)


def type_name(o):
    try:
        return o.GetTypeName()
    except Exception:
        return "type %d" % o.GetType()


def shape_of(o):
    """(points, triangles) of a polygon object, or None where C4D can't tell."""
    try:
        polys = o.GetAllPolygons()
        return o.GetPointCount(), sum(1 for p in polys if p.c == p.d)
    except Exception:
        return None


def tag_hints(o):
    """Material names an object's existing tags point to (importer tags, or selections from an earlier run)."""
    out = set()
    for t in o.GetTags():
        if t.CheckType(c4d.Ttexture):
            m = t[c4d.TEXTURETAG_MATERIAL]
            if m is not None:
                out.add(m.GetName())
            if t[c4d.TEXTURETAG_RESTRICTION]:
                out.add(t[c4d.TEXTURETAG_RESTRICTION])
        elif t.CheckType(c4d.Tpolygonselection) and t.GetName():
            out.add(t.GetName())
    return out


def score(o, faces, slots, shape=None):
    """How well a C4D polygon object fits a package object: same face count, then the same point and triangle
    counts, then existing tags that name the package object's materials (and none that name other materials),
    then the closest face count."""
    n = faces_of(o)
    sc = 0.0
    if faces is not None and n == faces:
        sc += 400
    if shape and shape[0] is not None:
        got = shape_of(o)
        if got:
            sc += 400 * (got[0] == shape[0]) + 400 * (got[1] == shape[1])
    if slots:
        want = [x for x in slots if x]
        hints = tag_hints(o)
        if hints:
            ok = [h for h in hints if name_for(h, want) or name_for(h.replace(" [FBX]", ""), want)]
            sc += 100 * len(ok) / len(hints)
            if len(ok) < len(hints):
                sc -= 200
    if faces is not None and n is not None:
        sc -= min(99, abs(n - faces) / max(1, faces) * 99)
    return sc


def find_mesh(doc, name, taken=(), faces=None, loose=True, slots=None, shape=None):
    """Polygon object for a package object name -> (object, note). Exact names are tried first; with loose=True
    also names with '.001'-style endings dropped or spaces/case changed (C4D's importer can rename). Each
    package object claims a different C4D polygon object; when several fit by name, the best one by face count
    and existing material tags wins."""
    objs = list(walk(doc.GetFirstObject()))
    exact = [o for o in objs if o.GetName() == name]
    rest = [o for o in objs if o.GetName() != name and same_name(o.GetName(), name)] if loose else []
    for group in (exact, rest):
        if not group:
            continue
        cands, notes = [], []
        for o in group:
            target, how = resolve(o, faces, taken)
            if target is None:
                notes.append(how)
                continue
            if all(target is not t for t, _h in cands):
                cands.append((target, how))
        free = [(t, h) for t, h in cands if t not in taken]
        done_c = [(t, h) for t, h in cands if t in taken]
        if free and done_c:  # e.g. an instance of a mesh that's already done vs. some other same-named mesh
            f_best = max(score(t, faces, slots, shape) for t, _h in free)
            d_best = max(score(t, faces, None, shape) for t, _h in done_c)
            if d_best > f_best:
                return None, "shared:" + max(done_c, key=lambda th: score(th[0], faces, None, shape))[0].GetName()
        if free:
            best = max(free, key=lambda th: score(th[0], faces, slots, shape))
            if len(free) > 1 and faces is not None and faces_of(best[0]) != faces:
                return best[0], (best[1] + "; " if best[1] else "") +                     "best of %d objects named like it, none with %s faces" % (len(free), faces)
            return best
        if cands:  # everything it points to is already done (e.g. instances of one mesh)
            return None, "shared:" + cands[0][0].GetName()
        if group is exact and notes:
            return None, "; ".join(notes)
    return None, ""


def describe(obj):
    tags = ", ".join("%s%s" % (t.GetName() or t.GetTypeName(), " -> " + (t[c4d.TEXTURETAG_MATERIAL].GetName()
                                                                         if t[c4d.TEXTURETAG_MATERIAL] else "none")
                                if t.CheckType(c4d.Ttexture) else "") for t in obj.GetTags())
    kind = "polygon" if obj.CheckType(c4d.Opolygon) else "type %d" % obj.GetType()
    count = obj.GetPolygonCount() if obj.CheckType(c4d.Opolygon) else "-"
    return "%s (%s, %s faces) tags: %s" % (obj.GetName(), kind, count, tags or "none")


def build_from_faces(doc, obj, slots, faces, new_by_name, log):
    """Create one polygon selection + material tag per material from the package's per-face list.
    Works even when the FBX importer assigned nothing."""
    n = obj.GetPolygonCount()
    if n != faces.get("count"):
        totals = {}
        for slot, run in faces.get("runs", []):
            totals[slot] = totals.get(slot, 0) + run
        main = next((slots[sl] for sl, _c in sorted(totals.items(), key=lambda kv: -kv[1])
                     if sl < len(slots) and slots[sl] in new_by_name), None)
        log("%s: has %d faces in C4D but %d in the package, so per-face assignment isn't safe; put its main "
            "material '%s' on the whole object (others: %s)" % (
                obj.GetName(), n, faces.get("count", 0), main,
                ", ".join(sorted({s for s in slots if s and s != main})) or "none"), problem=True)
        if main is None:
            return set()
        tag = next((t for t in texture_tags(obj) if not t[c4d.TEXTURETAG_RESTRICTION]), None)
        if tag is None:
            tag = obj.MakeTag(c4d.Ttexture)
            doc.AddUndo(c4d.UNDOTYPE_NEW, tag)
        else:
            doc.AddUndo(c4d.UNDOTYPE_CHANGE, tag)
        tag[c4d.TEXTURETAG_MATERIAL] = new_by_name[main]
        tag[c4d.TEXTURETAG_PROJECTION] = c4d.TEXTURETAG_PROJECTION_UVW
        return {main}
    states = {}
    i = 0
    for slot, run in faces.get("runs", []):
        st = states.setdefault(slot, [False] * n)
        for k in range(i, i + run):
            st[k] = True
        i += run
    done = set()
    for slot in sorted(states):
        mname = slots[slot] if slot < len(slots) else None
        mat = new_by_name.get(mname)
        if mat is None:
            continue
        # re-running the script reuses the selection + tag it made last time instead of stacking new ones
        sel = next((t for t in obj.GetTags() if t.CheckType(c4d.Tpolygonselection) and t.GetName() == mname), None)
        if sel is None:
            sel = obj.MakeTag(c4d.Tpolygonselection)
            doc.AddUndo(c4d.UNDOTYPE_NEW, sel)
            sel.SetName(mname)
        else:
            doc.AddUndo(c4d.UNDOTYPE_CHANGE, sel)
        sel.GetBaseSelect().SetAll(states[slot])
        tag = next((t for t in texture_tags(obj) if t[c4d.TEXTURETAG_RESTRICTION] == mname), None)
        if tag is None and len(states) == 1:  # whole-object tag from an earlier run
            tag = next((t for t in texture_tags(obj) if not t[c4d.TEXTURETAG_RESTRICTION]), None)
        if tag is None:
            tag = obj.MakeTag(c4d.Ttexture)
            doc.AddUndo(c4d.UNDOTYPE_NEW, tag)
        else:
            doc.AddUndo(c4d.UNDOTYPE_CHANGE, tag)
        tag[c4d.TEXTURETAG_MATERIAL] = mat
        tag[c4d.TEXTURETAG_PROJECTION] = c4d.TEXTURETAG_PROJECTION_UVW
        if len(states) > 1:
            tag[c4d.TEXTURETAG_RESTRICTION] = mname
        done.add(mname)
        log("%s: %s on %d face(s) (new selection + material tag)" % (obj.GetName(), mname, sum(states[slot])))
    return done


def confident_first(doc, items, faces_map, taken):
    """Order loosely-named package objects so the ones with a perfect counterpart (same faces, points and
    triangles) claim their objects before uncertain ones can take them."""
    def best(item):
        oname, slots = item
        fm = faces_map.get(oname, {})
        objs = [resolve(o, fm.get("count"), taken)[0] for o in walk(doc.GetFirstObject())
                if same_name(o.GetName(), oname)]
        return max([score(o, fm.get("count"), None, (fm.get("points"), fm.get("tris")))
                    for o in objs if o is not None and o not in taken] or [-1e9])
    return sorted(items, key=lambda it: -best(it))


def assign(doc, data, new_by_name, log):
    """Put every V-Ray material on its faces. Per object:
       1. existing material tags: re-point each one (by its material's name, its selection's name, or slot order);
       2. no usable tags: build polygon selections + material tags from the package's per-face list."""
    names = list(new_by_name)
    new_set = list(new_by_name.values())
    slots_map, faces_map = data.get("object_slots", {}), data.get("object_faces", {})
    used, taken, done = set(), [], {}
    order = list(slots_map.items())
    look = {}
    for oname, slots in order:
        fm = faces_map.get(oname, {})
        look.setdefault((_loose(_unsuffix(oname)), fm.get("count"), fm.get("points"), fm.get("tris")), {})             .setdefault(json.dumps([slots, fm.get("runs")]), []).append(oname)
    for variants in look.values():
        if len(variants) > 1:
            parts = [v[0] for v in variants.values()]
            log("%s: these parts have the same name base, face, point and triangle count but different materials. "
                "If C4D gives them the same name they can't be told apart, so check them by eye"
                % ", ".join(parts), problem=True)
    # pass 1: exact names (any order of instances / masters works); pass 2: loosely matching names
    pending = []
    for loose in (False, True):
        todo, pending = (order if not loose else confident_first(doc, pending, faces_map, taken)), []
        for oname, slots in todo:
            faces = faces_map.get(oname, {}).get("count")
            fm = faces_map.get(oname, {})
            obj, note = find_mesh(doc, oname, taken, faces, loose=loose, slots=slots,
                                  shape=(fm.get("points"), fm.get("tris")))
            if obj is None:
                if note.startswith("shared:"):
                    shared = note[7:]
                    log("%s: uses the same mesh as '%s' (C4D instance), which already has its materials"
                        % (oname, shared))
                    if done.get(shared) not in (None, slots):
                        log("%s: has different materials than '%s' in Blender, but C4D shares one mesh; it shows "
                            "'%s's materials" % (oname, shared, shared), problem=True)
                    continue
                if not loose:
                    pending.append((oname, slots))
                    continue
                log("%s: not found in the scene%s" % (oname, (" (" + note + ")") if note else ""), problem=True)
                continue
            taken.append(obj)
            done[obj.GetName()] = slots
            if note:
                log("%s: using '%s' (%s)" % (oname, obj.GetName(), note))
            try:
                used |= assign_one(doc, obj, oname, slots, faces_map, new_by_name, names, new_set, used, log)
            except Exception:  # one odd object must never stop the rest
                log("%s: skipped after an error: %s" % (obj.GetName(), traceback.format_exc()), problem=True)
    inst = [o for o in walk(doc.GetFirstObject()) if is_instance(o)]
    if inst:
        log("%d instance object(s) (e.g. %s) show the materials of the object they point to"
            % (len(inst), inst[0].GetName()))
    for n in names:
        if n not in used:
            log("%s: not applied to any faces" % n, problem=True)
    return used


def assign_one(doc, obj, oname, slots, faces_map, new_by_name, names, new_set, used, log):
    used = set(used)
    log("found " + describe(obj))
    tags = texture_tags(obj)
    mapped = []
    for k, tag in enumerate(tags):
        cur = tag[c4d.TEXTURETAG_MATERIAL]
        if cur is not None and any(cur == m for m in new_set):
            mapped.append(None)
            continue
        target = (name_for(cur.GetName() if cur else "", names)
                  or name_for(tag[c4d.TEXTURETAG_RESTRICTION] or "", names)
                  or (slots[k] if len(tags) == len(slots) and k < len(slots) else None))
        mapped.append(target)
    if any(mapped):
        for tag, target in zip(tags, mapped):
            if target:
                doc.AddUndo(c4d.UNDOTYPE_CHANGE, tag)
                tag[c4d.TEXTURETAG_MATERIAL] = new_by_name[target]
                used.add(target)
        log("%s: re-pointed %d existing material tag(s)" % (obj.GetName(), sum(1 for m in mapped if m)))
        if set(s for s in slots if s) - used and oname in faces_map:
            log("%s: some materials had no tag; adding them from the per-face list" % obj.GetName())
            used |= build_from_faces(doc, obj, slots, faces_map[oname],
                                     {k: v for k, v in new_by_name.items() if k not in used}, log)
    elif oname in faces_map:
        used |= build_from_faces(doc, obj, slots, faces_map[oname], new_by_name, log)
    elif len(slots) == 1 and slots[0] in new_by_name:
        tag = obj.MakeTag(c4d.Ttexture)
        doc.AddUndo(c4d.UNDOTYPE_NEW, tag)
        tag[c4d.TEXTURETAG_MATERIAL] = new_by_name[slots[0]]
        tag[c4d.TEXTURETAG_PROJECTION] = c4d.TEXTURETAG_PROJECTION_UVW
        used.add(slots[0])
        log("%s: single material, new material tag" % obj.GetName())
    else:
        log("%s: no material tags and no per-face list in the package (re-export with AutoBake 0.8.3+)"
            % obj.GetName(), problem=True)
    return used


# --------------------------------------------------------------------------------------------- main
def run(doc, json_path, log, ask=True):
    folder = os.path.dirname(json_path)
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if data.get("format") != "autobake-materials":
        log("not an AutoBake material list: %s" % json_path, problem=True)
        return None
    log("package: %s (%d materials)" % (folder, len(data.get("materials", {}))))

    names = list(data.get("materials", {}))
    if not any(find_mesh(doc, o)[0] for o in data.get("object_slots", {})) and             not any(name_for(m.GetName(), names) for m in materials(doc)):
        fbx = os.path.join(folder, data.get("fbx", ""))
        if os.path.isfile(fbx):
            ok = c4d.documents.MergeDocument(doc, fbx, c4d.SCENEFILTER_OBJECTS | c4d.SCENEFILTER_MATERIALS)
            log("model not in scene -> merged %s (%s)" % (os.path.basename(fbx), "ok" if ok else "FAILED"),
                problem=not ok)
        else:
            log("model not in scene and FBX not found: %s" % fbx, problem=True)

    plug, all_plugs = find_plugin(c4d.PLUGINTYPE_MATERIAL, VRAY_MATERIAL_NAMES)
    if plug is None:
        vr = [p.GetName() for p in all_plugs if "ray" in p.GetName().lower()]
        log("V-Ray Material not found. Is V-Ray for Cinema 4D installed? Material types seen: %s"
            % (", ".join(vr) or "none with 'ray' in the name"), problem=True)
        return None
    log("using material type '%s' (id %d)" % (plug.GetName(), plug.GetID()))
    probe = c4d.BaseMaterial(plug.GetID())
    params = Params(probe)
    try:
        params.dump(os.path.join(folder, "autobake_vray_description.txt"))
    except Exception as ex:
        log("could not write parameter list: %s" % ex, problem=True)

    core = [("Diffuse", ["Color", "Diffuse Color", "Diffuse"]), ("Reflection", ["Glossiness", "Reflection Glossiness",
                                                                                "Roughness"])]
    missing = [g + " > " + n[0] for g, n in core if params.find(g, n) is None]
    if missing:  # don't touch the scene with half-built materials
        log("this V-Ray version's material doesn't have the expected slots (%s). Nothing was changed. "
            "Send autobake_vray_description.txt and this log back so the script can be adapted."
            % ", ".join(missing), problem=True)
        return []
    created, new_by_name = [], {}
    log("materials in the scene: %s" % ", ".join(m.GetName() for m in materials(doc)))
    doc.StartUndo()
    try:
        for name, spec in data["materials"].items():
            vm = next((m for m in materials(doc) if m.GetName() == name and m.GetType() == plug.GetID()
                       and m not in created), None)
            if vm is not None:  # made by an earlier run: rebuild it in place, so tags pointing at it stay valid
                doc.AddUndo(c4d.UNDOTYPE_CHANGE, vm)
                clear_shaders(vm)
                log("%s: updating the V-Ray material from an earlier run" % name)
            else:
                vm = c4d.BaseMaterial(plug.GetID())
                vm.SetName(name)
                doc.InsertMaterial(vm)
                doc.AddUndo(c4d.UNDOTYPE_NEW, vm)
            created.append(vm)
            new_by_name[name] = vm
            try:
                build_vray(vm, spec, params, folder, log, name)
            except Exception:
                log("%s: build failed:\n%s" % (name, traceback.format_exc()), problem=True)
        assign(doc, data, new_by_name, log)
        for m in list(materials(doc)):  # mark the imported originals so they're easy to delete
            if (not any(m == v for v in created) and not m.GetName().endswith(" [FBX]")
                    and name_for(m.GetName(), list(new_by_name))):
                doc.AddUndo(c4d.UNDOTYPE_CHANGE_SMALL, m)
                m.SetName(m.GetName() + " [FBX]")
    finally:
        doc.EndUndo()
        c4d.EventAdd()
    return created


def main():
    doc = c4d.documents.GetActiveDocument()
    path = c4d.storage.LoadDialog(title="AutoBake: pick autobake_materials.json (or the .fbx) in the package")
    if not path:
        return
    if path.lower().endswith(".fbx"):
        path = os.path.join(os.path.dirname(path), "autobake_materials.json")
    log = Log()
    created = None
    try:
        created = run(doc, path, log)
    except Exception:
        log("script error:\n" + traceback.format_exc(), problem=True)
    log.save(os.path.dirname(path))
    msg = "AutoBake: %d V-Ray material(s) created." % len(created or [])
    if log.problems:
        msg += ("\n\n%d thing(s) need attention - see autobake_c4d_log.txt in the package folder.\n"
                "If slots were not found, send autobake_c4d_log.txt and autobake_vray_description.txt back."
                % log.problems)
    c4d.gui.MessageDialog(msg)


if __name__ == "__main__":
    main()
