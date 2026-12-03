"""Minimal stand-in for Cinema 4D's `c4d` Python module - just enough API surface to exercise
AutoBake_C4D_VRay.py outside Cinema 4D. The fake 'V-Ray Material' layout is configurable via LAYOUT."""
import os

DTYPE_GROUP, DTYPE_COLOR, DTYPE_REAL, DTYPE_BOOL, DTYPE_LONG, DTYPE_BASELISTLINK, DTYPE_STRING = 1, 3, 19, 400006001, 15, 133, 130
DESC_NAME, DESC_CYCLE = 1, 2
DESCFLAGS_DESC_NONE = 0
PLUGINTYPE_MATERIAL = 6
Xbitmap = 5833
BITMAPSHADER_FILENAME, BITMAPSHADER_COLORPROFILE, BITMAPSHADER_COLORPROFILE_LINEAR = 1000, 1001, 1
Ttexture = 5616
TEXTURETAG_MATERIAL, TEXTURETAG_PROJECTION, TEXTURETAG_PROJECTION_UVW = 1010, 1011, 6
TEXTURETAG_RESTRICTION = 1012
INSTANCEOBJECT_LINK = 1001
Osds, Osymmetry = 1007455, 5142
Opolygon, Onull, Tpolygonselection, Oinstance = 5100, 5140, 5673, 5126
UNDOTYPE_NEW, UNDOTYPE_CHANGE, UNDOTYPE_CHANGE_SMALL = 1, 2, 3
SCENEFILTER_OBJECTS, SCENEFILTER_MATERIALS = 1, 2
VRAY_ID = 1053286
EVENTS = []


class Vector:
    def __init__(self, x=0.0, y=0.0, z=0.0):
        self.x, self.y, self.z = float(x), float(y), float(z)

    def __eq__(self, o):
        return isinstance(o, Vector) and (self.x, self.y, self.z) == (o.x, o.y, o.z)

    def __repr__(self):
        return "Vector(%.3f, %.3f, %.3f)" % (self.x, self.y, self.z)


class DescLevel:
    def __init__(self, i, dtype):
        self.id, self.dtype = i, dtype


class DescID:
    def __init__(self, *levels):
        self.levels = list(levels)

    def __getitem__(self, i):
        return self.levels[i]

    def GetDepth(self):
        return len(self.levels)

    def __hash__(self):
        return hash(tuple(l.id for l in self.levels))

    def __eq__(self, o):
        return isinstance(o, DescID) and [l.id for l in self.levels] == [l.id for l in o.levels]


class BC(dict):
    def GetContainer(self, k):
        return list(self.get(k, {}).items())


# (group name, [(param name, dtype, id, cycle)])  -- a plausible V-Ray Material layout
LAYOUT = [
    ("Diffuse", [("Color", DTYPE_COLOR, 1001, None), ("Texture", DTYPE_BASELISTLINK, 1002, None)]),
    ("Reflection", [("Color", DTYPE_COLOR, 2001, None), ("Texture", DTYPE_BASELISTLINK, 2002, None),
                    ("Glossiness", DTYPE_REAL, 2003, None), ("Texture", DTYPE_BASELISTLINK, 2004, None),
                    ("Use Roughness", DTYPE_BOOL, 2005, None), ("Metalness", DTYPE_REAL, 2006, None),
                    ("Texture", DTYPE_BASELISTLINK, 2007, None), ("Fresnel Reflections", DTYPE_BOOL, 2008, None)]),
    ("Bump", [("Bump Map", DTYPE_BASELISTLINK, 3001, None), ("Bump Amount", DTYPE_REAL, 3002, None),
              ("Bump Type", DTYPE_LONG, 3003, {0: "Bump Map", 1: "Normal Map in Tangent Space",
                                               2: "Normal Map in Object Space"})]),
    ("Opacity", [("Color", DTYPE_COLOR, 4001, None), ("Texture", DTYPE_BASELISTLINK, 4002, None)]),
    ("Refraction", [("Color", DTYPE_COLOR, 5001, None), ("Texture", DTYPE_BASELISTLINK, 5002, None),
                    ("Refraction IOR", DTYPE_REAL, 5003, None), ("Trace Refractions", DTYPE_BOOL, 5004, None)]),
    ("Self-Illumination", [("Color", DTYPE_COLOR, 6001, None), ("Texture", DTYPE_BASELISTLINK, 6002, None)]),
]


class BaseList2D:
    def __init__(self):
        self.p, self.name, self._next = {}, "", None

    def __getitem__(self, k):
        return self.p.get(k.levels[0].id if isinstance(k, DescID) else k)

    def __setitem__(self, k, v):
        self.p[k.levels[0].id if isinstance(k, DescID) else k] = v

    def GetName(self):
        return self.name

    def SetName(self, n):
        self.name = n

    def GetNext(self):
        return self._next


class BaseShader(BaseList2D):
    def __init__(self, t):
        super().__init__()
        self.type, self.owner = t, None

    def GetType(self):
        return self.type

    def Remove(self):
        if self.owner is not None:
            self.owner.shaders.remove(self)
            self.owner = None


class BaseMaterial(BaseList2D):
    def __init__(self, t=0):
        super().__init__()
        self.type, self.shaders = t, []

    def InsertShader(self, sh):
        sh.owner = self
        self.shaders.append(sh)

    def GetType(self):
        return self.type

    def GetFirstShader(self):
        for a, b in zip(self.shaders, self.shaders[1:] + [None]):
            a._next = b
        return self.shaders[0] if self.shaders else None

    def GetDescription(self, flags):
        out, gid = [], 100
        for gname, params in (LAYOUT if self.type == VRAY_ID else []):
            g = DescID(DescLevel(gid, DTYPE_GROUP))
            out.append((BC({DESC_NAME: gname}), g, DescID()))
            for name, dt, pid, cyc in params:
                bc = BC({DESC_NAME: name})
                if cyc:
                    bc[DESC_CYCLE] = cyc
                out.append((bc, DescID(DescLevel(pid, dt)), g))
            gid += 1
        return out


class BaseSelect:
    def __init__(self):
        self.states = []

    def SetAll(self, states):
        self.states = list(states)


class Tag(BaseList2D):
    def __init__(self, t):
        super().__init__()
        self.t, self.sel = t, BaseSelect()

    def CheckType(self, t):
        return self.t == t

    def GetTypeName(self):
        return {Ttexture: "Material", Tpolygonselection: "Polygon Selection"}.get(self.t, "Tag")

    def GetBaseSelect(self):
        return self.sel


class CPolygon:
    def __init__(self, a, b, c, d):
        self.a, self.b, self.c, self.d = a, b, c, d


class Obj(BaseList2D):
    def __init__(self, name, polys=0, kind=None):
        super().__init__()
        self.name, self.tags, self.children = name, [], []
        self.polys, self.kind = polys, kind or Opolygon

    def CheckType(self, t):
        return self.kind == t

    def GetType(self):
        return self.kind

    def GetPolygonCount(self):
        if self.kind != Opolygon:  # real C4D: only PolygonObjects have this
            raise AttributeError("'c4d.InstanceObject' object has no attribute 'GetPolygonCount'")
        return self.polys

    def GetTypeName(self):
        return {Opolygon: "Polygon", Oinstance: "Instance", Osds: "Subdivision Surface", Onull: "Null",
                Osymmetry: "Symmetry"}.get(self.kind, "Object")

    def GetPointCount(self):
        if self.kind != Opolygon:
            raise AttributeError("no GetPointCount")
        return getattr(self, "points", 0)

    def GetAllPolygons(self):
        if self.kind != Opolygon:
            raise AttributeError("no GetAllPolygons")
        t = getattr(self, "tris", 0)
        return [CPolygon(0, 1, 2, 2) if k < t else CPolygon(0, 1, 2, 3) for k in range(self.polys)]

    def GetTags(self):
        return self.tags

    def MakeTag(self, t):
        tag = Tag(t)
        self.tags.append(tag)
        return tag

    def GetDown(self):
        for a, b in zip(self.children, self.children[1:] + [None]):
            a._next = b
        return self.children[0] if self.children else None


class Doc:
    def __init__(self):
        self.mats, self.objs, self.undo = [], [], []

    def _link(self, lst):
        for a, b in zip(lst, lst[1:] + [None]):
            a._next = b

    def GetFirstMaterial(self):
        self._link(self.mats)
        return self.mats[0] if self.mats else None

    def GetFirstObject(self):
        self._link(self.objs)
        return self.objs[0] if self.objs else None

    def InsertMaterial(self, m):
        self.mats.insert(0, m)

    def StartUndo(self):
        self.undo.append("start")

    def EndUndo(self):
        self.undo.append("end")

    def AddUndo(self, t, o):
        self.undo.append(t)


class Plugin:
    def __init__(self, name, i):
        self.n, self.i = name, i

    def GetName(self):
        return self.n

    def GetID(self):
        return self.i


class plugins:
    LIST = [Plugin("Material", 5703), Plugin("RS Standard Material", 1036224), Plugin("V-Ray Material", VRAY_ID)]

    @staticmethod
    def FilterPluginList(kind, sort):
        return plugins.LIST


class documents:
    MERGED = []
    ACTIVE = None

    @staticmethod
    def GetActiveDocument():
        return documents.ACTIVE

    @staticmethod
    def MergeDocument(doc, path, flags):
        documents.MERGED.append(path)
        return True


class gui:
    @staticmethod
    def MessageDialog(m):
        EVENTS.append(("dialog", m))


class storage:
    @staticmethod
    def LoadDialog(title=""):
        return os.environ.get("MOCK_PICK", "")


def GetC4DVersion():
    return 2025200


def EventAdd():
    EVENTS.append("EventAdd")
