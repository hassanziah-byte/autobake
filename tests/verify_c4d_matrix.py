"""Stress the C4D script's material assignment against many Cinema 4D scene layouts, not one model.

Packages: every real AutoBake V-Ray package passed on the command line, a synthetic copy of the
magnetic bracelet seen in a real C4D 2025.3 log, and N randomly generated models.
Layouts (combined at random per run):
  - linked duplicates as C4D Instance objects (master first, last, or a master with a non-package name)
  - object names with Blender's '.001' endings dropped
  - objects nested under Nulls / Subdivision Surface / Symmetry generators (generator may carry the name)
  - shuffled object order
  - importer-made material copies + tags (instead of none)
  - one object with a different face count (expect: main material on the whole object)
  - script run twice on the same scene (expect: no duplicate materials or tags)
  - leftovers of an earlier crashed run
For every package object the test knows which C4D polygon object really carries its faces and checks the
right V-Ray materials sit on the right number of faces.
Usage: python tests/verify_c4d_matrix.py [--random N] [package dir ...]
"""
import sys, os, json, re, random, importlib.util, io, contextlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "mock_c4d"))
import c4d

spec = importlib.util.spec_from_file_location("abc4d", os.path.join(HERE, "..", "extension", "c4d",
                                                                    "AutoBake_C4D_VRay.py"))
S = importlib.util.module_from_spec(spec)
spec.loader.exec_module(S)

args = sys.argv[1:]
N_RANDOM = 150
if "--random" in args:
    i = args.index("--random")
    N_RANDOM = int(args[i + 1])
    del args[i:i + 2]


def strip(n):
    return re.sub(r"\.\d+$", "", n)


# ------------------------------------------------------------------------------------------ packages
def load_pkg(folder):
    data = json.load(open(os.path.join(folder, "autobake_materials.json"), encoding="utf-8"))
    groups = {}  # objects with identical base name + slots + faces = linked duplicates (one mesh)
    for o, sl in data["object_slots"].items():
        f = data["object_faces"][o]
        groups.setdefault((strip(o), tuple(sl), json.dumps(f)), []).append(o)
    return os.path.basename(folder), folder, data, list(groups.values())


def runs_for(rng, n_slots, count):
    runs, left = [], count
    while left > 0:
        r = min(left, rng.randint(1, max(1, count // 4)))
        runs.append([rng.randrange(n_slots), r])
        left -= r
    return runs


def synth_pkg(rng, label, folder, spec_objs, mat_names):
    """spec_objs: [(names of linked duplicates, slots, faces count)]"""
    data = {"format": "autobake-materials", "fbx": "missing.fbx",
            "materials": {m: {"channels": {"BaseColor": {"value": 0.5}}} for m in mat_names},
            "object_slots": {}, "object_faces": {}}
    groups = []
    for names, slots, count in spec_objs:
        runs = runs_for(rng, len(slots), count)
        tris = rng.randint(0, count)
        points = rng.randint(count // 2 + 3, count * 2 + 4)
        if rng.random() < 0.15 and groups:  # sometimes a different part with exactly the same shape counts
            prev = data["object_faces"][groups[-1][0]]
            if prev["count"] == count:
                points, tris = prev["points"], prev["tris"]
        for n in names:
            data["object_slots"][n] = slots
            data["object_faces"][n] = {"count": count, "runs": runs, "points": points, "tris": tris}
        groups.append(list(names))
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "autobake_materials.json"), "w", encoding="utf-8") as f:
        json.dump(data, f)
    return label, folder, data, groups


def bracelet_like(rng, folder):
    """Shape of the real 'Bracelet Final' package from the C4D 2025.3 log."""
    link = ["Magnets.007_Baked", "Mag Cavity.007", "Copper Hammered_Baked", "Clear Coat.007",
            "Black Copper.008", "Copper Brushed Side_Baked"]
    lock = ["Black Copper.009_Baked", "Brushed Inside Line Copper Button.008_Baked",
            "Brushed Inside Line Copper Simple.008_Baked", "Clasp Logo Copper.008_Baked"]
    objs = [(["Main Link Final.%03d" % i for i in [14] + list(range(1, 14))], link, 78400),
            (["Clasp Bottom Plate.001"], ["Brushed Inside Line Copper Flip.002_Baked"], 3200),
            (["Clasp Top Plate.001"], ["Brushed Inside Line Copper Simple Flip In.004_Baked"], 3100),
            (["Clasp Link Bottom"], ["Copper Hammered_Baked.003", "Copper Brushed Side_Baked.003"], 9000),
            (["Clasp Link Top"], ["Copper Hammered_Baked.004", "Copper Brushed Side_Baked.004"], 9000),
            (["Clasp Lock.121"], lock, 15000)]
    mats = sorted({m for _n, sl, _c in objs for m in sl} | {"Magnets.007"})
    return synth_pkg(rng, "bracelet-like", folder, objs, mats)


def random_pkg(rng, k, folder):
    words = ["Link", "Clasp", "Plate", "Gem", "Ring", "Cap", "Lid", "Body", "Strap", "Bead", "Hinge"]
    mats = ["Mat%02d%s" % (i, rng.choice(["", ".001", ".007", "_Baked", "_Baked.003"])) for i in range(rng.randint(2, 9))]
    mats = list(dict.fromkeys(mats))
    objs, used = [], set()
    for _ in range(rng.randint(1, 7)):
        base = rng.choice(words) + rng.choice(["", " Final", " Top", " Bottom"])
        dup = rng.choice([1, 1, 1, 2, 5, 12])
        start = rng.randint(0, 3)
        names = []
        for j in range(dup):
            n = base if (start + j) == 0 else "%s.%03d" % (base, start + j)
            while n in used:
                n += "x"
            used.add(n)
            names.append(n)
        slots = rng.sample(mats, rng.randint(1, min(4, len(mats))))
        objs.append((names, slots, rng.choice([6, 12, 80, 500, 2400])))
    return synth_pkg(rng, "random-%d" % k, folder, objs, mats)


# ------------------------------------------------------------------------------------------ scenes
def build_scene(rng, data, groups, opts):
    """Returns (doc, carrier) where carrier[package object] = the polygon object that must get its materials,
    plus expected mismatch objects."""
    d = c4d.Doc()
    for name in data["materials"]:  # what the FBX importer brings in (names with .007 dropped)
        m = c4d.BaseMaterial(1036224)
        m.SetName(strip(name))
        d.mats.append(m)
    top, carrier, mismatch = [], {}, set()
    for names in groups:
        slots = data["object_slots"][names[0]]
        count = data["object_faces"][names[0]]["count"]
        cname = (lambda n: strip(n)) if opts["strip_names"] else (lambda n: n)
        bad = opts["mismatch"] == names[0]
        poly_count = count + (7 if bad else 0)
        fm = data["object_faces"][names[0]]
        shape = dict(points=fm.get("points", 0), tris=min(poly_count, fm.get("tris", 0)))
        if bad:
            mismatch.update(names)
        if len(names) > 1 and opts["instances"]:
            mode = rng.choice(["master_first", "master_last", "hidden_master"])
            if mode == "hidden_master":  # master not named like any package object, e.g. in a hidden group
                master = c4d.Obj("Mesh %d" % rng.randint(100, 999), polys=poly_count)
                master.__dict__.update(shape)
                inst_names = names
            else:
                mi = 0 if mode == "master_first" else len(names) - 1
                master = c4d.Obj(cname(names[mi]), polys=poly_count)
                master.__dict__.update(shape)
                inst_names = [n for k, n in enumerate(names) if k != mi]
            objs = []
            for n in inst_names:
                inst = c4d.Obj(cname(n), kind=c4d.Oinstance)
                inst[c4d.INSTANCEOBJECT_LINK] = master
                objs.append(inst)
            objs.append(master)
            if mode == "master_last":
                pass
            elif mode == "master_first":
                objs = [master] + objs[:-1]
            for n in names:
                carrier[n] = master
            nodes = objs
        else:
            nodes = []
            for n in names:
                o = c4d.Obj(cname(n), polys=poly_count)
                o.__dict__.update(shape)
                carrier[n] = o
                nodes.append(o)
        if opts["importer_tags"]:
            for o in {id(carrier[n]): carrier[n] for n in names}.values():
                for slot in slots:
                    cp = c4d.BaseMaterial(1036224)
                    cp.SetName(strip(slot) + ".1")
                    d.mats.append(cp)
                    t = o.MakeTag(c4d.Ttexture)
                    t[c4d.TEXTURETAG_MATERIAL] = cp
                    t[c4d.TEXTURETAG_RESTRICTION] = slot
        for o in nodes:
            wrap = rng.random() < opts["nest"]
            if wrap and o.kind == c4d.Opolygon:
                kind = rng.choice([c4d.Onull, c4d.Osds, c4d.Osymmetry])
                # generator either has its own name or carries the object's name (mesh inside is renamed)
                g = c4d.Obj(rng.choice(["Subdivision Surface", "Null", o.name]), kind=kind)
                if g.name == o.name:
                    o.name = rng.choice(["Polygon", o.name + " mesh"])
                g.children.append(o)
                top.append(g)
            else:
                top.append(o)
    if opts["shuffle"]:
        rng.shuffle(top)
    if opts["group_all"]:
        root = c4d.Obj("Bracelet Final", kind=c4d.Onull)
        root.children = top
        top = [root]
    d.objs = top
    return d, carrier, mismatch


CUR = [None]


def run_once(doc, folder):
    log = S.Log()
    with contextlib.redirect_stdout(io.StringIO()):
        S.run(doc, os.path.join(folder, "autobake_materials.json"), log)
    if CUR[0] == os.environ.get("DEBUG"):
        print("---- run" + chr(10) + chr(10).join(l for l in log.lines if "flat value" not in l))
    return log


def check(doc, data, carrier, mismatch, log, strip_names_on=False):
    errs = []
    vray = [m for m in doc.mats if m.type == c4d.VRAY_ID]
    names = [m.GetName() for m in vray]
    if sorted(names) != sorted(data["materials"]):
        errs.append("V-Ray materials %d, expected %d (duplicates: %s)" % (
            len(names), len(data["materials"]), sorted({n for n in names if names.count(n) > 1})))
    if any("script error" in l or "skipped after an error" in l for l in log.lines):
        errs.append("error: " + next(l for l in log.lines if "error" in l)[:300])
    seen = set()
    warned = set()
    for l in log.lines:
        if "can't be told apart" in l:
            warned.update(x.strip() for x in l.split(":")[0].lstrip("! ").split(","))
    look = {}
    for on, sl in data["object_slots"].items():
        fm = data["object_faces"][on]
        look.setdefault((S._loose(strip(on)), fm["count"], fm.get("points"), fm.get("tris")), set()).add(on)
    twins = set()
    for group in look.values():
        if len({json.dumps([data["object_slots"][x], data["object_faces"][x]["runs"]]) for x in group}) > 1:
            twins |= group
    if twins and not warned:
        errs.append("no warning for look-alike parts %s" % sorted(twins)[:4])
    for oname, slots in data["object_slots"].items():
        o = carrier[oname]
        if oname in twins and strip_names_on:
            continue  # warned: same name + same shape counts, nothing in C4D can tell them apart
        if id(o) in seen:
            continue
        seen.add(id(o))
        tex = S.texture_tags(o)
        sels = {t.GetName(): t.sel.states for t in o.tags if t.CheckType(c4d.Tpolygonselection)}
        bad_mats = [t[c4d.TEXTURETAG_MATERIAL].GetName() for t in tex
                    if t[c4d.TEXTURETAG_MATERIAL] is None or t[c4d.TEXTURETAG_MATERIAL].type != c4d.VRAY_ID]
        if bad_mats:
            errs.append("%s: tags still on non-V-Ray materials %s" % (oname, bad_mats))
        if oname in mismatch:
            if not tex:
                errs.append("%s: face-count mismatch but no material at all" % oname)
            continue
        expect = {}
        i = 0
        for slot, run in data["object_faces"][oname]["runs"]:
            expect.setdefault(slots[slot], set()).update(range(i, i + run))
            i += run
        on = {}
        for t in tex:
            m = t[c4d.TEXTURETAG_MATERIAL]
            r = t[c4d.TEXTURETAG_RESTRICTION]
            if r and r in sels:
                faces = {k for k, v in enumerate(sels[r]) if v}
            elif not r:
                faces = set(range(data["object_faces"][oname]["count"]))
            else:  # restricted to a selection name the importer made; trust slot mapping
                faces = expect.get(m.GetName(), set())
            on.setdefault(m.GetName(), set()).update(faces)
        on = {k: v for k, v in on.items() if v}  # a tag on an empty selection renders nothing
        if len(expect) == 1:
            if set(on) != set(expect):
                errs.append("%s: has %s, expected %s" % (oname, sorted(on), sorted(expect)))
        else:
            for mname, faces in expect.items():
                if on.get(mname) != faces:
                    errs.append("%s: %s on %d faces, expected %d" % (
                        oname, mname, len(on.get(mname, ())), len(faces)))
                    break
        if len(tex) != len(set(t[c4d.TEXTURETAG_RESTRICTION] for t in tex)):
            errs.append("%s: duplicate material tags (%d)" % (oname, len(tex)))
    return errs


# ------------------------------------------------------------------------------------------ main
rng = random.Random(int(os.environ.get("SEED", "1234")))
tmp = os.path.join(os.environ.get("TEMP", "/tmp"), "autobake_c4d_matrix_%d" % os.getpid())
pkgs = [load_pkg(os.path.abspath(a)) for a in args]
pkgs.append(bracelet_like(rng, os.path.join(tmp, "bracelet")))
for k in range(N_RANDOM):
    pkgs.append(random_pkg(rng, k, os.path.join(tmp, "r%d" % k)))

total, failed = 0, []
for label, folder, data, groups in pkgs:
    variants = 12 if label.startswith("random") else 40
    for v in range(variants):
        opts = {"instances": rng.random() < 0.7, "strip_names": rng.random() < 0.3,
                "nest": rng.choice([0, 0, 0.3, 1.0]), "shuffle": rng.random() < 0.5,
                "group_all": rng.random() < 0.3, "importer_tags": rng.random() < 0.3,
                "mismatch": rng.choice([None, None, None] + list(data["object_slots"])),
                "rerun": rng.random() < 0.3, "crashed_before": rng.random() < 0.15}
        if label == "bracelet-like" and v == 0:  # exactly the real case
            opts.update(instances=True, strip_names=False, nest=0, shuffle=False, group_all=False,
                        importer_tags=False, mismatch=None, rerun=False, crashed_before=False)
        CUR[0] = "%s:%d" % (label, v)
        doc, carrier, mismatch = build_scene(rng, data, groups, opts)
        if opts["crashed_before"]:  # an earlier run got partway: some materials/tags already there
            log = run_once(doc, folder)
            for o in list(carrier.values())[len(carrier) // 2:]:
                o.tags = [t for t in o.tags if not t.CheckType(c4d.Ttexture)] if rng.random() < 0.5 else o.tags
        log = run_once(doc, folder)
        if opts["rerun"]:
            log = run_once(doc, folder)
        errs = check(doc, data, carrier, mismatch, log, opts["strip_names"])
        if os.environ.get("DEBUG") == "%s:%d" % (label, v):
            print(chr(10).join(log.lines))
            for g in groups:
                print("GROUP", g, data["object_slots"][g[0]], data["object_faces"][g[0]]["count"])
        total += 1
        if errs:
            failed.append((label, v, opts, errs[:3]))

print("scenes: %d, failed: %d" % (total, len(failed)))
for label, v, opts, errs in failed[:15]:
    print("FAIL", label, v, {k: x for k, x in opts.items() if x}, errs)
sys.exit(1 if failed else 0)
