"""Interactive check (opens a real Blender window): Bake runs modally with a status-bar progress bar, the UI keeps
redrawing, and Esc cancels cleanly (original materials back, no temp data left).
Run (NOT background):  BLENDER_EXE=... blender --factory-startup --enable-event-simulate --python tests/verify_progress_ui.py -- <out_dir>
"""
import bpy, sys, os, json, importlib.util

OUT = os.path.abspath(sys.argv[sys.argv.index("--") + 1])
os.makedirs(OUT, exist_ok=True)
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("autobake", os.path.join(HERE, "..", "extension", "__init__.py"))
ab = importlib.util.module_from_spec(spec)
sys.modules["autobake"] = ab
spec.loader.exec_module(ab)
ab.register()
R = {"samples": [], "cancel": {}}


def build():
    for o in list(bpy.data.objects):
        bpy.data.objects.remove(o)
    m = bpy.data.materials.new("Proc")
    m.use_nodes = True
    nt = m.node_tree
    p = nt.nodes.get("Principled BSDF")
    n = nt.nodes.new("ShaderNodeTexNoise")
    nt.links.new(n.outputs["Color"], p.inputs["Base Color"])
    nt.links.new(n.outputs["Fac"], p.inputs["Roughness"])
    bpy.ops.mesh.primitive_monkey_add()
    ob = bpy.context.object
    ob.name = "Suzanne"
    ob.data.materials.append(m)
    sc = bpy.context.scene
    sc.autobake.resolution = "4096"  # slow enough to watch
    sc.autobake.samples = 8
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(OUT, "ui.blend"))
    return ob


def ctx():
    win = bpy.context.window_manager.windows[0]
    area = next(a for a in win.screen.areas if a.type == "VIEW_3D")
    return dict(window=win, area=area, region=next(r for r in area.regions if r.type == "WINDOW"))


state = {"phase": "bake", "shot": False, "ticks": 0}


def tick():
    wm = bpy.context.window_manager
    state["ticks"] += 1
    if state["ticks"] > 1200:
        R["timeout"] = True
        return finish()
    if state["phase"] == "bake":
        if state["ticks"] == 1:
            build()
            with bpy.context.temp_override(**ctx()):
                bpy.ops.screen.screenshot(filepath=os.path.join(OUT, "before.png"))
                R["invoke"] = list(bpy.ops.object.autobake_bake("INVOKE_DEFAULT"))
            return 0.2
        if wm.autobake_busy:
            R["samples"].append([round(wm.autobake_progress, 3), wm.autobake_status])
            if not state["shot"] and wm.autobake_progress > 0.3:
                with bpy.context.temp_override(**ctx()):
                    bpy.ops.screen.screenshot(filepath=os.path.join(OUT, "progress.png"))
                state["shot"] = True
            return 0.2
        if "done_tick" not in state:
            state["done_tick"] = state["ticks"]
            return 0.5  # give Blender a moment to repaint, as a user would see it
        if not state.get("after_shot"):
            with bpy.context.temp_override(**ctx()):
                bpy.ops.screen.screenshot(filepath=os.path.join(OUT, "after_done.png"))
            state["after_shot"] = True
            R["statusbar_after_vs_before"] = strip_diff("before.png", "after_done.png")
            R["statusbar_mid_vs_before"] = strip_diff("before.png", "progress.png")
        ob = bpy.data.objects["Suzanne"]
        R["after_bake"] = dict(slots=[s.material.name for s in ob.material_slots],
                               files=sorted(os.listdir(os.path.join(OUT, "AutoBake_Textures", "Suzanne"))))
        # phase 2: clear, bake again and press Esc mid-way
        with bpy.context.temp_override(**ctx()):
            bpy.ops.object.autobake_clear()
            bpy.ops.object.autobake_bake("INVOKE_DEFAULT")
        state["phase"] = "cancel"
        state["t0"] = state["ticks"]
        return 0.2
    if state["phase"] == "cancel":
        if wm.autobake_busy and wm.autobake_progress > 0.15 and not R["cancel"].get("pressed"):
            R["cancel"]["pressed_at"] = [round(wm.autobake_progress, 3), wm.autobake_status]
            win = wm.windows[0]
            win.event_simulate(type="ESC", value="PRESS")
            win.event_simulate(type="ESC", value="RELEASE")
            R["cancel"]["pressed"] = True
            return 0.3
        if R["cancel"].get("pressed") and not wm.autobake_busy:
            ob = bpy.data.objects["Suzanne"]
            R["cancel"]["slots_after"] = [s.material.name for s in ob.material_slots]
            R["cancel"]["leftover_materials"] = [m.name for m in bpy.data.materials if m.name.startswith(("Proc.", "AB_"))]
            R["cancel"]["leftover_images"] = [i.name for i in bpy.data.images if i.name.startswith("AB_")]
            R["cancel"]["status_cleared"] = wm.autobake_status == ""
            # phase 3: bake for real again, then export from the UI
            with bpy.context.temp_override(**ctx()):
                bpy.ops.object.autobake_bake("EXEC_DEFAULT")
                R["export_invoke"] = list(bpy.ops.object.autobake_export("INVOKE_DEFAULT"))
            state["phase"] = "export"
            R["export_statuses"] = []
            return 0.2
        return 0.1
    if state["phase"] == "export":
        if wm.autobake_busy:
            if wm.autobake_status not in R["export_statuses"]:
                R["export_statuses"].append(wm.autobake_status)
            return 0.2
        root = os.path.join(OUT, "AutoBake_Export")
        R["export_files"] = sorted(os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")
                                   for d, _, fs in os.walk(root) for f in fs)
        return finish()


def strip_diff(a, b):
    """Mean difference of the right part of the status bar (where the progress bar sits)."""
    import numpy as np
    out = []
    for f in (a, b):
        im = bpy.data.images.load(os.path.join(OUT, f), check_existing=False)
        w, h = im.size
        px = np.empty(w * h * 4, np.float32)
        im.pixels.foreach_get(px)
        out.append(px.reshape(h, w, 4)[2:22, int(w * 0.62):int(w * 0.99), :3])
        bpy.data.images.remove(im)
    return round(float(np.abs(out[0] - out[1]).mean()), 4)


def finish():
    R["n_samples"] = len(R["samples"])
    R["distinct_statuses"] = list(dict.fromkeys(s for _, s in R["samples"]))
    R["progress_monotonic"] = all(a[0] <= b[0] for a, b in zip(R["samples"], R["samples"][1:]))
    del R["samples"]
    with open(os.path.join(OUT, "result.json"), "w") as f:
        json.dump(R, f, indent=1)
    bpy.ops.wm.quit_blender()
    return None


bpy.app.timers.register(tick, first_interval=1.0)
