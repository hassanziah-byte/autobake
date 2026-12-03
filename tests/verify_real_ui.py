"""Real-use UI run (opens a Blender window, NO event simulation): Material Preview viewport, a rigged object
(Mirror + Subdivision + Curve) baked and exported from the UI. Logs every modal tick with timestamps so a hang
at 100% shows exactly where it stops.
Run: blender --factory-startup --python tests/verify_real_ui.py -- <out_dir>
"""
import bpy, sys, os, json, time, importlib.util

OUT = os.path.abspath(sys.argv[sys.argv.index("--") + 1])
os.makedirs(OUT, exist_ok=True)
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("autobake", os.path.join(HERE, "..", "extension", "__init__.py"))
ab = importlib.util.module_from_spec(spec)
sys.modules["autobake"] = ab
spec.loader.exec_module(ab)
ab.register()
R = {"trace": []}
T0 = time.time()


def log(*a):
    R["trace"].append([round(time.time() - T0, 2), *a])


# trace every modal call of the runner (without changing its behaviour)
_orig_modal, _orig_stop = ab._JobRunner.modal, ab._JobRunner._stop


def modal(self, context, event):
    r = _orig_modal(self, context, event)
    if event.type == "TIMER":
        wm = context.window_manager
        log("tick", type(self).__name__, round(wm.autobake_progress, 3), wm.autobake_status, sorted(r))
    elif event.type not in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE", "NONE"}:
        log("event", event.type, event.value, sorted(r))
    return r


def stop(self, context, cancelled, quiet=False):
    log("stop", type(self).__name__, cancelled, quiet)
    try:
        r = _orig_stop(self, context, cancelled, quiet)
    except Exception as e:
        log("stop-ERROR", repr(e))
        raise
    log("stopped", sorted(r), "running:", len(ab._RUNNING))
    return r


ab._JobRunner.modal, ab._JobRunner._stop = modal, stop


def build():
    for o in list(bpy.data.objects):
        bpy.data.objects.remove(o)
    logo = bpy.data.images.new("logo", 1024, 1024)
    logo.generated_type = "COLOR_GRID"
    m = bpy.data.materials.new("Copper")
    m.use_nodes = True
    nt = m.node_tree
    p = nt.nodes.get("Principled BSDF")
    tx = nt.nodes.new("ShaderNodeTexImage")
    tx.image = logo
    nt.links.new(tx.outputs["Color"], p.inputs["Base Color"])
    nz = nt.nodes.new("ShaderNodeTexNoise")
    nt.links.new(nz.outputs["Fac"], p.inputs["Roughness"])
    p.inputs["Metallic"].default_value = 1.0
    bpy.ops.mesh.primitive_cube_add(size=1)
    ob = bpy.context.object
    ob.name = "Case"
    ob.data.materials.append(m)
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.mesh.bisect(plane_co=(0, 0, 0), plane_no=(0, 1, 0), clear_inner=True)
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.uv.smart_project()
    bpy.ops.object.mode_set(mode="OBJECT")
    mir = ob.modifiers.new("Mirror", "MIRROR")
    mir.use_axis = (False, True, False)
    mir.use_mirror_u = True
    sub = ob.modifiers.new("Subdivision", "SUBSURF")
    sub.levels = sub.render_levels = 2
    bpy.ops.curve.primitive_bezier_curve_add()
    crv = bpy.context.object
    cm = ob.modifiers.new("Curve", "CURVE")
    cm.object = crv
    cm.deform_axis = "NEG_X"
    for o in bpy.context.scene.objects:
        o.select_set(o == ob)
    bpy.context.view_layer.objects.active = ob
    s = bpy.context.scene.autobake
    s.resolution, s.samples = "2048", 4
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(OUT, "real.blend"))
    for a in bpy.context.window.screen.areas:  # what users look at: Material Preview
        if a.type == "VIEW_3D":
            a.spaces.active.shading.type = "MATERIAL"


def ctx():
    win = bpy.context.window_manager.windows[0]
    area = next(a for a in win.screen.areas if a.type == "VIEW_3D")
    return dict(window=win, area=area, region=next(r for r in area.regions if r.type == "UI"))


st = {"phase": "start", "n": 0}


def tick():
    st["n"] += 1
    if st["n"] > 900:
        R["timeout_in_phase"] = st["phase"]
        return finish()
    wm = bpy.context.window_manager
    if st["phase"] == "start":
        build()
        with bpy.context.temp_override(**ctx()):
            log("invoke bake", list(bpy.ops.object.autobake_bake("INVOKE_DEFAULT")))
        st["phase"] = "bake"
        return 0.25
    running = ab.job_running()
    if st["phase"] == "bake":
        if running:
            return 0.25
        log("bake finished", "busy:", wm.autobake_busy, "status:", wm.autobake_status)
        with bpy.context.temp_override(**ctx()):
            log("invoke export", list(bpy.ops.object.autobake_export("INVOKE_DEFAULT")))
        st["phase"] = "export"
        return 0.25
    if st["phase"] == "export":
        if running:
            return 0.25
        log("export finished", "busy:", wm.autobake_busy, "status:", wm.autobake_status)
        return finish()


def finish():
    R["final"] = dict(running=ab.job_running(), busy=bpy.context.window_manager.autobake_busy,
                      status=bpy.context.window_manager.autobake_status)
    with open(os.path.join(OUT, "result.json"), "w") as f:
        json.dump(R, f, indent=1)
    bpy.ops.wm.quit_blender()


bpy.app.timers.register(tick, first_interval=1.0)
