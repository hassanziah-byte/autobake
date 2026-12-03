"""Run AutoBake_C4D_VRay.py with the mock `c4d`, but with the V-Ray Material layout taken from a REAL
autobake_vray_description.txt (dumped by the script in Cinema 4D). Checks every slot lands on the real IDs.
Usage: python tests/verify_c4d_real_layout.py <package> [description.txt]
"""
import sys, os, json, re, importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "mock_c4d"))
import c4d

pkg = os.path.abspath(sys.argv[1])
desc_file = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "fixtures", "vray_c4d2025_description.txt")
DT = {n: getattr(c4d, n) for n in dir(c4d) if n.startswith("DTYPE_")}

rows = []
for line in open(desc_file, encoding="utf-8"):
    parts = [p.strip() for p in line.rstrip("\n").split("|")]
    if len(parts) < 4:
        continue
    path = [p.strip() for p in parts[0].split(">") if p.strip()]
    name, dts = parts[1], parts[2]
    m = re.match(r"\((\d+),?\)\s*(?:options:\s*(.*))?", parts[3])
    if not m:
        continue
    pid = int(m.group(1))
    cyc = {}
    if m.group(2):
        for kv in m.group(2).split(";"):
            k, _, v = kv.strip().partition("=")
            if k.strip().lstrip("-").isdigit():
                cyc[int(k)] = v.strip()
    rows.append((path, name, DT.get(dts, 4242), pid, cyc))


def real_description(self, flags):
    if self.type != c4d.VRAY_ID:
        return []
    out, groups, nxt = [], {(): c4d.DescID()}, [900000000]

    def group(path):
        key = tuple(path)
        if key not in groups:
            parent = group(path[:-1])
            nxt[0] += 1
            g = c4d.DescID(c4d.DescLevel(nxt[0], c4d.DTYPE_GROUP))
            out.append((c4d.BC({c4d.DESC_NAME: path[-1]}), g, parent))
            groups[key] = g
        return groups[key]

    for path, name, dt, pid, cyc in rows:
        g = group(path)
        bc = c4d.BC({c4d.DESC_NAME: name})
        if cyc:
            bc[c4d.DESC_CYCLE] = cyc
        out.append((bc, c4d.DescID(c4d.DescLevel(pid, dt)), g))
    return out


c4d.BaseMaterial.GetDescription = real_description
spec = importlib.util.spec_from_file_location("abc4d", os.path.join(HERE, "..", "extension", "c4d", "AutoBake_C4D_VRay.py"))
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)

data = json.load(open(os.path.join(pkg, "autobake_materials.json"), encoding="utf-8"))
d = c4d.Doc()
for name in data["materials"]:
    m = c4d.BaseMaterial(1036224)
    m.SetName(re.sub(r"\.\d+$", "", name))
    d.mats.append(m)
for oname in data["object_slots"]:
    d.objs.append(c4d.Obj(oname, polys=data["object_faces"][oname]["count"]))
log = s.Log()
created = s.run(d, os.path.join(pkg, "autobake_materials.json"), log)
names = {pid: ("%s > %s [%d]" % (" > ".join(path), name, pid)) for path, name, dt, pid, cyc in rows}
out = {"problems": [l for l in log.lines if l.startswith("!!")]}
for m in created:
    shown = {}
    for k, v in sorted(m.p.items(), key=lambda kv: names.get(kv[0], "")):
        if isinstance(v, c4d.BaseShader):
            v = os.path.basename(v[c4d.BITMAPSHADER_FILENAME]) + (" (linear)" if v[c4d.BITMAPSHADER_COLORPROFILE] else " (sRGB)")
        shown[names.get(k, k)] = repr(v) if not isinstance(v, str) else v
    out[m.GetName()] = shown
print(json.dumps(out, indent=1))
