"""C4D script material assignment against the mock `c4d`, using the situations seen in a real C4D 2025 log.
Usage: python tests/verify_c4d_assign.py <package with object_faces> [<old package without object_faces>]
"""
import sys, os, json, importlib.util, re

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "mock_c4d"))
import c4d

SCRIPT = os.path.join(HERE, "..", "extension", "c4d", "AutoBake_C4D_VRay.py")
spec = importlib.util.spec_from_file_location("abc4d", SCRIPT)
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)


def scene(data, mode):
    d = c4d.Doc()
    mats = {}
    for name in data["materials"]:
        rs = c4d.BaseMaterial(1036224)
        rs.SetName(re.sub(r"\.\d+$", "", name))  # what C4D 2025 did: drop Blender's .007 endings
        d.mats.append(rs)
        mats[name] = rs
    for oname, slots in data["object_slots"].items():
        n = data.get("object_faces", {}).get(oname, {}).get("count", 78400)
        ob = c4d.Obj(oname, polys=n + (5 if mode == "mismatch" else 0))
        if mode == "bracelet_real" and re.match(r".+\.\d+$", oname):
            # C4D 2025 FBX import: linked-duplicate links arrive as Instance objects of one mesh, listed first
            d.objs.insert(0, c4d.Obj(oname, kind=c4d.Oinstance))
            continue
        if mode == "bracelet_real" and len(slots) > 1:  # a multi-material part under a Subdivision Surface
            sds = c4d.Obj("Subdivision Surface", kind=1007455)
            sds.children.append(ob)
            d.objs.append(sds)
        else:
            d.objs.append(ob)
        if mode == "copies":  # importer made a per-object copy of every material and tagged with those
            for slot in slots:
                cp = c4d.BaseMaterial(1036224)
                cp.SetName(re.sub(r"\.\d+$", "", slot) + ".1")
                d.mats.append(cp)
                tag = ob.MakeTag(c4d.Ttexture)
                tag[c4d.TEXTURETAG_MATERIAL] = cp
                tag[c4d.TEXTURETAG_RESTRICTION] = slot
    return d


def report(doc, data, label, log):
    out = {"case": label, "problems": log.problems}
    for ob in [o for o in s.walk(doc.GetFirstObject()) if o.kind == c4d.Opolygon]:
        sels = {t.GetName(): sum(t.sel.states) for t in ob.tags if t.CheckType(c4d.Tpolygonselection)}
        tex = [(t[c4d.TEXTURETAG_RESTRICTION], t[c4d.TEXTURETAG_MATERIAL].GetName(),
                t[c4d.TEXTURETAG_MATERIAL].type == c4d.VRAY_ID) for t in ob.tags if t.CheckType(c4d.Ttexture)]
        expect = {}
        fm = data.get("object_faces", {}).get(ob.name)
        if fm:
            for slot, run in fm["runs"]:
                nm = data["object_slots"][ob.name][slot]
                expect[nm] = expect.get(nm, 0) + run
        out[ob.name] = {"selections": sels, "expected_faces": expect, "material_tags": tex}
    out["problem_lines"] = [l for l in log.lines if l.startswith("!!")]
    print(json.dumps(out, indent=1))


pkg = os.path.abspath(sys.argv[1])
data = json.load(open(os.path.join(pkg, "autobake_materials.json"), encoding="utf-8"))
for mode in ("real_log", "copies", "mismatch", "bracelet_real"):
    doc = scene(data, mode)
    log = s.Log()
    s.run(doc, os.path.join(pkg, "autobake_materials.json"), log)
    report(doc, data, mode, log)
if len(sys.argv) > 2:  # a package exported before object_faces existed
    old = os.path.abspath(sys.argv[2])
    odata = json.load(open(os.path.join(old, "autobake_materials.json"), encoding="utf-8"))
    doc = scene(odata, "real_log")
    log = s.Log()
    s.run(doc, os.path.join(old, "autobake_materials.json"), log)
    print("OLD PACKAGE problems:", [l for l in log.lines if l.startswith("!!")][:3])
