# AutoBake (0.9.7-alpha)

Bake procedural materials to textures, check them live in the viewport, then export an FBX for C4D and/or a lightweight GLB.

## Install

**Drag this link into any Blender 5.3+ window:**

[![Drag into Blender to install](https://img.shields.io/badge/Drag%20into%20Blender-Install%20AutoBake%200.9.7%20alpha-E87D0D?style=for-the-badge&logo=blender&logoColor=white)](https://github.com/hassanziah-byte/autobake/releases/download/v0.9.7-alpha/autobake-0.9.7-alpha.zip?repository=https%3A%2F%2Fgithub.com%2Fhassanziah-byte%2Fautobake%2Freleases%2Flatest%2Fdownload%2Findex.json&blender_version_min=5.3.0)

or this text link: **[AutoBake 0.9.7 alpha for Blender](https://github.com/hassanziah-byte/autobake/releases/download/v0.9.7-alpha/autobake-0.9.7-alpha.zip?repository=https%3A%2F%2Fgithub.com%2Fhassanziah-byte%2Fautobake%2Freleases%2Flatest%2Fdownload%2Findex.json&blender_version_min=5.3.0)**

> **First install: drag & drop twice.** The first drop asks to add the AutoBake repository (and to allow online access if it's off); accept it. Drag the link in again and click **Install**. After that, Blender shows updates for AutoBake like any other extension.

Manual install: download `autobake-0.9.7-alpha.zip` from [Releases](https://github.com/hassanziah-byte/autobake/releases), then Edit › Preferences › Get Extensions › ⌄ › Install from Disk. Uninstall older versions first.

**Where:** 3D Viewport › Sidebar (N) › **AutoBake**. Save the .blend first, because the default folders sit next to it.

## Progress
Bake and Export show a progress bar in Blender's status bar (bottom) and in the AutoBake panel, e.g. *"Link (2/5): baking Roughness (3/4)"*. **Esc** cancels between steps: the object being baked keeps its original materials, and objects already finished stay baked. Each single channel bake still runs as one Cycles call, so the bar pauses on big 4K bakes; that's normal. Editing is blocked while a job runs. Each step is also printed with a timestamp to the System Console (*Window › Toggle System Console*). If the bar ever looks stuck, click **Reset** in the panel's progress box.
- `tests/verify_real_ui.py`: real-input window run (Material Preview, rigged object), bake then export, with a trace of every modal tick.

## Bake panel
1. Select a part (e.g. one bracelet link) and click **Bake Selected**.
2. Each baked slot switches to a `<material>_Baked` copy straight away, so you can check the result live. Linked duplicates share the mesh, so baking one link updates every copy of it, including copies that weren't selected; when the mesh has Mirror/Array/Subdivision, every copy also gets the `AutoBake UV` modifier. Copies whose modifiers change the face layout (e.g. an extra Array) can't share the bake and are named in the log. Only slots that are see-through themselves (glass clear coat, alpha) get transparency; the opaque slots of the same part stay opaque.
3. **Original / Baked** switches the selection back and forth. Your original materials and UVs are kept.
4. Original materials are kept with **Fake User**, so Blender doesn't delete them on save (nothing else uses them once an object shows its bake). For files baked before 0.8.2, where Blender already deleted them, the panel shows **Recover Originals**: pick any .blend that still has those materials (an earlier version, another product file, or a `.blend1` backup) and they're brought back by name. Re-baking an object whose originals are missing is refused, since re-baking the bake onto a new UV layout would ruin it.
5. **Clear Bake** puts the originals back and removes the `BakeUV` map. Texture files stay on disk.
6. Re-baking an object overwrites its textures and reuses its `_Baked` materials.

Plain materials (a Principled BSDF with nothing plugged in) are skipped. Textures are saved one folder per part:

```
AutoBake_Textures/
├─ Link/   Link_BaseColor.png, Link_Roughness.png, Link_Metallic.png, Link_Normal.png
└─ Clasp/  Clasp_BaseColor.png, Clasp_Roughness.png
```

How it bakes: a new non-overlapping `BakeUV` is unwrapped while every texture lookup stays on your original UVs. Overlapping islands, materials sharing UV space, per-material scales and islands outside the 0-1 tile all bake as they render. Mix Shader / Color Ramp masks are kept, and no lighting is baked. Channels that come out as one flat value are stored on the material instead of as a texture.

## Export panel
Select everything you want in the file and click **Export Selected**. The scene itself is never changed. *Name* defaults to the Blender scene name.

```
AutoBake_Export/
├─ FBX/<Scene>/                 <- Cinema 4D package (full detail)
│  ├─ <Scene>.fbx
│  ├─ README_C4D.txt            <- which map goes into which C4D channel, per material
│  └─ Textures/<Part>/<Part>_<Map>.png
└─ GLB/                         <- web AR / 360 / Amazon (one file per product)
   ├─ <Scene>.glb
   └─ <Scene>_README.txt        <- size / triangle log per auto-fit attempt
```
- **FBX package:** full detail. Maps are referenced by relative paths, so keep `Textures/` next to the FBX. **C4D Renderer** (default V-Ray) picks which setup guide `README_C4D.txt` contains:
  - *Redshift / Standard*: maps per Redshift Standard Material / C4D material channel.
  - *V-Ray*: step-by-step V-Ray Material setup. Roughness map → **Glossiness with "Use Roughness" on**; Metallic → **Metalness**; Normal → **Bump Map** with Bump Type *Normal Map in Tangent Space* (OpenGL maps, no flip); glass gets Refraction IOR; data maps load as linear.

  **V-Ray packages include `AutoBake_C4D_VRay.py`, a one-click Cinema 4D script:** *Extensions › User Scripts › Run Script…*, pick the script, then pick `autobake_materials.json`. (Don't use *Script Manager › Import* + *Execute*: Cinema 4D answers "Unknown script file" for scripts imported from outside its scripts folder. To keep it in the menu, copy it into *Extensions › User Scripts › Script Folder…* and restart Cinema 4D.) It merges the FBX if needed, builds a V-Ray Material per material with every map in its slot (Diffuse, Glossiness with Use Roughness, Metalness, Bump as tangent-space normal, Opacity, glass Refraction IOR) and applies them to the right faces. Cinema 4D's FBX import can leave materials unassigned and drop Blender's `.007` name endings, so the package also records which material every face uses (faces with more than 4 corners are split into triangles in the FBX so C4D keeps the same face order), and the script builds the polygon selections and material tags itself. Ctrl+Z undoes it, and the imported materials are kept as "… [FBX]". It finds V-Ray slots by their UI names, not hard-coded IDs. If this V-Ray version names them differently, it changes nothing and writes `autobake_c4d_log.txt` + `autobake_vray_description.txt` to send back. How it finds each part in C4D, for any model: exact names first, then names with Blender's `.001` endings dropped; Instance objects are followed to the mesh they show (that mesh gets the materials once); meshes inside Nulls or generators (Subdivision Surface, Symmetry…) are found inside them; when several objects share a name, the one with the same face, point and triangle count wins (the package records all three), then the one whose existing tags name the same materials. Parts that can't be told apart even so (same name and identical counts, different materials) are listed in the log. Running the script again updates the same materials, selections and tags instead of adding copies, also after an earlier run that stopped halfway. One object that fails is logged and skipped; the rest still get their materials. Confirmed in C4D 2025.3 + V-Ray on single links; regression tests run against a mock of C4D (`tests/verify_c4d_*.py`).

  The package also contains `autobake_materials.json`: a machine-readable list of every material (objects, maps per channel, flat values, glass, alpha), for scripts that build materials in C4D. Either way, each material lists its maps and its flat values (sRGB 0-255 colours, numbers), and transparent materials get a separate `<Part>_Opacity.png` (white = opaque).
- **GLB, profile "Amazon"** (default). Built to Amazon's 3D model rules, then the exported file is re-read and checked. The PASS/FAIL list goes in `<Scene>_README.txt`.

  | Amazon rule (General 3D guidelines) | What AutoBake does |
  |---|---|
  | ≤ 200K triangles | All copies are counted; the export copy is reduced until it fits (see *How the GLB gets lighter*) |
  | Textures square, power of two, 2K–4K, PNG/JPG | Every texture is resized to 2K (or 4K) |
  | PBR metal-rough with BaseColor, Metallic and Roughness maps | Flat values, including plain materials, become flat textures (export only) |
  | Transparency in the BaseColor alpha | Done when baking |
  | Glass uses KHR_materials_transmission | Glass/transmission is carried into the baked material (transmission + IOR) |
  | UVs inside one 0-1 atlas | Bake UV is in 0-1; flat-textured faces are clamped; checked after export |
  | No invalid triangles, edges or vertices | Degenerate faces and loose geometry are removed from the export copy |
  | No modifiers, animation, cameras or lights | Modifiers applied; the rest isn't exported |
  | Double-sided not supported | Materials exported single-sided |
  | +Y up, front +Z, floor / wall / ceiling alignment at 0,0,0 | *Alignment* moves the export copy (default Floor / Tabletop). Front must face Blender's Front view (-Y) |
  | Real-world scale | Size in cm is printed in the check; compare it with the product |
  | Listed extensions only (sheen, transmission, clearcoat, ior, volume, Draco, interactivity) | Checked after export |

  **Limit Size** (default 5 MB, JPEG quality 85, Draco on): if the Amazon GLB is over the limit, it retries with lower JPEG quality (down to 60), then Draco, then 4K → 2K textures, then fewer triangles. Textures never go below Amazon's 2K minimum.

  **How the GLB gets lighter (any product):**
  1. **Finest clean shape that fits.** For each part AutoBake takes the finest Subdivision level that can fit the budget, merging only faces that are flat to each other (within 2°). Curved edges, rims, silhouettes, material borders and UV seams don't move, and the shape may change by at most 0.2% of the part's size. On a magnetic bracelet (19 links sharing 200K triangles) this keeps the panels crisp: no wavy edges and no streaks on polished metal. Material borders stay within ~0.3% of the original in `tests/verify_glb_reduction.py`; decimating the full-detail mesh zig-zagged them about 7-10% longer.
  2. **Decimate only as a last resort.** If no level can be made to fit that way, the level just above the budget is flattened, then decimated for the rest. Only those decimated parts get a **high-to-low normal map** baked from their full-detail version, so they shade like the original. No ray casting is used: full and reduced mesh share one bake-UV layout, so the full mesh's normal is baked per texel into the reduced mesh's tangent space. Parts that kept their true shape keep their own normal maps (brushed stays brushed). A full-surface 8-bit JPEG normal map only adds blocky noise to smooth metal in web viewers.
  3. **Flat textures cost nothing.** Single-colour maps (plain materials) are stored as tiny lossless PNGs inside the GLB, about 0.3 MB instead of about 1.3 MB on the bracelet. The size limit can then keep a higher JPEG quality for the textures with real detail. JPEG quality steps down by 5 and stops at the best quality that fits. **Smooth normal maps stay at JPEG quality 98, with full colour detail.** Their gentle gradients turn into 8×8 blocks below q98, which polished metal shows. A normal map stores its direction in the colour channels, and Blender's JPEG writer always halves colour resolution, so brushed or patterned normal maps still came out blocky even at q98 (block-edge strength 2.4× on a brushed logo plate). Each normal map is checked after export; blocky ones are re-encoded from the exact lossless pixels at q98, with full-resolution colour (4:4:4, 1.3×) or the usual half resolution, whichever is cleaner (near-flat maps are cleaner and smaller at half resolution). Colour, roughness and noisy maps keep the smaller quality the size limit chose.

  Parts baked with AutoBake older than 0.9.2 that have Mirror/Array **and** Subdivision keep their bake UV after Subdivision, which would force the GLB to decimate them. Since 0.9.3 the export fixes this automatically (**Update old bakes**, on by default): it first re-bakes those parts into the same texture folder at the same resolution, so every export gets the clean result. Parts that can't be updated (original materials or texture folder missing) are named in the export log.

  **Shading on decimated meshes:** reduction leaves long fan triangles, which smooth shading turns into dark wedges across flat faces (e.g. from a hole to a corner). The reduced copy gets edges sharper than 70° split, plus face-area weighted normals. In testing, pixels more than 10% off went from 1.78% to 0.23% on a flat link with a hole, and from 3.91% to 1.35% on a rounded link.

  Source: Amazon's *General 3D guidelines*. Category-specific guides can add rules. Amazon requires the [Khronos glTF-Validator](https://github.khronos.org/glTF-Validator), so run it before uploading. Not checked: "UV space maximized", and that the model matches the detail-page photos.
- **GLB, profile "Web / 360 viewer"**: smallest file, for your own site.
  - **Max Texture** (default 1K): downscales textures inside the GLB only.
  - **JPEG Textures**: textures with transparency stay PNG.
  - **Size limit vs. detail**: textures make up most of a GLB. Triangles are only cut for size when that shrinks the file by 10% or more; otherwise the cut is undone and the log says so (raise the cap or lower the texture size instead). Linked-duplicate parts are stored once, also when they carry the `AutoBake UV` modifier. Specular is reset to the glTF default so the file never uses `KHR_materials_specular`, which Amazon doesn't list.
  - **Triangle Budget**: counts unique meshes.
  - **Target Size + Auto-fit**: re-exports with smaller textures (down to 512), then fewer triangles, until the file fits.
  - **Draco**: on by default.
- **Repeated parts are stored once.** Objects that share a mesh and have identical modifiers (a chain of linked-duplicate links) are written as one mesh plus placements. In testing, a 30-link chain went from 31 MB to 1.1 MB as FBX and to 1.6 MB as GLB.

## Known limits
- A soft mask blend between metal and non-metal comes out slightly different (no PBR bake can store a 50/50 shader mix exactly); hard masks are exact.
- Glass keeps one flat transmission value; a *map* driving transmission isn't baked (warning). Shader node groups bake as grey; ungroup them first (warning).
- Fresnel, Layer Weight and Camera coordinates are view-dependent.
- Glow on top of fully transparent areas fades with the surface.
- **Mirror / Array / Geometry Nodes / Screw objects:** the bake UV is unwrapped on the shape after the modifiers that make copies, so mirrored or arrayed copies each get their own pixels. An **"AutoBake UV"** modifier is added right after the last Mirror/Array/GN modifier (before Subdivision, Curve and deforms, which carry the UV along, the same as unwrapping the cage before subdividing), with a hidden helper mesh in the "AutoBake Data" collection; leave both alone. Your modifiers stay live, but **re-bake after changing the mesh or modifiers**. Clear Bake removes the modifier and the helper mesh.
- The Triangle Budget counts unique meshes, so a chain of 30 identical links counts as one link.
- Untested in Cinema 4D so far.

## Dev
- `./run_blender.sh tests/verify_bake.py -- <out>`: stress test for overlapping/out-of-tile UVs, masks, alpha and emission, with a render comparison.
- `./run_blender.sh tests/verify_workflow.py -- <out>`: bracelet flow covering bake link, bake clasp, toggle, export, auto-fit, clear and GLB re-import.
- `tests/verify_modifiers.py`: Mirror + Subdivision + Curve bake (the magnetic-bracelet case).
- `python tests/verify_c4d_matrix.py [--random N] [package…]`: runs the C4D script on ~2,000 generated C4D scene layouts (instances, renamed/nested objects, importer tags, face-count changes, re-runs) against real and random packages, checking every part's faces.
- `tests/verify_progress_ui.py`: opens a real Blender window; checks modal progress, Esc cancel and modal export. Run without `-b`, with `--enable-event-simulate`.
- `./run_blender.sh tests/verify_glb_reduction.py -- <out>`: GLB reduction on a subdivided part with holes and inserts: rig before Subdivision, clean material borders vs. decimate-only, high-to-low normal bake self-check.
- `./release.sh` builds `dist/autobake-<version>.zip` + `dist/index.json`; attach both to the GitHub release `v<version>` (the newest release must carry `index.json` for update checks).
- `run_blender.sh` uses an isolated Blender profile (set `BLENDER_EXE` if `blender` is not on PATH).
