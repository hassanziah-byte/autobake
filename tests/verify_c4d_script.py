"""Run AutoBake_C4D_VRay.py against a mock `c4d` module on a real AutoBake FBX package.
Usage: python tests/verify_c4d_script.py <package folder containing autobake_materials.json>
"""
import sys, os, json, importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "mock_c4d"))
import c4d  # the mock

pkg = os.path.abspath(sys.argv[1])
spec = importlib.util.spec_from_file_location("abc4d", os.path.join(pkg, "AutoBake_C4D_VRay.py"))
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)

data = json.load(open(os.path.join(pkg, "autobake_materials.json"), encoding="utf-8"))
doc = c4d.Doc()
# what an FBX import into C4D leaves: one imported (Redshift) material per name, texture tags on the objects
imported = {}
for name, m in data["materials"].items():
    rs = c4d.BaseMaterial(1036224)
    rs.SetName(name)
    doc.mats.append(rs)
    imported[name] = rs
    for o in m["objects"]:
        ob = next((x for x in doc.objs if x.name == o), None) or c4d.Obj(o)
        if ob not in doc.objs:
            doc.objs.append(ob)
        t = ob.MakeTag(c4d.Ttexture)
        t[c4d.TEXTURETAG_MATERIAL] = rs

log = s.Log()
created = s.run(doc, os.path.join(pkg, "autobake_materials.json"), log)
R = {"created": [m.GetName() for m in created], "problems": log.problems,
     "problem_lines": [l for l in log.lines if l.startswith("!!")]}
for m in created:
    sh = {sid: os.path.basename(x[c4d.BITMAPSHADER_FILENAME]) + (" lin" if x[c4d.BITMAPSHADER_COLORPROFILE] else " srgb")
          for x in m.shaders for sid in [k for k, v in m.p.items() if v is x]}
    vals = {k: v for k, v in m.p.items() if not isinstance(v, c4d.BaseShader)}
    R[m.GetName()] = {"links": sh, "values": {str(k): repr(v) for k, v in sorted(vals.items())}}
tags_ok = all(t[c4d.TEXTURETAG_MATERIAL].type == c4d.VRAY_ID for o in doc.objs for t in o.tags)
R["all_tags_now_vray"] = tags_ok
R["old_renamed"] = sorted(m.GetName() for m in imported.values())
R["description_dump_lines"] = sum(1 for _ in open(os.path.join(pkg, "autobake_vray_description.txt"), encoding="utf-8"))
print(json.dumps(R, indent=1))
