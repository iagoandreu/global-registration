"""Global Registration - all the working code. RE-IMPORTED ON EVERY COMMAND EVENT.

Because of that reload, nothing may keep state in a module global between events.

WHAT THIS DOES
    Aligns a moving entity onto a fixed one by shape alone - no landmarks, no
    common coordinate system - and carries any number of "move along" entities
    with it on the same transform, so a plate stays where it was put relative to
    the bone it was designed on.

    Mesh bodies and solids are interchangeable throughout. Both are read as
    triangles: a mesh body has them already, a solid is tessellated. Fixed and
    moving may be one of each.

WHERE THE WORK HAPPENS
    Reading the geometry and applying the transform happen here. The registration
    itself is numpy and scipy, which Fusion's Python does not have, so it runs in
    py -3.10 through gr_engine.py - the same split Mesh to Part uses.

THE TRANSFORM IS APPLIED ONCE, TO EVERYTHING, AS ONE FEATURE
    Moving the bodies in separate move features would put separate entries in the
    timeline, and rolling back one of them would take the assembly apart. One
    ObjectCollection, one MoveFeature, one thing to undo.
"""

import json
import math
import os
import subprocess
import traceback

import adsk.core
import adsk.fusion

ADDIN_DIR = os.path.dirname(os.path.realpath(__file__))
RES_DIR = os.path.join(ADDIN_DIR, 'resources', 'GlobalRegistration')
LOG_PATH = os.path.join(ADDIN_DIR, 'GlobalRegistration.log')
SETTINGS = os.path.join(ADDIN_DIR, 'last_settings.json')
ENGINE = os.path.join(ADDIN_DIR, 'gr_engine.py')
WORK = os.path.join(ADDIN_DIR, 'devjobs')

CMD_ID = 'GlobalRegistrationRun'
CMD_NAME = 'Global Registration'

CM = 10.0          # internal cm -> mm
MM = 0.1           # mm -> internal cm
NO_WINDOW = 0x08000000 if os.name == 'nt' else 0
# Fusion's embedded Python sets PYTHONHOME/PYTHONPATH; an external interpreter
# inheriting them dies at startup (macOS), so launch it without them.
EXT_ENV = {k: v for k, v in os.environ.items()
           if not (k.startswith('PYTHON') or k == '__PYVENV_LAUNCHER__')}

VERSION = '1.0.0'

GC_MODES = [
    ('auto', 'Volume if closed, else surface'),
    ('volume', 'Volume centroid'),
    ('surface', 'Surface (area-weighted) centroid'),
]

METRICS = [
    ('plane', 'Point to plane (faster, default)'),
    ('point', 'Point to point'),
]

DEFAULTS = {
    'samplePoints': 40000,
    'fixedPoints': 120000,
    'iterations': 60,
    'overlap': 100.0,          # %
    'maxDistance': 0.0,        # mm, 0 = no limit
    'tolerance': 0.0001,       # mm
    'gcMode': 0,
    'metric': 0,
    'principalAxes': True,
    'keepOriginals': False,
    'preview': False,
}


def log(msg):
    try:
        with open(LOG_PATH, 'a', encoding='utf-8') as fh:
            fh.write('%s\n' % msg)
    except Exception:
        pass


def short_error(tb):
    for line in reversed(tb.strip().splitlines()):
        line = line.strip()
        if line and not line.startswith(('File "', 'Traceback', '^', '~')):
            return line
    return tb.strip().splitlines()[-1]


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS, encoding='utf-8') as fh:
            s.update(json.load(fh))
    except Exception:
        pass
    return s


def save_settings(s):
    try:
        with open(SETTINGS, 'w', encoding='utf-8') as fh:
            json.dump(s, fh, indent=2)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# finding a Python that has numpy and scipy
# --------------------------------------------------------------------------- #

_PYTHON = None


def find_python():
    override = os.environ.get('GLOBALREG_PYTHON') or os.environ.get('MESHTOPART_PYTHON')
    cands = []
    if override:
        cands.append([override])
    txt = os.path.join(ADDIN_DIR, 'python_path.txt')
    if os.path.exists(txt):
        try:
            with open(txt, encoding='utf-8') as fh:
                line = fh.read().strip()
            if line:
                cands.append([line])
        except Exception:
            pass
    local = os.environ.get('LOCALAPPDATA', '')
    for v in ('313', '312', '311', '310', '39'):
        cands.append([os.path.join(local, 'Programs', 'Python', 'Python%s' % v,
                                   'python.exe')])
    cands.append(['py', '-3.10'])
    cands.append(['python'])
    for c in cands:
        try:
            r = subprocess.run(c + ['-c', 'import numpy, scipy'],
                               capture_output=True, timeout=60,
                               creationflags=NO_WINDOW, env=EXT_ENV)
            if r.returncode == 0:
                return c
        except Exception:
            continue
    return None


def python_cmd():
    global _PYTHON
    if _PYTHON is None:
        _PYTHON = find_python() or []
    return list(_PYTHON)


# --------------------------------------------------------------------------- #
# reading an entity as triangles - mesh or solid, it does not matter
# --------------------------------------------------------------------------- #

def body_mesh(body):
    """A TriangleMesh for a solid, or the PolygonMesh of a mesh body.

    A solid's display mesh only exists once it has been DISPLAYED; on a hidden
    body, or one built a moment ago, bestMesh raises
    "InternalValidationError : count > 0". Hence the calculator fallback, with
    tolerances tied to the body's own size - a tight tolerance with no side or
    aspect limit has taken this Fusion down before.
    """
    mesh_body = adsk.fusion.MeshBody.cast(body)
    if mesh_body:
        pm = mesh_body.mesh
        if pm and pm.triangleCount > 0 and pm.quadCount == 0 and pm.polygonCount == 0:
            return list(pm.nodeCoordinatesAsDouble), list(pm.triangleNodeIndices)
        dm = mesh_body.displayMesh
        return list(dm.nodeCoordinatesAsDouble), list(dm.nodeIndices)

    mm = body.meshManager
    tm = None
    try:
        meshes = mm.displayMeshes
        if meshes.count > 0:
            tm = meshes.bestMesh
    except Exception:
        tm = None
    if tm is None:
        bb = body.boundingBox
        diag = bb.minPoint.distanceTo(bb.maxPoint) or 1.0
        calc = mm.createMeshCalculator()
        calc.surfaceTolerance = max(diag / 2000.0, 1.0e-4)
        calc.maxSideLength = diag / 20.0
        calc.maxAspectRatio = 10.0
        tm = calc.calculate()
    return list(tm.nodeCoordinatesAsDouble), list(tm.nodeIndices)


def entity_label(e):
    try:
        return e.name
    except Exception:
        return e.objectType


def selected(sel_input):
    return [sel_input.selection(i).entity for i in range(sel_input.selectionCount)]


# --------------------------------------------------------------------------- #
# running the engine
# --------------------------------------------------------------------------- #

def run_engine(fixed, moving, params, timeout=1800):
    os.makedirs(WORK, exist_ok=True)
    jp = os.path.join(WORK, 'reg_job.json')
    op = os.path.join(WORK, 'reg_out.json')
    job = dict(params)
    job['fixed'] = {'coords': fixed[0], 'idx': fixed[1]}
    job['moving'] = {'coords': moving[0], 'idx': moving[1]}
    with open(jp, 'w', encoding='utf-8') as fh:
        json.dump(job, fh)
    if os.path.exists(op):
        os.remove(op)
    exe = python_cmd()
    if not exe:
        raise RuntimeError(
            'No Python with numpy and scipy was found. Set the GLOBALREG_PYTHON '
            'environment variable, or put the full path to the interpreter in '
            'python_path.txt next to the add-in.')
    r = subprocess.run(exe + [ENGINE, jp, op], capture_output=True, text=True,
                       timeout=timeout, creationflags=NO_WINDOW, env=EXT_ENV)
    if not os.path.exists(op):
        raise RuntimeError('the registration engine produced nothing (rc=%s)\n%s\n%s'
                           % (r.returncode, r.stdout[-800:], r.stderr[-800:]))
    with open(op, encoding='utf-8') as fh:
        res = json.load(fh)
    if not res.get('ok'):
        raise RuntimeError('the registration engine failed:\n%s'
                           % res.get('error', '')[-1200:])
    return res


def matrix_from(rows):
    """A 4x4 nested list -> Matrix3D, and CHECKED against Fusion's own arithmetic.

    setWithArray takes sixteen numbers and the documentation does not say whether
    it reads them by row or by column. Getting that wrong silently applies the
    transpose - a plausible-looking rotation in the wrong direction - so the
    matrix is built the unambiguous way instead: a transform p -> R p + t IS the
    coordinate system whose origin is t and whose axes are the columns of R.

    Then it is verified. Three points are pushed through Fusion's own
    Point3D.transformBy and compared against R p + t computed here; a disagreement
    raises rather than moves the body. A registration that lands the bone
    somewhere wrong is worse than one that refuses.
    """
    R = [[float(rows[i][j]) for j in range(3)] for i in range(3)]
    t = [float(rows[i][3]) for i in range(3)]
    m = adsk.core.Matrix3D.create()
    ok = m.setWithCoordinateSystem(
        adsk.core.Point3D.create(t[0], t[1], t[2]),
        adsk.core.Vector3D.create(R[0][0], R[1][0], R[2][0]),
        adsk.core.Vector3D.create(R[0][1], R[1][1], R[2][1]),
        adsk.core.Vector3D.create(R[0][2], R[1][2], R[2][2]))
    if not ok:
        raise RuntimeError('Fusion refused the transform matrix; the rotation may '
                           'not be orthogonal')

    for probe in ((1.0, 0.0, 0.0), (0.0, 2.5, 0.0), (-3.0, 1.0, 7.0)):
        p = adsk.core.Point3D.create(*probe)
        p.transformBy(m)
        want = [sum(R[i][k] * probe[k] for k in range(3)) + t[i] for i in range(3)]
        got = (p.x, p.y, p.z)
        if max(abs(a - b) for a, b in zip(want, got)) > 1.0e-9:
            raise RuntimeError(
                'the transform Fusion built does not match the one computed: '
                '%s became %s, expected %s. Refusing to move anything.'
                % (probe, [round(v, 6) for v in got],
                   [round(v, 6) for v in want]))
    return m


# --------------------------------------------------------------------------- #
# applying it
# --------------------------------------------------------------------------- #

def probe_point(e):
    """A point on the entity that a rigid transform moves EXACTLY, read LIVE.

    Two requirements, and the first version met only one of them.

    Exact: the point has to be affine-covariant, so a bounding box centre is out.
    The box is axis-aligned, so a rotation moves its centre somewhere else
    entirely and a check built on it calls a healthy move a failure.

    Live: it has to come from the body's own geometry, not from a rendering.
    The first version read the display mesh, which is cached - after a move
    feature it handed back the OLD centroid and the check reported a plate that
    had moved perfectly as "DID NOT MOVE by 1311 mm". A solid's centre of mass
    and a mesh body's own node list are both real geometry and are recomputed.
    """
    mb = adsk.fusion.MeshBody.cast(e)
    if mb:
        try:
            pm = mb.mesh or mb.displayMesh
            co = pm.nodeCoordinatesAsDouble
            n = len(co) // 3
            return (sum(co[0::3]) / n, sum(co[1::3]) / n, sum(co[2::3]) / n)
        except Exception:
            pass
    body = adsk.fusion.BRepBody.cast(e)
    if body:
        try:
            if body.isSolid:
                c = body.physicalProperties.centerOfMass
                if c:
                    return (c.x, c.y, c.z)
        except Exception:
            pass
        try:                            # a surface body has no mass; use its mesh
            co, _i = body_mesh(body)
            n = len(co) // 3
            return (sum(co[0::3]) / n, sum(co[1::3]) / n, sum(co[2::3]) / n)
        except Exception:
            pass
    for attr in ('geometry', 'worldGeometry'):
        g = getattr(e, attr, None)
        if g is None:
            continue
        o = getattr(g, 'origin', None)
        if o is not None:
            return (o.x, o.y, o.z)
        if hasattr(g, 'x'):
            return (g.x, g.y, g.z)
    occ = adsk.fusion.Occurrence.cast(e)
    if occ:
        t = occ.transform2.translation
        return (t.x, t.y, t.z)
    return None


def refetch(design, e, token, name):
    """The same entity after a feature has rebuilt it.

    A move feature in a parametric design replaces the body, so the reference
    held before it is stale. The token usually survives; when it does not, the
    name does, and measuring the wrong object is worse than measuring a
    namesake - so the name search is restricted to the same component.
    """
    if token:
        try:
            found = design.findEntityByToken(token)
            if found and len(found):
                return found[0]
        except Exception:
            pass
    try:
        comp = e.parentComponent
        for coll in (comp.bRepBodies, comp.meshBodies):
            for cand in coll:
                if cand.name == name:
                    return cand
    except Exception:
        pass
    return e


def _kind(e):
    if adsk.fusion.MeshBody.cast(e):
        return 'mesh'
    if adsk.fusion.BRepBody.cast(e):
        return 'brep'
    if adsk.fusion.Occurrence.cast(e):
        return 'occurrence'
    return 'other'


ORIGINAL_SUFFIX = ' (original)'
REGISTERED_SUFFIX = ' (registered)'


def duplicate_for_registration(design, entities):
    """Copy each entity, so the registration can move the copy and leave the
    original where it is.

    The copy is what MOVES and takes " (registered)"; the entity you selected
    stays put and takes " (original)". That way anything already referencing the
    thing you selected keeps referencing something that has not moved, and the
    aligned version arrives as new geometry rather than as a silent edit to old
    geometry.

    Returns (to_move, notes). Entities that cannot be copied are passed through
    unchanged and moved directly, with a note saying so - which is better than
    refusing the whole operation over one selection.
    """
    to_move = []
    notes = []
    for e in entities:
        occ = adsk.fusion.Occurrence.cast(e)
        base_name = entity_label(e)
        try:
            if occ:
                # a second instance of the same component, left at the old place
                comp = occ.sourceComponent if hasattr(occ, 'sourceComponent') \
                    else design.rootComponent
                keeper = comp.occurrences.addExistingComponent(
                    occ.component, occ.transform2)
                _rename(keeper, base_name + ORIGINAL_SUFFIX)
                _rename(occ, base_name + REGISTERED_SUFFIX)
                to_move.append(occ)
                notes.append('%s duplicated; the copy keeps the old place'
                             % base_name)
                continue
            copy = e.copyToComponent(e.parentComponent)
            if copy is None:
                raise RuntimeError('copyToComponent returned nothing')
            _rename(e, base_name + ORIGINAL_SUFFIX)
            _rename(copy, base_name + REGISTERED_SUFFIX)
            to_move.append(copy)
            notes.append('%s duplicated' % base_name)
        except Exception:
            to_move.append(e)
            notes.append('%s could NOT be duplicated (%s) - it is being moved '
                         'itself' % (base_name,
                                     short_error(traceback.format_exc())))
    return to_move, notes


def _rename(e, name):
    try:
        e.name = name
    except Exception:
        pass


def apply_transform(design, entities, matrix):
    """Move everything by one matrix, in as few features as the API allows.

    THE COLLECTION MAY NOT BE MIXED. Measured in this Fusion: a mesh body and a
    B-Rep body in one ObjectCollection moves the mesh 50 mm, leaves the solid
    exactly where it was, and reports success from BOTH defineAsFreeMove and
    moveFeatures.add. No exception, no warning. That is how a plate stayed behind
    while the two bones aligned. The documentation only says B-Rep bodies and
    faces may not be mixed; it does not mention meshes at all.

    A B-REP BODY INSIDE A BASEFEATURE IS A SEPARATE CASE. Moved plainly it raises
    "Some input argument is invalid" and does not move. It works only with
    targetBaseFeature set and the base feature's edit reopened - which matters
    here because bodies produced by Mesh to Part live in base features.

    CONSTRUCTION GEOMETRY CANNOT BE MOVED AT ALL in a parametric design: the move
    feature refuses it with "Environment is not supported". It is not a bug to
    work around - construction geometry is defined by what it references, so it
    follows when those move. It is reported rather than silently skipped.

    So: one feature per (component, kind, owning base feature), occurrences
    composed onto their own placement, and every entity checked afterwards.
    """
    groups = {}
    occs = []
    order = []
    for e in entities:
        k = _kind(e)
        if k == 'occurrence':
            occs.append(e)
            continue
        base = None
        if k == 'brep':
            try:
                base = e.baseFeature
            except Exception:
                base = None
        comp = getattr(e, 'parentComponent', None) or design.rootComponent
        key = (comp.entityToken if hasattr(comp, 'entityToken') else id(comp),
               k, base.entityToken if base else None)
        if key not in groups:
            groups[key] = {'comp': comp, 'kind': k, 'base': base, 'ents': []}
            order.append(key)
        groups[key]['ents'].append(e)

    tokens = {}
    names = {}
    for e in entities:
        try:
            tokens[id(e)] = e.entityToken
        except Exception:
            tokens[id(e)] = None
        names[id(e)] = entity_label(e)
    before = {id(e): probe_point(e) for e in entities}
    notes = []

    for key in order:
        g = groups[key]
        col = adsk.core.ObjectCollection.create()
        for e in g['ents']:
            col.add(e)
        label = '%d %s' % (len(g['ents']), g['kind'])
        try:
            mi = g['comp'].features.moveFeatures.createInput2(col)
            base = g['base']
            if base is not None:
                mi.targetBaseFeature = base
                base.startEdit()
            try:
                if not mi.defineAsFreeMove(matrix):
                    raise RuntimeError('defineAsFreeMove refused the matrix')
                g['comp'].features.moveFeatures.add(mi)
            finally:
                if base is not None:
                    base.finishEdit()
            notes.append('move feature over %s%s'
                         % (label, ' (inside a base feature)' if base else ''))
        except Exception:
            notes.append('%s could NOT be moved: %s'
                         % (label, short_error(traceback.format_exc())))

    for occ in occs:
        try:
            t = occ.transform2
            t.transformBy(matrix)
            occ.transform2 = t
            notes.append('occurrence "%s" transform composed' % occ.name)
        except Exception:
            notes.append('occurrence "%s" could NOT be moved: %s'
                         % (occ.name, short_error(traceback.format_exc())))

    adsk.doEvents()

    # ---- did each of them actually move, and to the right place? --------- #
    checks = []
    for e in entities:
        b = before.get(id(e))
        cur = refetch(design, e, tokens.get(id(e)), names.get(id(e)))
        a = probe_point(cur)
        row = {'entity': entity_label(cur), 'kind': _kind(cur)}
        if b is None or a is None:
            row['status'] = 'not measurable'
        else:
            q = adsk.core.Point3D.create(b[0], b[1], b[2])
            q.transformBy(matrix)
            want = (q.x, q.y, q.z)
            err = max(abs(a[i] - want[i]) for i in range(3)) * CM
            asked = max(abs(want[i] - b[i]) for i in range(3)) * CM
            row['error_mm'] = round(err, 5)
            row['asked_mm'] = round(asked, 4)
            row['status'] = 'ok' if err < 1.0e-3 else (
                'DID NOT MOVE' if err > asked * 0.5 else 'moved wrongly')
        checks.append(row)
    return notes, checks


# --------------------------------------------------------------------------- #
# the registration, end to end
# --------------------------------------------------------------------------- #

def params_from(o):
    return {
        'sample_points': int(o['sample_points']),
        'fixed_points': int(o['fixed_points']),
        'iterations': int(o['iterations']),
        'overlap': max(0.05, min(1.0, float(o['overlap']) / 100.0)),
        'max_distance_mm': float(o['max_distance_mm']),
        'tolerance_mm': float(o['tolerance_mm']),
        'gc': o['gc'],
        'metric': o['metric'],
        'principal_axes': bool(o['principal_axes']),
    }


def register(app, fixed, moving, along, o, step=None):
    des = adsk.fusion.Design.cast(app.activeProduct)

    def say(m):
        log(m)
        if step:
            step(m)

    say('Reading %s' % entity_label(fixed))
    fx = body_mesh(fixed)
    say('Reading %s' % entity_label(moving))
    mv = body_mesh(moving)
    say('Registering (%d -> %d triangles)'
        % (len(mv[1]) // 3, len(fx[1]) // 3))
    res = run_engine(fx, mv, params_from(o))

    if o.get('apply', True):
        matrix = matrix_from(res['matrix'])
        targets = [moving] + list(along)
        if o.get('keep_originals'):
            say('Duplicating, so the originals can stay where they are')
            targets, dup_notes = duplicate_for_registration(des, targets)
            res['duplicated'] = dup_notes
        say('Applying the transform')
        notes, checks = apply_transform(des, targets, matrix)
        res['applied'] = notes
        res['checks'] = checks
    else:
        res['applied'] = []
    res['fixed'] = entity_label(fixed)
    res['moving'] = entity_label(moving)
    res['along'] = [entity_label(a) for a in along]
    return res


def format_report(res):
    L = []
    L.append('%s  ->  %s' % (res['moving'], res['fixed']))
    L.append('')
    L.append('CENTRE OF GRAVITY')
    L.append('  fixed   %s   %.3f, %.3f, %.3f mm'
             % (res['gc_kind']['fixed'], *res['gc_fixed_mm']))
    L.append('  moving  %s   %.3f, %.3f, %.3f mm'
             % (res['gc_kind']['moving'], *res['gc_moving_mm']))
    L.append('')
    L.append('REGISTRATION')
    L.append('  seed            %s' % res['seed'])
    L.append('  iterations      %d, %d correspondences'
             % (res['iterations'], res['pairs']))
    L.append('  points          %d moving against %d fixed'
             % (res['moving_points'], res['fixed_points']))
    L.append('  rotation        %.4f deg' % res['rotation_deg'])
    L.append('  translation     %.3f, %.3f, %.3f mm' % tuple(res['translation_mm']))
    L.append('')
    b, a = res['before'], res['after']
    L.append('DEVIATION, moving surface to fixed surface')
    L.append('  before   rms %9.4f   p95 %9.4f   max %9.4f mm'
             % (b['rms_mm'], b['p95_mm'], b['max_mm']))
    L.append('  after    rms %9.4f   p95 %9.4f   max %9.4f mm'
             % (a['rms_mm'], a['p95_mm'], a['max_mm']))
    if 'plane_rms_mm' in a:
        L.append('  after, measured to the tangent plane rather than to the '
                 'nearest sample point:')
        L.append('           rms %9.4f   p95 %9.4f   max %9.4f mm'
                 % (a['plane_rms_mm'], a['plane_p95_mm'], a['plane_max_mm']))
    L.append('  point-to-point cannot read below %.4f mm here: that is half the '
             'spacing' % res['sampling_floor_mm'])
    L.append('  of the fixed point cloud, and a perfect alignment still reports it.')
    L.append('')
    if res.get('duplicated'):
        L.append('DUPLICATED - the originals keep their place')
        for m in res['duplicated']:
            L.append('  %s' % m)
        L.append('  what moved is named "%s"; what stayed is "%s"'
                 % (REGISTERED_SUFFIX.strip(), ORIGINAL_SUFFIX.strip()))
        L.append('')
    if res.get('applied') or res.get('checks'):
        L.append('APPLIED')
        for m in res.get('applied', []):
            L.append('  %s' % m)
        bad = [c for c in res.get('checks', []) if c.get('status') != 'ok']
        L.append('')
        L.append('  every entity checked where it actually ended up:')
        for c in res.get('checks', []):
            if 'error_mm' in c:
                L.append('    %-28s %-10s %s (off by %.5f mm)'
                         % (c['entity'][:28], c['kind'], c['status'],
                            c['error_mm']))
            else:
                L.append('    %-28s %-10s %s'
                         % (c['entity'][:28], c['kind'], c['status']))
        if bad:
            L.append('')
            L.append('  *** %d entit%s did not end up where the transform says.'
                     % (len(bad), 'y' if len(bad) == 1 else 'ies'))
            L.append('  Construction geometry cannot be moved by a move feature '
                     'in a parametric')
            L.append('  design; it follows whatever defines it. For anything '
                     'else, undo and report this.')
    else:
        L.append('NOT APPLIED - the transform was computed only.')
    L.append('')
    L.append('engine %.1f s   GlobalRegistration %s' % (res['secs'], VERSION))
    return '\n'.join(L)


# --------------------------------------------------------------------------- #
# dialog
# --------------------------------------------------------------------------- #

def _esc(t):
    return str(t).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _rows(pairs):
    out = ['<table cellpadding="0" cellspacing="0">']
    for k, v in pairs:
        out.append('<tr><td width="150"><b>%s</b></td><td>%s</td></tr>'
                   % (_esc(k), v if k == '' else _esc(v)))
    out.append('</table>')
    return ''.join(out)


def on_created(app, cmd):
    s = load_settings()
    cmd.okButtonText = 'Register'
    cmd.isRepeatable = False
    inputs = cmd.commandInputs

    # Mesh, solid and surface on BOTH sides, and freely mixed: the registration
    # reads everything as triangles, so a mesh may be fixed and a solid moving.
    for cid, name, prompt in (
            ('selFixed', 'Fixed entity', 'The body to stay where it is - mesh '
                                         'or solid'),
            ('selMoving', 'Moving entity', 'The body to be aligned onto it - '
                                           'mesh or solid')):
        si = inputs.addSelectionInput(cid, name, prompt)
        for f in ('SolidBodies', 'MeshBodies', 'SurfaceBodies'):
            si.addSelectionFilter(f)
        si.setSelectionLimits(0, 1)

    sa = inputs.addSelectionInput('selAlong', 'Move along',
                                  'Anything that must travel with the moving '
                                  'entity - plates, guides, sketches, whole '
                                  'components')
    for f in ('SolidBodies', 'MeshBodies', 'SurfaceBodies', 'Occurrences',
              'Sketches', 'ConstructionPlanes', 'ConstructionLines',
              'ConstructionPoints'):
        sa.addSelectionFilter(f)
    sa.setSelectionLimits(0, 0)

    g = inputs.addGroupCommandInput('grpInit', 'Initial alignment').children
    gc = g.addDropDownCommandInput('gcMode', 'Centre of gravity',
                                   adsk.core.DropDownStyles.TextListDropDownStyle)
    for i, (_k, lab) in enumerate(GC_MODES):
        gc.listItems.add(lab, i == int(s['gcMode']))
    g.addBoolValueInput('principalAxes', 'Also try the principal axes', True, '',
                        bool(s['principalAxes']))

    g2 = inputs.addGroupCommandInput('grpIcp', 'Registration').children
    mt = g2.addDropDownCommandInput('metric', 'Metric',
                                    adsk.core.DropDownStyles.TextListDropDownStyle)
    for i, (_k, lab) in enumerate(METRICS):
        mt.listItems.add(lab, i == int(s['metric']))
    g2.addIntegerSpinnerCommandInput('iterations', 'Max iterations', 1, 500, 5,
                                     int(s['iterations']))
    g2.addIntegerSpinnerCommandInput('samplePoints', 'Sample points (moving)',
                                     500, 500000, 5000, int(s['samplePoints']))
    g2.addIntegerSpinnerCommandInput('fixedPoints', 'Sample points (fixed)',
                                     1000, 2000000, 10000, int(s['fixedPoints']))
    g2.addFloatSpinnerCommandInput('overlap', 'Overlap used', '', 5.0, 100.0, 5.0,
                                   float(s['overlap']))
    g2.addValueInput('maxDistance', 'Reject pairs beyond (0 = no limit)', 'mm',
                     adsk.core.ValueInput.createByReal(
                         float(s['maxDistance']) * MM))
    g2.addValueInput('tolerance', 'Converged when rms changes less than', 'mm',
                     adsk.core.ValueInput.createByReal(
                         float(s['tolerance']) * MM))

    inputs.addBoolValueInput('applyIt', 'Apply the transform', True, '', True)
    inputs.addBoolValueInput('keepOriginals', 'Keep the originals where they are',
                             True, '', bool(s.get('keepOriginals', False)))

    info = inputs.addTextBoxCommandInput('info', '', '', 10, True)
    info.isFullWidth = True
    refresh(inputs)


def refresh(inputs):
    inputs.itemById('keepOriginals').isVisible = inputs.itemById('applyIt').value
    fx = selected(inputs.itemById('selFixed'))
    mv = selected(inputs.itemById('selMoving'))
    al = selected(inputs.itemById('selAlong'))
    pairs = []
    if not fx or not mv:
        pairs.append(('', 'Select the fixed entity and the moving entity. '
                          'Meshes and solids may be mixed.'))
    else:
        if fx[0] == mv[0]:
            pairs.append(('', 'The fixed and moving entities are the same body.'))
        pairs.append(('fixed', entity_label(fx[0])))
        pairs.append(('moving', entity_label(mv[0])))
        if al:
            pairs.append(('move along', ', '.join(entity_label(a) for a in al)))
        pairs.append(('', '&nbsp;'))
        pairs.append(('', 'The centre of gravity is matched first, then the '
                          'principal axes are tried in all four orientations, '
                          'and the best of them is refined by ICP. The report '
                          'gives the deviation before and after.'))
        con = [a for a in al if _kind(a) == 'other'
               and 'Construction' in a.objectType]
        if con:
            pairs.append(('', '<b>Construction geometry cannot be moved by a '
                              'move feature in a parametric design.</b> It is '
                              'defined by what it references and follows that. '
                              'The report will say so per entity rather than '
                              'claim it moved.'))
    inputs.itemById('info').formattedText = _rows(pairs)


def on_input_changed(app, inputs, changed_id):
    refresh(inputs)


def on_validate(inputs):
    fx = selected(inputs.itemById('selFixed'))
    mv = selected(inputs.itemById('selMoving'))
    return bool(fx and mv and fx[0] != mv[0])


def options_from(inputs):
    return {
        'sample_points': inputs.itemById('samplePoints').value,
        'fixed_points': inputs.itemById('fixedPoints').value,
        'iterations': inputs.itemById('iterations').value,
        'overlap': inputs.itemById('overlap').value,
        'max_distance_mm': inputs.itemById('maxDistance').value * CM,
        'tolerance_mm': inputs.itemById('tolerance').value * CM,
        'gc': GC_MODES[inputs.itemById('gcMode').selectedItem.index][0],
        'metric': METRICS[inputs.itemById('metric').selectedItem.index][0],
        'principal_axes': inputs.itemById('principalAxes').value,
        'apply': inputs.itemById('applyIt').value,
        'keep_originals': inputs.itemById('keepOriginals').value,
    }


def settings_from(inputs):
    return {
        'samplePoints': inputs.itemById('samplePoints').value,
        'fixedPoints': inputs.itemById('fixedPoints').value,
        'iterations': inputs.itemById('iterations').value,
        'overlap': inputs.itemById('overlap').value,
        'maxDistance': inputs.itemById('maxDistance').value * CM,
        'tolerance': inputs.itemById('tolerance').value * CM,
        'gcMode': inputs.itemById('gcMode').selectedItem.index,
        'metric': inputs.itemById('metric').selectedItem.index,
        'principalAxes': inputs.itemById('principalAxes').value,
        'keepOriginals': inputs.itemById('keepOriginals').value,
    }


def on_execute(app, ui, inputs):
    o = options_from(inputs)
    save_settings(settings_from(inputs))
    fixed = selected(inputs.itemById('selFixed'))[0]
    moving = selected(inputs.itemById('selMoving'))[0]
    along = selected(inputs.itemById('selAlong'))
    prog = ui.createProgressDialog()
    prog.isCancelButtonShown = False
    prog.show('Global Registration', 'Starting', 0, 4)
    n = [0]

    def step(msg):
        n[0] = min(n[0] + 1, 4)
        prog.progressValue = n[0]
        prog.message = msg
        adsk.doEvents()

    try:
        res = register(app, fixed, moving, along, o, step)
    finally:
        prog.hide()
    text = format_report(res)
    log(text)
    ui.messageBox(text, 'Global Registration')
    return res


def on_destroy(app):
    pass


# --------------------------------------------------------------------------- #
# toolbar
# --------------------------------------------------------------------------- #

TOOLTIP = ('Align one body onto another by shape alone.\n\n'
           'Matches the centre of gravity, tries the principal axes in all four '
           'orientations, then refines with ICP. Any number of "move along" '
           'entities travel with the moving body on the same transform. Meshes '
           'and solids are interchangeable. Reports the deviation before and '
           'after.')

PANELS = ['SolidModifyPanel', 'ParaMeshModifyPanel']


def _install_native(app, ui, created_handler_factory):
    old = ui.commandDefinitions.itemById(CMD_ID)
    if old:
        old.deleteMe()
    folder = RES_DIR if os.path.isdir(RES_DIR) else ''
    cmd_def = ui.commandDefinitions.addButtonDefinition(CMD_ID, CMD_NAME, TOOLTIP,
                                                        folder)
    cmd_def.commandCreated.add(created_handler_factory())
    placed = []
    for pid in PANELS:
        panel = ui.allToolbarPanels.itemById(pid)
        if panel and not panel.controls.itemById(CMD_ID):
            panel.controls.addCommand(cmd_def)
            placed.append(pid)
    return placed


def _uninstall_native(ui):
    for pid in PANELS:
        panel = ui.allToolbarPanels.itemById(pid)
        if panel:
            c = panel.controls.itemById(CMD_ID)
            if c:
                c.deleteMe()
    d = ui.commandDefinitions.itemById(CMD_ID)
    if d:
        d.deleteMe()


# --------------------------------------------------------------------------- #
# dev bridge
# --------------------------------------------------------------------------- #

def all_bodies(des):
    out = []
    for occ in des.rootComponent.allOccurrences:
        for b in occ.component.bRepBodies:
            out.append(b.createForAssemblyContext(occ) if b.assemblyContext is None
                       else b)
        for b in occ.component.meshBodies:
            out.append(b)
    for b in des.rootComponent.bRepBodies:
        out.append(b)
    for b in des.rootComponent.meshBodies:
        out.append(b)
    return out


def find_body(des, name):
    for b in all_bodies(des):
        if b.name == name:
            return b
    raise RuntimeError('no body named %r' % name)


def dev_ping(app, job):
    des = adsk.fusion.Design.cast(app.activeProduct)
    return {'version': VERSION, 'document': app.activeDocument.name,
            'python': python_cmd(),
            'bodies': [{'name': b.name,
                        'kind': 'mesh' if adsk.fusion.MeshBody.cast(b) else 'solid'}
                       for b in all_bodies(des)]}


def dev_register(app, job):
    des = adsk.fusion.Design.cast(app.activeProduct)
    fixed = find_body(des, job['fixed'])
    moving = find_body(des, job['moving'])
    along = [find_body(des, n) for n in job.get('along', [])]
    o = {'sample_points': job.get('sample_points', 40000),
         'fixed_points': job.get('fixed_points', 120000),
         'iterations': job.get('iterations', 60),
         'overlap': job.get('overlap', 100.0),
         'max_distance_mm': job.get('max_distance_mm', 0.0),
         'tolerance_mm': job.get('tolerance_mm', 0.0001),
         'gc': job.get('gc', 'auto'),
         'metric': job.get('metric', 'plane'),
         'principal_axes': job.get('principal_axes', True),
         'apply': job.get('apply', True),
         'keep_originals': job.get('keep_originals', False)}
    res = register(app, fixed, moving, along, o)
    res['text'] = format_report(res)
    return res


def dev_cleanup_probes(app, job):
    """Remove anything the probes left behind, by name."""
    des = adsk.fusion.Design.cast(app.activeProduct)
    comp = des.rootComponent
    # Names first, then delete one at a time and look the next one up again:
    # deleting a body invalidates every other proxy held from the collection, and
    # even reading .name off one afterwards raises "refers to a deleted Object".
    names = []
    for b in list(comp.bRepBodies) + list(comp.meshBodies):
        if b.name.startswith(('probe_', 'grtest_', 'grkeep_')):
            names.append(b.name)
    removed = []
    for nm in names:
        done = False
        for coll in (comp.bRepBodies, comp.meshBodies):
            # MeshBodies has no itemByName, so scan; the list is short
            b = None
            for cand in coll:
                if cand.name == nm:
                    b = cand
                    break
            if b:
                try:
                    b.deleteMe()
                    removed.append(nm)
                except Exception:
                    # a body copied into a base feature sometimes refuses to go
                    # on its own; taking the base feature takes the body with it
                    gone = False
                    try:
                        bf = getattr(b, 'baseFeature', None)
                        if bf:
                            bf.deleteMe()
                            gone = True
                    except Exception:
                        pass
                    removed.append(nm if gone else '%s FAILED' % nm)
                done = True
                break
        if not done:
            removed.append('%s already gone' % nm)
    sketches = []
    for sk in comp.sketches:
        try:
            bb = sk.boundingBox
            if bb and 29.0 < bb.minPoint.x < 31.0 and abs(bb.minPoint.y) < 1.0:
                sketches.append(sk.name)
                sk.deleteMe()
        except Exception:
            pass
    return {'bodies_removed': removed, 'sketches_removed': sketches}


def dev_verify_apply(app, job):
    """Drive the REAL apply_transform over every kind of entity at once.

    The bug was a mixed ObjectCollection silently moving only part of what it was
    given, so the test that matters is the production path over a mesh, an
    ordinary solid and a base-feature solid TOGETHER, with a transform that both
    rotates and translates. Everything is scratch and is deleted afterwards.
    """
    des = adsk.fusion.Design.cast(app.activeProduct)
    comp = des.rootComponent
    tbm = adsk.fusion.TemporaryBRepManager.get()
    made = []
    sk = None
    try:
        # an ordinary parametric solid
        sk = comp.sketches.add(comp.xYConstructionPlane)
        sk.sketchCurves.sketchLines.addTwoPointRectangle(
            adsk.core.Point3D.create(60.0, 0.0, 0.0),
            adsk.core.Point3D.create(63.0, 3.0, 0.0))
        ei = comp.features.extrudeFeatures.createInput(
            sk.profiles.item(0),
            adsk.fusion.FeatureOperations.NewBodyFeatureOperation)
        ei.setDistanceExtent(False, adsk.core.ValueInput.createByReal(2.0))
        ordinary = comp.features.extrudeFeatures.add(ei).bodies.item(0)
        ordinary.name = 'grtest_solid_ordinary'

        # a solid inside a base feature, as Mesh to Part produces
        obb = adsk.core.OrientedBoundingBox3D.create(
            adsk.core.Point3D.create(68.0, 0.0, 0.0),
            adsk.core.Vector3D.create(1, 0, 0),
            adsk.core.Vector3D.create(0, 1, 0), 2.0, 2.0, 2.0)
        bf = comp.features.baseFeatures.add()
        bf.startEdit()
        try:
            inbase = comp.bRepBodies.add(tbm.createBox(obb), bf)
        finally:
            bf.finishEdit()
        inbase.name = 'grtest_solid_inbase'
        made.append(bf)

        # a mesh body
        co = [76.0, 0, 0, 78.0, 0, 0, 76.0, 2.0, 0, 76.0, 0, 2.0]
        idx = [0, 2, 1, 0, 1, 3, 0, 3, 2, 1, 2, 3]
        bf2 = comp.features.baseFeatures.add()
        bf2.startEdit()
        try:
            mesh = comp.meshBodies.addByTriangleMeshData(co, idx, [], [])
        finally:
            bf2.finishEdit()
        mesh.name = 'grtest_mesh'
        made.append(bf2)

        # a transform that rotates as well as translates, so a probe point based
        # on a bounding box centre would be caught out
        m = adsk.core.Matrix3D.create()
        m.setWithCoordinateSystem(
            adsk.core.Point3D.create(1.0, -2.0, 3.0),
            adsk.core.Vector3D.create(0.0, 1.0, 0.0),
            adsk.core.Vector3D.create(-1.0, 0.0, 0.0),
            adsk.core.Vector3D.create(0.0, 0.0, 1.0))

        notes, checks = apply_transform(des, [mesh, ordinary, inbase], m)
        return {'notes': notes, 'checks': checks,
                'all_ok': all(c.get('status') == 'ok' for c in checks)}
    finally:
        for b in list(comp.bRepBodies) + list(comp.meshBodies):
            if b.name.startswith('grtest_'):
                try:
                    b.deleteMe()
                except Exception:
                    pass
        for f in reversed(made):
            try:
                f.deleteMe()
            except Exception:
                pass
        try:
            if sk:
                sk.deleteMe()
        except Exception:
            pass


def dev_inspect(app, job):
    """Everything about a body that could stop a move feature acting on it."""
    des = adsk.fusion.Design.cast(app.activeProduct)
    b = find_body(des, job['body'])
    out = {'name': b.name, 'objectType': b.objectType}
    for attr in ('isSolid', 'isValid', 'isVisible', 'isSelectable'):
        try:
            out[attr] = getattr(b, attr)
        except Exception:
            out[attr] = 'n/a'
    try:
        out['parentComponent'] = b.parentComponent.name
    except Exception:
        out['parentComponent'] = 'n/a'
    try:
        occ = b.assemblyContext
        out['assemblyContext'] = occ.name if occ else None
    except Exception:
        out['assemblyContext'] = 'n/a'
    try:
        bf = b.baseFeature
        out['baseFeature'] = bf.name if bf else None
    except Exception:
        out['baseFeature'] = 'n/a'
    try:
        out['nativeObject_is_self'] = (b.nativeObject is None
                                       or b.nativeObject == b)
    except Exception:
        out['nativeObject_is_self'] = 'n/a'

    try:
        bb = b.boundingBox
        out['bbox_mm'] = {'min': [bb.minPoint.x * CM, bb.minPoint.y * CM,
                                  bb.minPoint.z * CM],
                          'max': [bb.maxPoint.x * CM, bb.maxPoint.y * CM,
                                  bb.maxPoint.z * CM]}
    except Exception:
        out['bbox_mm'] = 'n/a'
    pp = probe_point(b)
    out['probe_mm'] = [v * CM for v in pp] if pp else None

    tl = des.timeline
    out['timeline'] = {'count': tl.count, 'marker': tl.markerPosition}
    tail = []
    for i in range(max(0, tl.count - 8), tl.count):
        it = tl.item(i)
        try:
            ent = it.entity
            tail.append({'i': i, 'name': it.name,
                         'type': ent.objectType.split('::')[-1] if ent else '?',
                         'suppressed': it.isSuppressed,
                         'healthState': str(it.healthState)})
        except Exception:
            tail.append({'i': i, 'name': it.name, 'type': '?'})
    out['timeline']['tail'] = tail

    # which timeline item produced this body
    try:
        for i in range(tl.count):
            it = tl.item(i)
            ent = it.entity
            for coll in ('bodies',):
                bs = getattr(ent, coll, None)
                if bs:
                    for k in range(bs.count):
                        if bs.item(k).entityToken == b.entityToken:
                            out['created_by'] = {'i': i, 'name': it.name}
    except Exception:
        pass
    return out


def dev_export(app, job):
    """Write a body's triangles to a JSON file. Mesh or solid, either way."""
    des = adsk.fusion.Design.cast(app.activeProduct)
    b = find_body(des, job['body'])
    co, idx = body_mesh(b)
    path = job['path']
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        json.dump({'name': b.name, 'coords': co, 'idx': idx}, fh)
    return {'body': b.name, 'path': path, 'tri': len(idx) // 3,
            'nodes': len(co) // 3}


def dev_verify_keep(app, job):
    """Keep-the-originals, end to end: the copies move, the originals do not.

    A mesh body and a solid, duplicated and then transformed through the real
    apply_transform with a matrix that rotates as well as translates. Checks the
    naming and, more to the point, that the entity left behind is still exactly
    where it was - a duplicate that quietly moved too would defeat the whole
    purpose of the checkbox.
    """
    des = adsk.fusion.Design.cast(app.activeProduct)
    comp = des.rootComponent
    tbm = adsk.fusion.TemporaryBRepManager.get()
    made = []
    sk = None
    checks = []
    try:
        sk = comp.sketches.add(comp.xYConstructionPlane)
        sk.sketchCurves.sketchLines.addTwoPointRectangle(
            adsk.core.Point3D.create(90.0, 0.0, 0.0),
            adsk.core.Point3D.create(93.0, 3.0, 0.0))
        ei = comp.features.extrudeFeatures.createInput(
            sk.profiles.item(0),
            adsk.fusion.FeatureOperations.NewBodyFeatureOperation)
        ei.setDistanceExtent(False, adsk.core.ValueInput.createByReal(2.0))
        solid = comp.features.extrudeFeatures.add(ei).bodies.item(0)
        solid.name = 'grkeep_solid'

        co = [100.0, 0, 0, 102.0, 0, 0, 100.0, 2.0, 0, 100.0, 0, 2.0]
        idx = [0, 2, 1, 0, 1, 3, 0, 3, 2, 1, 2, 3]
        bf = comp.features.baseFeatures.add()
        bf.startEdit()
        try:
            mesh = comp.meshBodies.addByTriangleMeshData(co, idx, [], [])
        finally:
            bf.finishEdit()
        mesh.name = 'grkeep_mesh'
        made.append(bf)

        where_before = {'grkeep_solid': probe_point(solid),
                        'grkeep_mesh': probe_point(mesh)}

        targets, dup_notes = duplicate_for_registration(des, [mesh, solid])

        m = adsk.core.Matrix3D.create()
        m.setWithCoordinateSystem(
            adsk.core.Point3D.create(0.0, 0.0, 12.0),
            adsk.core.Vector3D.create(0.0, 1.0, 0.0),
            adsk.core.Vector3D.create(-1.0, 0.0, 0.0),
            adsk.core.Vector3D.create(0.0, 0.0, 1.0))
        notes, moved_checks = apply_transform(des, targets, m)
        adsk.doEvents()

        names = [b.name for b in list(comp.bRepBodies) + list(comp.meshBodies)
                 if b.name.startswith('grkeep_')]
        for stem in ('grkeep_solid', 'grkeep_mesh'):
            for suffix, should_move in ((ORIGINAL_SUFFIX, False),
                                        (REGISTERED_SUFFIX, True)):
                want = stem + suffix
                found = None
                for coll in (comp.bRepBodies, comp.meshBodies):
                    for cand in coll:
                        if cand.name == want:
                            found = cand
                if found is None:
                    checks.append({'name': want, 'status': 'MISSING'})
                    continue
                now = probe_point(found)
                b0 = where_before[stem]
                d = (max(abs(now[i] - b0[i]) for i in range(3)) * CM
                     if (now and b0) else None)
                if should_move:
                    ok = d is not None and d > 1.0
                    checks.append({'name': want, 'moved_mm': round(d or 0, 4),
                                   'status': 'ok' if ok else 'SHOULD HAVE MOVED'})
                else:
                    ok = d is not None and d < 1.0e-6
                    checks.append({'name': want, 'moved_mm': round(d or 0, 6),
                                   'status': 'ok' if ok else 'MOVED BUT SHOULD NOT'})
        return {'names_present': sorted(names), 'duplicated': dup_notes,
                'applied': notes, 'moved_checks': moved_checks,
                'checks': checks,
                'all_ok': all(c['status'] == 'ok' for c in checks)}
    finally:
        for _pass in range(3):
            for coll in (comp.bRepBodies, comp.meshBodies):
                victims = [b.name for b in coll if b.name.startswith('grkeep_')]
                for nm in victims:
                    tgt = None
                    for cand in coll:
                        if cand.name == nm:
                            tgt = cand
                            break
                    if tgt:
                        try:
                            tgt.deleteMe()
                        except Exception:
                            pass
        for f in reversed(made):
            try:
                f.deleteMe()
            except Exception:
                pass
        try:
            if sk:
                sk.deleteMe()
        except Exception:
            pass


DEV_COMMANDS = {
    'ping': dev_ping,
    'register': dev_register,
    'cleanup_probes': dev_cleanup_probes,
    'verify_apply': dev_verify_apply,
    'verify_keep': dev_verify_keep,
    'inspect': dev_inspect,
    'export': dev_export,
}

# --- PSI toolbar tab (psi_tab.py, shared by the suite) ----------------------------------- #

PSI_ENTRIES = [(CMD_ID, 'mesh')]


def install(*args):
    res = _install_native(*args)
    import psi_tab
    psi_tab.adopt(args[1], PSI_ENTRIES)
    return res


def uninstall(ui):
    import psi_tab
    for cid, _g in PSI_ENTRIES:
        psi_tab.unplace(ui, cid)
    _uninstall_native(ui)
