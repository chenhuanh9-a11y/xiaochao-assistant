"""Stateless local structure candidates; never grants identity or UI pose.

rank(frame, floor=None, budget_seconds=...) returns (rows, evidence).
The caller owns mode selection, identity competition and all displayed state.
"""
import json
import time
from pathlib import Path

import cv2
import numpy as np


class MapLocalEntryIdentity:
    def __init__(self, root, *, route_loader=None, shared_reference_provider=None, geometry_provider=None, author_visible_provider=None,
                 mode='difficult', profile_id='zhan10-speed', floors=('1','2'),
                 exit_icon_path=None, structure_store=None, profile_for_map=None,
                 read_resource=None, typed_index_path=None):
        self.read_resource = read_resource
        self.root = Path(root)
        self.mode = mode
        self.profile_id = profile_id
        self.profile_for_map = profile_for_map or (lambda map_id: self.profile_id)
        self.floors = tuple(floors)
        self.exit_icon_path = Path(exit_icon_path) if exit_icon_path is not None else self.root.parent / 'difficult-exit-icon.json'
        self.route_loader = route_loader
        self.shared_reference_provider = shared_reference_provider
        self.geometry_provider = geometry_provider
        self.author_visible_provider = author_visible_provider
        from author_structure_resources import AuthorStructureResourceStore
        self.structures = structure_store if structure_store is not None else AuthorStructureResourceStore(self.root / 'index.json', self.root)
        path = self.root / 'side-entries.json'
        payload = json.loads(path.read_text(encoding='utf8') if read_resource is None else read_resource(path))
        if payload.get('schemaVersion') != 1 or payload.get('mode') != self.mode or payload.get('profileId') != self.profile_id:
            raise ValueError('entry index mode/profile mismatch')
        self.semantic_gaps = payload['semanticGaps']
        self.entries = []
        for item in payload['entries']:
            points = np.asarray([t['point'] for t in item['turns']], float).reshape(-1, 2)
            rays = np.asarray([t['rays'] for t in item['turns']], float).reshape(-1, 2, 2)
            if not np.isfinite(points).all() or not np.isfinite(rays).all() or item['unit'] <= 0:
                raise ValueError('invalid side graph')
            pairs = np.array([(i, t['next']) for i, t in enumerate(item['turns']) if 0 <= t['next'] < len(points)], int).reshape(-1, 2)
            self.entries.append((item, points, rays, pairs))
        self.registered_floors=frozenset((str(item['mapId']),str(item['floor']))
            for item,_,_,_ in self.entries)
        from side_entry_geometry import load_side_doors
        self.side_doors, self.side_door_error = load_side_doors(self.root, self.entries, self.mode, self.profile_id,
            read_resource=read_resource, typed_index_path=typed_index_path)
        from side_entry_search import load_index
        self.side_search, self.side_search_error = load_index(self.root, self.entries, self.side_doors,
            read_resource=read_resource)
        self.passports = []
        self.entry_coverage = []
        self.passport_error = None
        try:
            path = self.root / 'entry-passports.json'
            passport = json.loads(path.read_text(encoding='utf8') if read_resource is None else read_resource(path))
            if (passport.get('schemaVersion'), passport.get('mode'), passport.get('profileId')) != (1, self.mode, self.profile_id):
                raise ValueError('entrance passport mode/profile mismatch')
            self.passports = passport['entries']
            self.entry_coverage = passport['coverage']
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.passport_error = str(error)
        self._exit_recognizer = None

    def has_registered_floor(self,map_id,floor):
        """Whether the shared local-structure locator has data for this floor."""
        return (str(map_id),str(floor)) in self.registered_floors

    def _entry_observations(self, frame, *, context=None):
        """Reuse actual exit/rectangle primitives without altering nightmare."""
        from side_door_recognition import SideDoorRecognizer
        from nightmare_candidate import visible_map_component, local_side_door_rectangle, live_side_door_direction
        if self._exit_recognizer is None:
            self._exit_recognizer = SideDoorRecognizer(self.exit_icon_path, read_resource=self.read_resource)
        bounds = context.get('observationBounds') if context is not None else None
        if bounds is None:
            visible = visible_map_component(frame)
            if visible is None:
                return []
            _, bounds, _ = visible
        # The current observation already located the map. Use the live UI
        # probe and full-client coordinates; a missed icon keeps structure search.
        search = None
        if context is not None:
            x0, y0, x1, y1 = bounds
            padding = 2 * max(self._exit_recognizer.exit_icon.shape[:2])
            search = (x0-padding, y0-padding, x1+padding, y1+padding)
        anchors = self._exit_recognizer.find_anchors(frame, allow_unusual_scales=context is None,
                                                    match_workers=2, search_bounds=search)
        observations = []
        for anchor in anchors:
            icon = dict(center=[anchor['x']+anchor['width']/2, anchor['y']+anchor['height']/2],
                        size=[anchor['width'], anchor['height']], score=anchor['score'])
            # The reused direction primitive cannot accept an icon below .58,
            # even with a perfect local rectangle. Preserve its observation but
            # do not measure a rectangle which cannot affect reliable exits.
            if anchor['score'] < .58:
                observations.append(dict(icon=icon,rectangle=None,reliable=False,
                                         direction=dict(reliable=False,reason='icon-below-local-reliability-threshold')))
                continue
            # Do not subtract a second real exit's score and erase both exits.
            rectangle = local_side_door_rectangle(frame, bounds, icon, _reuse_floor_color_mask=True) if bounds else None
            direction = live_side_door_direction(bounds, icon, rectangle) if bounds else dict(reliable=False)
            reliable = bool(anchor['score'] >= .78 or direction.get('reliable'))
            observations.append(dict(icon=icon, rectangle=rectangle, direction=direction, reliable=reliable))
        return observations

    @staticmethod
    def _entry_wall_arrays(qlines, slines):
        qa = np.array([[g[k] for k in ('axis', 'sign', 'normal', 'lo', 'hi')] for g in qlines]).reshape(-1, 5)
        sa = np.array([[g[k] for k in ('axis', 'sign', 'normal', 'lo', 'hi')] for g in slines]).reshape(-1, 5)
        oriented = np.all(qa[:, None, :2] == sa[None, :, :2], axis=2)
        qi, si = np.nonzero(oriented)
        starts = np.r_[0, np.flatnonzero(np.diff(qi))+1] if len(qi) else np.array([], dtype=int)
        return qa, sa, oriented, (qi, si, starts, qi[starts], qa[qi], sa[si])

    def _fit_entry_local_walls(self, qlines, slines, arrays, scale, translation, fit_cache):
        from single_map_structure import initial_wall_geometry
        qa, sa, oriented, _ = arrays
        normal = np.abs(scale*sa[None,:,2]+translation[qa[:,0].astype(int),None]-qa[:,None,2])
        tangent = translation[1-qa[:,0].astype(int),None]
        overlap = np.minimum(qa[:,None,4],scale*sa[None,:,4]+tangent)-np.maximum(qa[:,None,3],scale*sa[None,:,3]+tangent)
        supported = np.any(oriented & (normal<=3) & (overlap>=np.minimum(12,qa[:,None,4]-qa[:,None,3]-1)),axis=1)
        local_lines = [q for q,keep in zip(qlines,supported) if keep]
        subset_key = tuple(np.flatnonzero(supported))
        if subset_key not in fit_cache:
            # Existing per-item/per-frame fit cache already keys this exact
            # ordered query subset. Its source lines cannot change in a rank.
            # Reuse immutable correspondence arrays, not a solved pose/result.
            fit_cache[subset_key] = (self._entry_wall_arrays(local_lines,slines), {})
        local_arrays, subset_cache = fit_cache[subset_key]
        return initial_wall_geometry(local_lines,slines,scale,translation,
                                     local_arrays,subset_cache)

    @staticmethod
    def _entry_room_evidence(item, matrix, qlines, query):
        """Room walls AND a registered connecting doorway must be observed.

        Fogged rooms do not refute a candidate; they leave its passport unresolved.
        No colour/room label supplied by the caller participates in matching.
        """
        scale = matrix[0, 0]
        shift = matrix[:2, 2]
        witnesses = []
        for room in item['localInstances']:
            if room['kind'] != 'room' or not room['connections']:
                continue
            planes = []
            for source in room['knownWallLines']:
                axis = source['axis']
                normal = scale*source['normal']+shift[axis]
                lo, hi = scale*np.array([source['lo'], source['hi']])+shift[1-axis]
                for line in qlines:
                    overlap = min(hi, line['hi'])-max(lo, line['lo'])
                    if line['axis'] == axis and line['sign'] == source['sign'] and abs(normal-line['normal']) <= 3 and overlap >= 12:
                        key = (axis, line['sign'], line['normal'])
                        if key not in planes:
                            planes.append(key)
            # The final registered path edge owns a room port; use its actual
            # relative coordinates, not nearest-room proximity or a room count.
            measured_ports = []
            for port in room['ports']:
                if port['name'] != room['connectingPort']:
                    continue
                center = np.mean(port['points'], axis=0)*item['unit']+item['center']
                point = np.rint(scale*center+shift).astype(int)
                x, y = point
                if 1 <= x < query.shape[1]-1 and 1 <= y < query.shape[0]-1 and query[y-1:y+2, x-1:x+2].mean() >= .5:
                    measured_ports.append(port['name'])
            if len(planes) >= 2 and measured_ports:
                witnesses.append(dict(instance=room['instance'], material=room['material'], roomTypeId=room['roomTypeId'],
                                      rotation=room['rotation'], supportedPlanes=planes, visiblePorts=measured_ports,
                                      connectionPath=room['connections']))
        return dict(verified=bool(witnesses), rooms=witnesses)

    @staticmethod
    def _refined_entry_fits(fits):
        """Deduplicate repeated references to the exact cached fit only.

        Normal-plane containment does not prove tangent-segment identity or
        whole-frame validity. Never eliminate a partial fit before verification.
        """
        result, seen = [], set()
        for fit in fits:
            if id(fit) not in seen:
                seen.add(id(fit))
                result.append(fit)
        return result

    @staticmethod
    def _verified_entry_pose_groups(rows, bounds):
        """Group only already verified poses; retain failures and full evidence.

        Every pair in a group must be equivalent in both inverse-mapped source
        domains. This prevents a chain of near poses spanning more than 3px.
        """
        x0, y0, x1, y1 = bounds
        client = np.array([[x0,y0,1],[x1,y0,1],[x0,y1,1],[x1,y1,1]])
        retained, groups = [], []
        def same_pose(a, b):
            if any(a[k] != b[k] for k in ('mapId','floor','sourceEntryId','entryKind')):
                return False
            left, right = np.asarray(a['matrixSourceToClient']), np.asarray(b['matrixSourceToClient'])
            return all(np.linalg.norm(((client@np.linalg.inv(domain).T)@(left-right).T)[:,:2],axis=1).max() <= 3
                       for domain in (left,right))
        for row in rows:
            if not row['verification'].get('success') or not row['entryEvidence']['localGeometryVerified']:
                retained.append(row)
                continue
            group = next((g for g in groups if all(same_pose(row, other) for other in g)), None)
            if group is None:
                groups.append([row])
                retained.append(row)
            else:
                group.append(row)
        return retained, [g for g in groups if len(g)>1]

    @staticmethod
    def _verify_entry_refinement_chain(chain, converged, build_row, deadline):
        """Authorize a refined result, or recover every earlier proposal.

        Intermediate fits are not authorized poses. When the stable result is
        invalid, none of its predecessors may be discarded without verification.
        """
        evaluated, complete = [], True
        for index in range(len(chain)-1,-1,-1):
            if time.perf_counter() >= deadline:
                complete = False
                break
            row = build_row(chain[index])
            evaluated.append(row)
            if (index == len(chain)-1 and converged and row['verification']['success']
                    and row['entryEvidence']['localGeometryVerified']):
                break
        evidence = []
        for fit in chain:
            verified = next((r['verification'] for r in evaluated if np.array_equal(r['matrixSourceToClient'],fit['matrix'])),None)
            evidence.append(dict(matrixSourceToClient=fit['matrix'].tolist(),planes=fit['planes'],
                                 heldOutNormals=fit['heldOutNormals'],verification=verified,
                                 status='current-frame-verified' if verified is not None else 'intermediate-fit-not-authorized'))
        for row in evaluated:
            row['entryEvidence']['localRefinementHistory'] = evidence
            row['entryEvidence']['localRefinementConverged'] = converged
        return evaluated, complete

    @staticmethod
    def _entry_correspondence_extends(previous, proposed):
        # IDs refer to immutable source/query contour segments (including
        # tangent ranges), not just coincident normal coordinates.
        keys=('axis','sign','queryEdge','sourceEdge')
        return all(g.get('queryEdge') is not None and g.get('sourceEdge') is not None
                   and any(all(g.get(k)==h.get(k) for k in keys) for h in proposed['planes'])
                   for g in previous['planes'])

    def check_entry_evidence(self, frame, row, observation=None):
        """Check a fallback pose against applicable current exits; no search.

        An unknown source inventory/direction is not a contrary observation.
        The caller may pass THIS frame's rank_entry diagnostics to reuse pixels.
        """
        if self._side_door_contradicted(row):
            return dict(applicable=True, contradicted=True, checks=[],
                        reason='current-side-door-geometry', coverageComplete=True)
        items = [p for p in self.passports if p['mapId'] == row['mapId'] and p['floor'] == str(row['floor'])]
        coverage = [c for c in self.entry_coverage if c['mapId'] == row['mapId'] and c['floor'] == str(row['floor'])]
        inventory_complete = bool(coverage and all(c['complete'] for c in coverage))
        if observation is None and not items and not inventory_complete:
            # There is no registered exit to compare and no complete inventory
            # from which an outside-inventory contradiction could be inferred.
            # Keep supplied same-frame observations intact for diagnostics.
            return dict(applicable=False, contradicted=False, checks=[],
                        coverageComplete=False, observationStatus='source-inventory-incomplete')
        observations = observation.get('observations', []) if observation is not None else self._entry_observations(frame)
        matrix = np.asarray(row['matrixSourceToClient'], float)
        checks = []
        cardinal = {'左': 'W', '右': 'E', '上': 'N', '下': 'S'}
        for observed in observations:
            if not observed['reliable'] or not observed['direction'].get('reliable'):
                continue
            center = np.asarray(observed['icon']['center'])
            nearby = [p for p in items if np.linalg.norm(matrix[:2, :2]@p['center']+matrix[:2, 2]-center)
                      <= max(6., p['unit']*matrix[0, 0]*.2)]
            direction = cardinal[observed['direction']['direction']]
            applicable = [p for p in nearby if p['family'] == 'side' and p['directionKnown']]
            contradicted = bool(applicable and all(direction not in p['outwardDirections'] for p in applicable)
                                and len(applicable) == len(nearby))
            main_possible = False
            for item in items:
                if item['family'] != 'main':
                    continue
                main = next(p for p in item['localInstances'] if p['instance'] == item['sourceEntryId'])
                polygon = np.asarray(main['outline'])*item['unit']+item['center']
                polygon = (polygon@matrix[:2, :2].T+matrix[:2, 2]).astype(np.float32)
                if cv2.pointPolygonTest(polygon, tuple(map(float, center)), True) >= -6:
                    main_possible = True
            outside_inventory = inventory_complete and not nearby and not main_possible
            checks.append(dict(applicable=bool(applicable or outside_inventory),
                               contradicted=bool(contradicted or outside_inventory), mainFamilyPossible=main_possible,
                               sourceEntryIds=[p['sourceEntryId'] for p in nearby], direction=direction,
                               reason='exit-outside-complete-source-inventory' if outside_inventory else 'nearby-entry-direction'))
        return dict(applicable=any(c['applicable'] for c in checks),
                    contradicted=any(c['contradicted'] for c in checks), checks=checks,
                    coverageComplete=inventory_complete)

    def rank_entry(self, frame, floor=None, *, budget_seconds=None, candidate_map_ids=None):
        """Exit-first local competition; no full-floor pose search or identity write."""
        from single_map_structure import current_part
        started = time.perf_counter()
        deadline = started + (2. if budget_seconds is None else max(0., float(budget_seconds)))
        rows, examined = [], []
        meta = dict(exitObserved=False, entryObserved=False, complete=True, verificationComplete=False,
                    coverageComplete=False, identityAmbiguous=True, poseAmbiguous=True)
        def finish(reason):
            meta.update(reason=reason, elapsedMs=(time.perf_counter()-started)*1000, examined=examined)
            return rows, meta
        if floor is not None and str(floor) not in self.floors:
            return finish('entry-unsupported-floor')
        if time.perf_counter() >= deadline:
            meta['complete'] = False
            return finish('entry-budget-incomplete')
        if floor is not None:
            items = [p for p in self.passports if p['floor'] == str(floor)]
            coverage = [c for c in self.entry_coverage if c['floor'] == str(floor)]
            if (not items and not self.passport_error
                and not any(c['complete'] for c in coverage)):
                # An incomplete source inventory with no floor references
                # cannot identify or contradict an observed entrance.
                meta['coverageGaps'] = coverage
                meta['exitObserved'] = None
                meta['observationStatus'] = 'source-inventory-incomplete'
                return finish('entry-coverage-incomplete')
        observations = self._entry_observations(frame)
        meta['observations'] = observations
        exits = [o for o in observations if o['reliable']]
        meta['exitObserved'] = bool(exits)
        if not exits:
            meta['verificationComplete'] = True
            return finish('entry-no-reliable-exit')
        coverage = [c for c in self.entry_coverage if floor is None or c['floor'] == str(floor)]
        meta['coverageGaps'] = [c for c in coverage if not c['complete']]
        meta['coverageComplete'] = bool(coverage and not meta['coverageGaps'] and not self.passport_error)
        if self.passport_error:
            return finish('entry-passport-unavailable')
        if not meta['coverageComplete']:
            return finish('entry-coverage-incomplete')
        context = self._geometry(frame)
        if context is None:
            return finish('entry-observation-unavailable')
        qlines = current_part(frame, context, 'lines')
        if not qlines:
            return finish('entry-observed-walls-insufficient')
        route_cache = {}
        cardinal = {'左': 'W', '右': 'E', '上': 'N', '下': 'S'}
        for observation_id, observation in enumerate(exits):
            rectangle = observation['rectangle']
            direction = observation['direction']
            if not direction.get('reliable') or not rectangle or not rectangle.get('success'):
                meta['complete'] = False
                examined.append(dict(observation=observation_id, reason='exit-direction-or-local-width-unresolved'))
                continue
            outward = cardinal[direction['direction']]
            l, t, r, b = rectangle['bounds']
            width = (b-t) if outward in ('E', 'W') else (r-l)
            icon_center = np.asarray(observation['icon']['center'])
            # Physical terminal cell centre from wall width, not enlarged
            # author glyph size or a handselected reference pose.
            local_center = {'W': [l+width/2, (t+b)/2], 'E': [r-width/2, (t+b)/2],
                            'N': [(l+r)/2, t+width/2], 'S': [(l+r)/2, b-width/2]}[outward]
            for item in self.passports:
                if floor is not None and item['floor'] != str(floor):
                    continue
                if candidate_map_ids is not None and item['mapId'] not in candidate_map_ids:
                    continue
                if time.perf_counter() >= deadline:
                    meta['complete'] = False
                    return finish('entry-budget-incomplete')
                report = dict(mapId=item['mapId'], floor=item['floor'], sourceEntryId=item['sourceEntryId'],
                              family=item['family'], observation=observation_id)
                examined.append(report)
                if item['directionKnown'] and outward not in item['outwardDirections']:
                    report['reason'] = 'source-exit-direction-incompatible'
                    continue
                slines = item['knownWallLines']
                arrays = self._entry_wall_arrays(qlines, slines)
                center = np.asarray(item['center'])
                fit_cache, fits = {}, []
                initial_scale = width/item['unit']
                for ratio in (1., .97, 1.03, .94, 1.06):
                    for anchor in (local_center, icon_center):
                        scale = initial_scale*ratio
                        translation = np.asarray(anchor)-scale*center
                        # This stage estimates a LOCAL pose from observed known
                        # passport wall planes. It is not a whole-frame verdict:
                        # all current pixels still enter verify below, unchanged.
                        fit = self._fit_entry_local_walls(qlines,slines,arrays,scale,translation,fit_cache)
                        if fit is None:
                            continue
                        matrix = fit['matrix']
                        # Continuous fitting must remain bound to THIS exit.
                        anchor_error = np.linalg.norm(matrix[:2, :2]@center+matrix[:2, 2]-icon_center)
                        if anchor_error > max(6., width*.2) or abs(matrix[0, 0]/initial_scale-1) > .08:
                            continue
                        fits.append(fit)
                report['partialPoses'] = len(fits)
                fits = self._refined_entry_fits(fits)
                report.update(reason='local-wall-pose-candidates' if fits else 'exit-local-wall-geometry-incompatible', poses=len(fits))
                if fits:
                    report['localWallCorrespondenceDomain'] = dict(queryLines=qlines,sourceLines=slines)
                    report['initialPoses'] = [dict(matrixSourceToClient=f['matrix'].tolist(),planes=f['planes']) for f in fits]
                verified_matrices = {}
                def build_row(fit):
                    matrix = fit['matrix']
                    room_evidence = self._entry_room_evidence(item, matrix, qlines, context['query'])
                    row = dict(mapId=item['mapId'], floor=item['floor'], region=item['region'], profileId=self.profile_for_map(item['mapId']),
                               sourceEntryId=item['sourceEntryId'], entryKind='side-entry-passport' if item['family'] == 'side' else 'main-entry-passport',
                               score=float(len(fit['planes'])), matrixSourceToClient=matrix.tolist(), identityVerified=False,
                               sourceProduct=item['sourceProduct'],
                               entryEvidence=dict(sourceEntryId=item['sourceEntryId'], observationId=observation_id,
                                                  exit=observation, directionCompatible=True,
                                                  sourceDirectionKnown=item['directionKnown'], localGeometryVerified=room_evidence['verified'],
                                                  roomGeometry=room_evidence,
                                                  refinement=dict(kind='continuous-local-wall-normal-fit', planes=fit['planes'], heldOutNormals=fit['heldOutNormals'])))
                    # Identical matrix, source entry and frame imply identical
                    # validators. Reuse only exact equality within this item;
                    # never reuse near-pose or previous-frame verification.
                    key = tuple(matrix.ravel())
                    if key not in verified_matrices:
                        verified_matrices[key] = self.verify(frame,row,context=context,_route_cache=route_cache)
                    row['verification'] = dict(verified_matrices[key])
                    row['entryEvidence']['allObservedExits'] = self.check_entry_evidence(frame, row, meta)
                    if row['entryEvidence']['allObservedExits']['contradicted']:
                        row['verification']['success'] = False
                        row['verification']['reason'] = 'entry-other-current-exit-contradiction'
                    return row
                for fit in fits:
                    if time.perf_counter() >= deadline:
                        meta['complete'] = False
                        return finish('entry-budget-incomplete')
                    chain = [fit]
                    converged = False
                    for iteration in range(4):
                        if time.perf_counter() >= deadline:
                            meta['complete'] = False
                            return finish('entry-budget-incomplete')
                        matrix = chain[-1]['matrix']
                        next_fit = self._fit_entry_local_walls(qlines,slines,arrays,matrix[0,0],matrix[:2,2],fit_cache)
                        if next_fit is None:
                            break
                        next_matrix = next_fit['matrix']
                        if np.array_equal(matrix,next_matrix):
                            converged = True
                            break
                        if (np.linalg.norm(next_matrix[:2,:2]@center+next_matrix[:2,2]-icon_center)>max(6.,width*.2)
                                or abs(next_matrix[0,0]/initial_scale-1)>.08):
                            break
                        if any(np.array_equal(next_matrix,previous['matrix']) for previous in chain):
                            break
                        same_correspondence = self._entry_correspondence_extends(chain[-1],next_fit)
                        chain.append(next_fit)
                        if not same_correspondence:
                            # This is a different correspondence hypothesis,
                            # not a refinement entitled to swallow its parent.
                            break
                    verified_rows, verified_complete = self._verify_entry_refinement_chain(chain,converged,build_row,deadline)
                    rows.extend(verified_rows)
                    first = next((r for r in verified_rows if r['verification'].get('success')
                        and r['entryEvidence'].get('localGeometryVerified')), None)
                    if first is not None:
                        # Speed-first: one verified entrance is actionable;
                        # unexamined competing maps remain explicitly unknown.
                        first['competitionComplete'] = False
                        meta.update(complete=False, verificationComplete=False, entryObserved=True,
                                    selectionPolicy='first-verified-entry')
                        return finish('entry-first-verified')
                    if not verified_complete:
                        meta['complete'] = False
                        return finish('entry-budget-incomplete')
                    if len(rows) > 64:
                        meta['complete'] = False
                        return finish('entry-candidate-budget-incomplete')
        # Equivalence is a post-verification statement, never a reason to skip
        # a different pose's current-wall and actual-author verification.
        rows, equivalent_groups = self._verified_entry_pose_groups(rows, context['observationBounds'])
        meta['equivalentVerifiedPoseGroups'] = equivalent_groups
        # Every locally plausible entrance competes, regardless of score.
        possible = [r for r in rows if r['verification'].get('success')]
        # Family is local observed/source semantics, not a backwards inference
        # from final display success. A known entrance failing whole-frame or
        # author verification must not masquerade as missing passport data.
        family_rows = [r for r in rows if r['entryEvidence'].get('localGeometryVerified')
                       and r['entryEvidence'].get('directionCompatible')
                       and r['entryEvidence'].get('exit', {}).get('reliable')]
        side = [r for r in family_rows if r['entryKind'] == 'side-entry-passport']
        main = [r for r in family_rows if r['entryKind'] == 'main-entry-passport']
        meta['entryObserved'] = bool(side and not main and meta['complete'])
        meta['verificationComplete'] = meta['complete']
        identities = {(r['mapId'], r['floor']) for r in possible}
        meta['identityAmbiguous'] = len(identities) != 1
        meta['poseAmbiguous'] = len(possible) != 1
        for row in rows:
            row['competitionComplete'] = meta['complete']
            row['poseAmbiguous'] = sum(r['mapId'] == row['mapId'] and r['floor'] == row['floor'] for r in possible) > 1
        if main or not side:
            return finish('entry-family-unresolved')
        if not possible and meta['complete']:
            return finish('entry-local-verification-failed')
        return finish('entry-local-competition' if meta['complete'] else 'entry-local-observation-incomplete')

    def _geometry(self, frame):
        from difficult_entry_identity import entry_geometry
        if self.geometry_provider is not None:
            try:
                return self.geometry_provider(frame)
            except Exception:
                # A provided observation is authoritative, including failure.
                return None
        return entry_geometry(frame)

    def _observe(self, frame):
        from single_map_structure import current_part
        context = self._geometry(frame)
        if context is None:
            return None, [], np.empty((0, 2), int)
        nodes = current_part(frame, context, 'nodes')
        supported = cv2.dilate(current_part(frame, context, 'observed').astype(np.uint8), np.ones((5, 5), np.uint8))
        ids = []
        for i, node in enumerate(nodes):
            if not node['valid']:
                continue
            ok = True
            for ray, length in zip(node['rays'], node['lengths']):
                p = np.rint(node['point'] + np.arange(2, min(12, int(length)))[:, None] * ray).astype(int)
                if not len(p) or not supported[p[:, 1], p[:, 0]].all():
                    ok = False
            if ok:
                ids.append(i)
        lookup = {old: new for new, old in enumerate(ids)}
        pairs = np.array([(lookup[i], lookup[nodes[i]['next']]) for i in ids if nodes[i]['next'] in lookup], int).reshape(-1, 2)
        return context, [nodes[i] for i in ids], pairs

    def rank(self, frame, floor=None, *, budget_seconds=2.0, map_id=None, candidate_map_ids=None):
        started = time.perf_counter()
        deadline = started + max(0., float(budget_seconds))
        if floor is not None and str(floor) not in self.floors:
            return [], dict(reason='unsupported-floor', complete=True)
        if deadline <= started:
            return [], dict(reason='side-budget-incomplete', complete=False)
        context, nodes, qpairs = self._observe(frame)
        local_search = self.side_search if str(floor) == '2' and map_id is None else None
        if floor is not None and map_id is None and self.side_doors and context is not None:
            target_floor = str(floor)
            if any(str(d.get('floor')) == target_floor for d in self.side_doors.values()):
                q_fast = np.array([n['point'] for n in nodes]) if nodes else np.empty((0, 2), float)
                qr_fast = np.array([n['rays'] for n in nodes]) if nodes else np.empty((0, 2, 2), float)
                fast_hit = self._rank_side_door_anchor_fast(
                    frame, target_floor, context, q_fast, qr_fast, started, deadline,
                    candidate_map_ids=candidate_map_ids,
                )
                if fast_hit is not None:
                    return fast_hit
        if len(nodes) < 4 or not len(qpairs):
            return [], dict(reason='side-visible-structure-insufficient', complete=True,
                            queryTurns=len(nodes), minimumQueryTurns=4, queryPairs=len(qpairs))
        q = np.array([n['point'] for n in nodes])
        qr = np.array([n['rays'] for n in nodes])
        rows, result = self._rank_observed(frame, floor, map_id, context, q, qr, qpairs,
                                          started, deadline, local_search,
                                          candidate_map_ids=candidate_map_ids)
        return rows, dict(result, sideDoorPath='door-local-index' if local_search else 'ordinary-structure',
                          sideDoorResourceError=self.side_door_error, sideLocalIndexError=self.side_search_error)

    def rank_side_door_anchor_fast(self, frame, floor, *, budget_seconds=0.5, candidate_map_ids=None):
        """Public entry for anchor-first circular-fog side-door identification."""
        started = time.perf_counter()
        deadline = started + max(0.0, float(budget_seconds))
        if floor is None or not self.side_doors or deadline <= started:
            return None
        target_floor = str(floor)
        if not any(str(d.get('floor')) == target_floor for d in self.side_doors.values()):
            return None
        context, nodes, _qpairs = self._observe(frame)
        if context is None:
            return None
        q_fast = np.array([n['point'] for n in nodes]) if nodes else np.empty((0, 2), float)
        qr_fast = np.array([n['rays'] for n in nodes]) if nodes else np.empty((0, 2, 2), float)
        return self._rank_side_door_anchor_fast(
            frame, target_floor, context, q_fast, qr_fast, started, deadline,
            candidate_map_ids=candidate_map_ids,
        )

    def _rank_side_door_anchor_fast(self, frame, target_floor, context, q, qr, started, deadline, *, candidate_map_ids=None):
        """Anchor-first side-door fast path: fixes translation from the door icon and scores circular fog IoU.

        Falls back to ordinary structure search (returns None) on any ambiguity, low margin,
        or verification failure, ensuring 1F main-door frames can never be misclassified as 2F side doors.
        """
        from side_entry_geometry import observed_side_boundary
        query_raw = context.get('query')
        if query_raw is None:
            return None
        query_mask = np.asarray(query_raw) > 0
        if int(query_mask.sum()) < 400:
            return None
        try:
            observed = observed_side_boundary(self._entry_observations(frame, context=context))
        except (ValueError, TypeError, KeyError, OSError, cv2.error):
            return None
        if observed is None:
            return None
        obs_center = np.asarray(observed['center'], dtype=np.float64)
        obs_dir = observed['direction']
        fh, fw = frame.shape[:2]
        min_side = float(min(fh, fw))

        # Tight crop around the explored fog footprint centered on the observed door
        ys, xs = np.nonzero(query_mask)
        dists_q = np.hypot(xs - obs_center[0], ys - obs_center[1])
        r_obs = float(np.percentile(dists_q, 96)) if dists_q.size else 0.0
        r_crop = int(min(max(48.0, r_obs + 12.0), min_side * 0.48))
        x0 = max(0, int(round(obs_center[0])) - r_crop)
        y0 = max(0, int(round(obs_center[1])) - r_crop)
        x1 = min(fw, int(round(obs_center[0])) + r_crop + 1)
        y1 = min(fh, int(round(obs_center[1])) + r_crop + 1)
        cw, ch = x1 - x0, y1 - y0
        if cw < 32 or ch < 32:
            return None
        # Evaluate at ~160px max side for sub-millisecond per-candidate scoring
        ds = min(1.0, 160.0 / float(max(cw, ch)))
        dw, dh = max(16, int(round(cw * ds))), max(16, int(round(ch * ds)))
        q_crop = cv2.resize(query_mask[y0:y1, x0:x1].astype(np.uint8), (dw, dh), interpolation=cv2.INTER_NEAREST) > 0
        yy, xx = np.ogrid[:dh, :dw]
        cx_d = (obs_center[0] - x0) * ds
        cy_d = (obs_center[1] - y0) * ds
        circle_d = ((xx - cx_d) ** 2 + (yy - cy_d) ** 2) <= (max(12.0, r_obs * ds) ** 2)
        q_circ = q_crop & circle_d
        if int(q_circ.sum()) < 30:
            return None

        scored = []
        base_scales = (0.18, 0.22, 0.27, 0.33, 0.40, 0.49, 0.60)
        for item, source, rays, _spairs in self.entries:
            if str(item['floor']) != target_floor:
                continue
            mid = item['mapId']
            if candidate_map_ids is not None and mid not in candidate_map_ids:
                continue
            door = self.side_doors.get(mid)
            if door is None or str(door.get('floor')) != target_floor or door.get('outwardDirection') != obs_dir:
                continue
            if time.perf_counter() >= deadline:
                return None
            profile = self.profile_for_map(mid)
            product = None
            if self.shared_reference_provider is not None:
                try:
                    product = self.shared_reference_provider(profile, mid, target_floor)
                except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                    product = None
            else:
                product = self.structures.load(profile, mid, target_floor)
            if product is None or product.clean_mask is None:
                continue
            ref_u8 = (product.clean_mask > 0).astype(np.uint8)
            unit = float(item['unit'])
            door_center = np.asarray(door['boundaryCenter'], dtype=np.float64)

            # Collect candidate scales from 1-turn door-anchored ratios + fallback zoom grid
            cand_scales = list(base_scales)
            if len(q) and len(source):
                compat = np.min(np.sum(qr[:, None] * rays[None], axis=3), axis=2) >= 0.95
                qids, sids = np.nonzero(compat)
                if len(qids):
                    sv = source[sids] - door_center
                    s_len2 = np.sum(sv * sv, axis=1)
                    near = (s_len2 >= (0.6 * unit) ** 2) & (s_len2 <= (5.5 * unit) ** 2)
                    if np.any(near):
                        qv = q[qids[near]] - obs_center
                        sv_n = sv[near]
                        est = np.sum(qv * sv_n, axis=1) / s_len2[near]
                        valid = est[(est * unit >= 8.0) & (est * unit <= min_side / 4.0)]
                        if valid.size:
                            # Deduplicate within 2%
                            for val in np.unique(np.round(valid, 3))[:12]:
                                cand_scales.append(float(val))

            best_s_iou = -1.0
            best_s = 0.0
            def eval_scale(s_val: float) -> float:
                if not (8.0 <= s_val * unit <= min_side / 4.0):
                    return -1.0
                t = obs_center - s_val * door_center
                m = np.array([
                    [s_val * ds, 0.0, (t[0] - x0) * ds],
                    [0.0, s_val * ds, (t[1] - y0) * ds],
                ], dtype=np.float32)
                warped = cv2.warpAffine(ref_u8, m, (dw, dh), flags=cv2.INTER_NEAREST) > 0
                w_circ = warped & circle_d
                inter = int((q_circ & w_circ).sum())
                union = int((q_circ | w_circ).sum())
                return inter / max(1, union)

            for s_val in cand_scales:
                sc = eval_scale(s_val)
                if sc > best_s_iou:
                    best_s_iou, best_s = sc, s_val
            if best_s <= 0:
                continue
            # Local 1D scale + micro-translation refinement around best_s
            for step in (0.06, 0.03, 0.015):
                for mul in (1.0 - step, 1.0 + step):
                    sc = eval_scale(best_s * mul)
                    if sc > best_s_iou:
                        best_s_iou, best_s = sc, best_s * mul
            t_best = obs_center - best_s * door_center
            for shift in (4.0, 2.0):
                for ddx, ddy in ((shift, 0.0), (-shift, 0.0), (0.0, shift), (0.0, -shift)):
                    t_try = t_best + np.array([ddx, ddy])
                    m = np.array([
                        [best_s * ds, 0.0, (t_try[0] - x0) * ds],
                        [0.0, best_s * ds, (t_try[1] - y0) * ds],
                    ], dtype=np.float32)
                    warped = cv2.warpAffine(ref_u8, m, (dw, dh), flags=cv2.INTER_NEAREST) > 0
                    w_circ = warped & circle_d
                    sc = int((q_circ & w_circ).sum()) / max(1, int((q_circ | w_circ).sum()))
                    if sc > best_s_iou:
                        best_s_iou, t_best = sc, t_try
            scored.append((best_s_iou, best_s, t_best, item, door))

        if not scored:
            return None
        scored.sort(key=lambda r: -r[0])
        best_iou, best_s, t_best, item, door = scored[0]
        second_iou = scored[1][0] if len(scored) > 1 else 0.0
        if best_iou < 0.72 or (len(scored) > 1 and (best_iou - second_iou) < 0.12):
            return None

        mid = item['mapId']
        unit = float(item['unit'])
        tx, ty = float(t_best[0]), float(t_best[1])
        row = dict(
            mapId=mid, floor=target_floor, region=item['region'], profileId=self.profile_for_map(mid),
            entryKind='side-neighborhood', score=float(best_iou * 20.0),
            hypothesis=dict(scale=best_s, translation=[tx, ty], chainCount=max(6, len(q)),
                            extentGrid=[max(2.0, r_obs / max(1.0, best_s * unit))] * 2, pairs=[]),
            matrixSourceToClient=[[best_s, 0.0, tx], [0.0, best_s, ty], [0.0, 0.0, 1.0]],
            sideGates=item.get('gates', []), sourceProduct=item['sourceProduct'],
            identityVerified=False,
            sideDoorConstraint=dict(door=door, observed=observed, unit=unit),
            evidenceScope='side-door-anchor-circular-fog-fast-path',
        )
        row['verification'] = self.verify(frame, row, context=context)
        if not (row['verification'].get('success') and (row['verification'].get('residual') or {}).get('verified')):
            refined = self.refine_candidate(frame, row)
            if (refined.get('verification') or {}).get('success') and (refined['verification'].get('residual') or {}).get('verified'):
                row = refined
            else:
                return None
        row['competitionComplete'] = True
        row['poseAmbiguous'] = False
        diag = dict(
            reason='side-door-anchor-fast', complete=True, queryTurns=len(q),
            competitiveHypotheses=1, seedCorrespondences=len(scored),
            verificationComplete=True, identityAmbiguous=False,
            sideDoorPath='side-door-anchor-fast',
            sideAnchorBestIou=round(float(best_iou), 4),
            sideAnchorSecondIou=round(float(second_iou), 4),
            sideAnchorCandidates=len(scored),
            sideDoorResourceError=self.side_door_error,
            sideLocalIndexError=self.side_search_error,
            elapsedMs=(time.perf_counter() - started) * 1000.0,
        )
        return [row], diag

    def _rank_observed(self, frame, floor, map_id, context, q, qr, qpairs, started, deadline, local_search=None,
                       *, candidate_map_ids=None):
        """Door-neighbourhood proposals with complete conservative competition.

        All original source turns remain available to correspondence, continuous
        refinement and the unchanged full-image validators. No fixed-radius crop.
        """
        rows, complete = [], True
        seed_count = 0
        search_counts = dict(localSearchMaps=0, localSeedTotal=0, outsideSeedsScreened=0,
                             outsideSeedsRejected=0, ringEvaluations=[0, 0, 0, 0])
        for item, source, rays, spairs in self.entries:
            if map_id is not None and item['mapId'] != map_id:
                continue
            if floor is not None and item['floor'] != str(floor):
                continue
            if candidate_map_ids is not None and item['mapId'] not in candidate_map_ids:
                continue
            if time.perf_counter() >= deadline:
                complete = False
                break
            if not len(spairs):
                continue
            prepared = (local_search or {}).get((item['mapId'], item['floor']))
            compatible = np.min(np.sum(qr[:, None] * rays[None], axis=3), axis=2) >= .95
            # Incompatible turns can never be hits. Keep row-major pair order
            # while evaluating only the same orientation-compatible entries.
            oriented_qids, oriented_sids = np.nonzero(compatible)
            oriented_query, oriented_source = q[oriented_qids], source[oriented_sids]
            hypotheses = []
            seen = set()
            if prepared is not None:
                from side_entry_search import local_hypotheses
                hypotheses, searched, counts = local_hypotheses(q, qpairs, compatible, source, spairs,
                    prepared, frame.shape, item['unit'], deadline)
                complete = complete and searched
                seed_count += counts['exactSeedEvaluations']
                search_counts['localSearchMaps'] += 1
                for name in ('localSeedTotal', 'outsideSeedsScreened', 'outsideSeedsRejected'):
                    search_counts[name] += counts[name]
                search_counts['ringEvaluations'] = [a+b for a, b in zip(search_counts['ringEvaluations'], counts['ringEvaluations'])]
            else:
                # Ordinary search remains available when optional local data is
                # absent. No current-frame icon is a prerequisite for either path.
                deltas = source[spairs[:, 1]] - source[spairs[:, 0]]
                denoms = np.sum(deltas*deltas, axis=1)
                long_enough = denoms >= (.6 * item['unit']) ** 2
            for a, b in (() if prepared is not None else qpairs):
                if time.perf_counter() >= deadline:
                    complete = False
                    break
                selected = compatible[a, spairs[:, 0]] & compatible[b, spairs[:, 1]] & long_enough
                delta = deltas[selected]
                scales = ((q[b]-q[a]) @ delta.T) / denoms[selected]
                translations = q[a] - scales[:, None]*source[spairs[selected, 0]]
                eligible = ((scales*item['unit'] >= 8) & (scales*item['unit'] <= min(frame.shape[:2])/4)
                            & (np.linalg.norm(q[b]-q[a]-scales[:, None]*delta, axis=1) <= 3))
                # Batch cheap residuals, preserve the original seed order and
                # deduplication order. Expensive full correspondences are sparse.
                for scale, translation in zip(scales[eligible], translations[eligible]):
                    if time.perf_counter() >= deadline:
                        complete = False
                        break
                    key = tuple(np.rint(np.r_[scale * item['unit'] * 4, translation / 3]).astype(int))
                    if key in seen:
                        continue
                    seen.add(key)
                    seed_count += 1
                    distances = np.linalg.norm(oriented_query - (oriented_source * scale + translation), axis=1)
                    hits = distances <= 3
                    hit_q, hit_s = oriented_qids[hits], oriented_sids[hits]
                    if len(hit_q) < 4:
                        continue
                    unique = (np.bincount(hit_q)[hit_q] == 1) & (np.bincount(hit_s)[hit_s] == 1)
                    pairs = np.column_stack((hit_q[unique], hit_s[unique]))
                    if len(pairs) < 4:
                        continue
                    extent = np.ptp(source[pairs[:, 1]], axis=0) / item['unit']
                    if min(extent) < 1:
                        continue
                    if any(np.linalg.norm(translation-h['translation']) + abs(scale-h['scale'])*item['unit'] < 3 for h in hypotheses):
                        continue
                    hypotheses.append(dict(scale=scale, translation=translation.tolist(), chainCount=len(pairs),
                                           extentGrid=extent.tolist(), pairs=pairs.tolist()))
            hypotheses.sort(key=lambda h: -h['chainCount'])
            finalists=hypotheses[:3]
            # Pair-generated scales inherit raster rounding. Refine the same
            # bounded finalist set for every registered map using measured
            # correspondences and the shared isotropic similarity model.
            continuous=[]
            for h in finalists:
                pairs=np.asarray(h['pairs'])
                # Least squares can lower RMS while moving a counted pair past
                # the 3 px support used to admit the hypothesis. Same rule as
                # the main-entry scorer: reject that step and keep the last
                # pose that still has four unique in-tolerance correspondences.
                s=float(h['scale']);t=np.asarray(h['translation'],float)
                for _ in range(3):
                    src=source[pairs[:,1]];dst=q[pairs[:,0]]
                    centered=src-src.mean(axis=0)
                    denom=float(np.sum(centered*centered))
                    if not np.isfinite(denom) or denom<=0:break
                    proposed_s=float(np.sum(centered*(dst-dst.mean(axis=0)))/denom)
                    proposed_t=dst.mean(axis=0)-proposed_s*src.mean(axis=0)
                    if not np.isfinite(proposed_s) or not np.isfinite(proposed_t).all():break
                    hits=np.linalg.norm(oriented_query-(oriented_source*proposed_s+proposed_t),axis=1)<=3
                    hq,hs=oriented_qids[hits],oriented_sids[hits]
                    if len(hq)==0:break
                    unique=(np.bincount(hq)[hq]==1)&(np.bincount(hs)[hs]==1)
                    updated=np.column_stack((hq[unique],hs[unique]))
                    if len(updated)<4:break
                    s,t=proposed_s,proposed_t
                    pairs=updated
                if not 8<=s*item['unit']<=min(frame.shape[:2])/4:continue
                continuous.append(dict(h,scale=s,translation=t.tolist(),pairs=pairs.tolist(),
                    chainCount=len(pairs),extentGrid=(np.ptp(source[pairs[:,1]],axis=0)/item['unit']).tolist()))
            finalists=[]
            for h in sorted(continuous,key=lambda r:-r['chainCount']):
                s=h['scale'];t=np.asarray(h['translation'])
                if any(np.max(np.linalg.norm(source*(s-r['scale'])+t-r['translation'],axis=1))<=3
                    for r in finalists):continue
                finalists.append(h)
            for h in finalists:
                matched = source[np.asarray(h['pairs'])[:, 1]]
                gates = [g for g in item['gates'] if np.min(np.linalg.norm(matched - g['center'], axis=1)) <= 12 * item['unit']]
                s = h['scale']; x, y = h['translation']
                rows.append(dict(mapId=item['mapId'], floor=item['floor'], region=item['region'], profileId=self.profile_for_map(item['mapId']),
                                 entryKind='side-neighborhood' if gates else 'local-structure', score=float(h['chainCount']),
                                 hypothesis=h, matrixSourceToClient=[[s, 0, x], [0, s, y], [0, 0, 1]],
                                 sideGates=gates, sourceProduct=item['sourceProduct'], identityVerified=False,
                                 evidenceScope='oriented measured wall candidates; side icon itself is not detected'))
        rows.sort(key=lambda r: -r['score'])
        top = rows[0]['score'] if rows else 0
        competitors = [r for r in rows if r['score'] >= max(4, top-1)]
        optional_door = None
        # Structure is always first. Only a remaining strong competition can
        # justify the existing icon cross-check, and it reuses these poses.
        # This preserves B99's useful disambiguation without a second search.
        if local_search and complete and top >= 6 and len(competitors) > 1 and time.perf_counter() < deadline:
            from side_entry_geometry import observed_side_boundary
            observed_at = time.perf_counter()
            try:
                observed = observed_side_boundary(self._entry_observations(frame, context=context))
                if observed is not None:
                    for row in rows:
                        door = self.side_doors.get(row['mapId'])
                        search_entry = local_search.get((row['mapId'], row['floor']))
                        if door is not None and search_entry is not None:
                            row['sideDoorConstraint'] = dict(door=door,
                                observed=observed, unit=float(search_entry['cell'])*12)
                    possible = [row for row in competitors if not self._side_door_contradicted(row)]
                    if possible and len(possible) < len(competitors):
                        optional_door = possible
                    else:
                        for row in rows:row.pop('sideDoorConstraint', None)
            except (ValueError, TypeError, KeyError, OSError, cv2.error) as error:
                for row in rows:row.pop('sideDoorConstraint', None)
                search_counts['sideOptionalDoorError'] = str(error)
            search_counts['sideOptionalDoorMs'] = (time.perf_counter()-observed_at)*1000
        verification_complete = complete
        # Decode once per actual resource in this rank only. Geometry remains
        # current-frame and per-pose; caller-owned loaders retain their policy.
        route_cache = {}
        active = optional_door if optional_door is not None else competitors
        for row in active if complete and len(active) <= 6 else []:
            if time.perf_counter() >= deadline:
                verification_complete = False
                break
            row['verification'] = self.verify(frame, row, context=context, _route_cache=route_cache)
        if optional_door is not None:
            usable = any(row.get('verification', {}).get('success')
                         and (row['verification'].get('residual') or {}).get('verified')
                         and row['hypothesis']['chainCount'] >= 6
                         and min(row['hypothesis']['extentGrid']) >= 2 for row in active)
            if not usable:
                # A bad optional observation must not erase an ordinary fit.
                # Reuse the generated poses and already executed validators.
                for row in rows:row.pop('sideDoorConstraint', None)
                active = competitors
                optional_door = None
                for row in active if complete and len(active) <= 6 else []:
                    if time.perf_counter() >= deadline:
                        verification_complete = False
                        break
                    if 'verification' not in row:
                        row['verification'] = self.verify(frame,row,context=context,_route_cache=route_cache)
        search_counts['sideOptionalDoorUsed'] = optional_door is not None
        competitor_ids = {id(row) for row in competitors}
        for row in rows:
            if 'verification' not in row:
                # An unexecuted validator is not a measured geometry failure.
                # Preserve why the existing conservative consumer cannot use
                # this row, without changing competition or validation limits.
                contradicted = self._side_door_contradicted(row)
                reason = ('current-side-door-geometry' if contradicted else
                          'side-search-incomplete-unverified' if not complete else
                          'side-outside-score-band-unverified' if id(row) not in competitor_ids else
                          'side-competition-limit-unverified' if len(competitors) > 6 else
                          'side-verification-budget-incomplete')
                row['verification'] = dict(success=False, evaluated=False, reason=reason)
            row['competitionComplete'] = complete
            row['poseAmbiguous'] = sum(r['mapId'] == row['mapId'] and r['floor'] == row['floor'] for r in competitors) > 1
        return rows, dict(reason='side-local-candidates' if complete else 'side-budget-incomplete', complete=complete,
                          queryTurns=len(q), competitiveHypotheses=len(competitors), seedCorrespondences=seed_count,
                          verificationComplete=verification_complete and len(active) <= 6,
                          identityAmbiguous=len({(r['mapId'], r['floor']) for r in competitors}) != 1,
                          elapsedMs=(time.perf_counter()-started)*1000, **search_counts)

    def _load_route(self, profile_id, map_id, floor, resource, cache=None):
        from nightmare_candidate import imread_unicode
        try:
            # An explicit loader is authoritative, including a failed load.
            # Never turn failure into success using a different source image.
            if self.route_loader is not None:
                return self.route_loader(profile_id, map_id, floor)
            path = (self.root / resource).resolve()
            key = (profile_id, map_id, str(floor), path)
            if cache is None:
                return imread_unicode(path, -1)
            if key not in cache:
                cache[key] = imread_unicode(path, -1)
            return cache[key]
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, cv2.error):
            return None

    def _entry_structure_variants(self, row, product):
        """Derived whole-footprint alternatives; original/unknown stay intact."""
        item = next((p for p in self.passports if p['mapId'] == row['mapId'] and p['floor'] == str(row['floor'])
                     and p['sourceEntryId'] == row['entryEvidence']['sourceEntryId']), None)
        if item is None:
            return []
        variants = [('source-present', product.clean_mask, None)]
        for room in item.get('optionalRooms', []):
            absent = product.clean_mask.copy()
            outline = np.rint(np.asarray(room['outline'])*item['unit']+item['center']).astype(np.int32)
            cv2.fillPoly(absent, [outline], 0)
            variants.append(('absent:'+room['instance'], absent, room['basis']))
        return variants

    def _verify_entry_walls(self, frame, row, context, product, *, _variants=None):
        """All observed wall fragments, independent of fitted-plane selection."""
        from single_map_structure import initial_wall_raster_validation, current_part
        references = self._entry_structure_variants(row, product) if _variants is None else _variants
        if not references:
            return dict(verified=False, reason='entry-passport-unavailable', variants=[])
        matrix = np.asarray(row['matrixSourceToClient'])
        model = np.r_[matrix[0, 0], matrix[:2, 2]]
        qlines = current_part(frame, context, 'lines')
        variants = []
        def check(name, reference, basis=None):
            result = initial_wall_raster_validation(qlines, reference, model, source_unknown=product.unknown_mask, source_wall_mask=product.known_boundary)
            variants.append(dict(name=name, result=result, basis=basis))
        for name, reference, basis in references:
            check(name, reference, basis)
        return dict(verified=any(v['result']['verified'] for v in variants), variants=variants,
                    scope='all current observed fragments, not only fitted passport planes')

    def refine_candidate(self, frame, row):
        """Refine a unique registered-floor proposal, then run the same validator."""
        from single_map_structure import partial_wall_geometry
        started=time.perf_counter()
        profile = self.profile_for_map(row['mapId'])
        shared_reference = None
        if self.shared_reference_provider is not None:
            try:
                shared_reference = self.shared_reference_provider(profile, row['mapId'], row['floor'])
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                shared_reference = None
            product = shared_reference
        else:
            product=self.structures.load(profile,row['mapId'],row['floor'])
        context=self._geometry(frame)
        if product is None or context is None:return row
        refined=partial_wall_geometry(frame,product.clean_mask,np.asarray(row['matrixSourceToClient']),
            _context=context,source_known_boundary=product.known_boundary,
            source_unknown=product.unknown_mask,source_wall_mask=product.known_boundary)
        if not refined.get('success'):return dict(row,continuousRefinementReason=refined.get('reason'),
            continuousRefinementMs=(time.perf_counter()-started)*1000)
        candidate=dict(row,matrixSourceToClient=np.asarray(refined['matrix']).tolist(),
            initialVerification=row.get('verification'),continuousRefinementReason=refined.get('reason'))
        candidate['verification']=self.verify(frame,candidate,context=context)
        candidate['continuousRefinementMs']=(time.perf_counter()-started)*1000
        return candidate

    def verify(self, frame, row, *, context=None, _route_cache=None):
        """Current-frame evidence only; the shared consumer must authorize display."""
        if self._side_door_contradicted(row):
            return dict(success=False, reason='side-door-boundary-contradiction')
        profile = self.profile_for_map(row['mapId'])
        shared_reference = None
        if self.shared_reference_provider is not None:
            try:
                shared_reference = self.shared_reference_provider(profile, row['mapId'], row['floor'])
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                shared_reference = None
            product = shared_reference
        else:
            product = self.structures.load(profile, row['mapId'], row['floor'])
        if product is None:
            return dict(success=False, reason='side-resource-unavailable')
        context = self._geometry(frame) if context is None else context
        if context is None:
            return dict(success=False, reason='side-observation-unavailable')
        references = self._entry_structure_variants(row, product) if row.get('entryEvidence') else [('source-present', product.clean_mask, None)]
        # A local turn match is only a proposal, just like an entrance match.
        # Its first display must satisfy the same observed-wall evidence as
        # reuse of that pose; regional averages can hide a contradicted opening.
        return self._verify_structure_references(frame, row, context, product, references,
                                                True, _route_cache, shared_reference=shared_reference)

    @staticmethod
    def _side_door_contradicted(row):
        constraint = row.get('sideDoorConstraint')
        if constraint is None:
            return False
        from side_entry_geometry import boundary_matches
        matrix = np.asarray(row['matrixSourceToClient'], float)
        return not boundary_matches(constraint['door'], constraint['observed'], matrix[0, 0],
                                    matrix[:2, 2], constraint['unit'])

    def verify_existing_pose(self, frame, map_id, floor, matrix, *, context=None, observation=None):
        """Validate only a caller-owned committed pose; never identify or fit.

        context/observation, when supplied, must belong to THIS frame. The
        caller retains identity, floor, generation and display authorization.
        """
        started = time.perf_counter()
        spans = {}
        def finish(result):
            return dict(result, scope='existing-pose-current-frame-only', identityVerified=False,
                        spansMs=spans, elapsedMs=(time.perf_counter()-started)*1000)
        try:
            matrix = np.asarray(matrix, float)
            valid = (matrix.shape == (3, 3) and np.isfinite(matrix).all() and matrix[0, 0] > 0
                     and np.allclose(matrix[2], [0, 0, 1])
                     and np.allclose(matrix[:2, :2], np.eye(2)*matrix[0, 0]))
        except (TypeError, ValueError):
            valid = False
        if not valid or str(floor) not in self.floors:
            return finish(dict(success=False, reason='existing-pose-invalid-input'))
        row = dict(mapId=map_id, floor=str(floor), matrixSourceToClient=matrix.tolist())
        profile = self.profile_for_map(map_id)
        shared_reference = None
        if self.shared_reference_provider is not None:
            try:
                shared_reference = self.shared_reference_provider(profile, map_id, str(floor))
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                shared_reference = None
            product = shared_reference
        else:
            product = self.structures.load(profile, map_id, str(floor))
        if product is None:
            return finish(dict(success=False, reason='side-resource-unavailable'))
        checks = None
        def check_current_exits():
            nonlocal checks
            observed_at = time.perf_counter()
            try:
                checks = self.check_entry_evidence(frame, row, observation)
            except Exception:
                return dict(success=False, reason='existing-pose-entry-observation-unavailable')
            finally:
                spans['entryObservation'] = (time.perf_counter()-observed_at)*1000
            if checks['contradicted']:
                return dict(success=False, reason='entry-other-current-exit-contradiction', allObservedExits=checks)
            return None
        # Reuse already-observed evidence immediately. Otherwise reject a bad
        # pose on geometry/author first; no successful pose bypasses exits.
        if observation is not None:
            failure = check_current_exits()
            if failure is not None:
                return finish(failure)
        geometry_at = time.perf_counter()
        context = self._geometry(frame) if context is None else context
        spans['geometry'] = (time.perf_counter()-geometry_at)*1000
        if context is None:
            return finish(dict(success=False, reason='side-observation-unavailable', allObservedExits=checks))
        # The map is already caller-selected. Gather its registered alternatives,
        # without inventing an observation/sourceEntryId or an identity row.
        references = [('source-present', product.clean_mask, None)]
        outlines = {}
        for item in self.passports:
            if item['mapId'] != map_id or item['floor'] != str(floor):
                continue
            for room in item.get('optionalRooms', []):
                outline = np.rint(np.asarray(room['outline'])*item['unit']+item['center']).astype(np.int32)
                instance = room['instance']
                if instance in outlines:
                    if not np.array_equal(outlines[instance], outline):
                        return finish(dict(success=False, reason='existing-pose-variant-source-conflict', allObservedExits=checks))
                    continue
                outlines[instance] = outline
                absent = product.clean_mask.copy()
                cv2.fillPoly(absent, [outline], 0)
                references.append(('absent:'+instance, absent, room['basis']))
        validated_at = time.perf_counter()
        result = self._verify_structure_references(frame, row, context, product, references, True,
                                                   shared_reference=shared_reference)
        spans['structureAndAuthor'] = (time.perf_counter()-validated_at)*1000
        if result.get('success') and checks is None:
            failure = check_current_exits()
            if failure is not None:
                result = dict(result, **failure)
        return finish(dict(result, allObservedExits=checks,
                           entryObservationStatus=(checks.get('observationStatus', 'checked') if checks is not None else
                               'unavailable' if 'entryObservation' in spans else 'skipped-pose-failed'),
                           passportAvailable=not bool(self.passport_error), optionalInstances=list(outlines)))

    def _verify_structure_references(self, frame, row, context, product, references, check_walls, route_cache=None, shared_reference=None):
        """One common numerical path for entry proposals and committed poses."""
        from single_map_structure import regional_validation, _static_validation_context
        from nightmare_candidate import selected_route_current_frame_residual
        matrix = np.asarray(row['matrixSourceToClient'], float)
        local_fit = (row.get('entryEvidence') or {}).get('localGeometryVerified') is True
        entry_walls = self._verify_entry_walls(frame, row, context, product, _variants=references) if check_walls and not local_fit else None
        validation_context = _static_validation_context(frame, context, matrix, product.unknown_mask) if not local_fit else None
        structural_variants = []
        for name, reference, basis in ([] if local_fit else references):
            projected = cv2.warpAffine(reference, matrix[:2], frame.shape[1::-1], flags=cv2.INTER_NEAREST)
            region = regional_validation(frame, context['query'], projected, _context=validation_context)
            walls = next(v['result'] for v in entry_walls['variants'] if v['name'] == name) if entry_walls else None
            structural_variants.append(dict(name=name, basis=basis, regions=region, walls=walls,
                verified=bool(region['regionalEdgeVerified'] and (walls is None or walls['verified']))))
        compatible = [v for v in structural_variants if v['verified']]
        regions = (compatible or structural_variants or [dict(regions=dict(regionalEdgeVerified=False))])[0]['regions']
        residual = None
        if compatible or local_fit:
            profile = self.profile_for_map(row['mapId'])
            route = None
            if shared_reference is not None:
                # The shared product was selected before any legacy product or
                # route load. Keep this exact product for geometry and the
                # current-frame residual; do not reread or replace it.
                pass
            else:
                route = self._load_route(profile, row['mapId'], row['floor'],
                    product.entry.get('routeResource', product.entry.get('sourceLayerPath')), route_cache)
            if route is None and shared_reference is None:
                return dict(success=False, reason='side-shared-structure-unavailable')
            if route is not None and getattr(route, 'shape', ())[:2] != product.clean_mask.shape:
                return dict(success=False, reason='side-resource-unavailable')
            visible = None
            if self.author_visible_provider is not None:
                try:
                    # Pass base observation, not a pose-specific unknown mask.
                    visible = self.author_visible_provider(frame, context=context)
                except Exception:
                    return dict(success=False, reason='side-author-observation-unavailable')
                if not isinstance(visible, tuple) or len(visible) != 3:
                    # None would silently trigger the residual's own extractor.
                    return dict(success=False, reason='side-author-observation-unavailable')
            residual = selected_route_current_frame_residual(frame, route, matrix, maximum_dimension=960,
                                                             route_profile_id=profile,
                                                             reference_override=(None if shared_reference is not None else product.validation_mask),
                                                             shared_reference=shared_reference,
                                                             visible_override=visible)
        return dict(success=bool((compatible or local_fit) and residual and residual.get('verified')),
                    reason='side-current-frame-evidence', regions=regions, residual=residual,
                    validationPolicy=('local-fit-and-shared-structure' if local_fit and shared_reference is not None
                                      else 'local-fit-and-author' if local_fit
                                      else 'whole-structure-and-shared-structure' if shared_reference is not None
                                      else 'whole-structure-and-author'),
                    **({'entryWalls': entry_walls, 'structureVariants': structural_variants,
                        'compatibleStructureVariants': [v['name'] for v in compatible],
                        **({'referenceChannel': 'typed-shared-structure-validation-mask'}
                           if shared_reference is not None else
                           {'authorReference': 'unchanged original-author validation_mask; not a derived structure variant'})}
                       if entry_walls is not None else {}),
                    matrixSourceToClient=matrix.tolist())


DifficultSideEntryIdentity = MapLocalEntryIdentity
