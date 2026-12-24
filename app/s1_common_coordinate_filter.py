"""Private candidate-independent common-coordinate prototype.
No manual ROI, identity winner, previous-floor pose, GUI, or game-control input.
Provider returns actual typed references. Caller owns round/frame cancellation.
"""
from collections import Counter, OrderedDict
import json
from pathlib import Path
import time
import cv2
import numpy as np

class CommonCoordinateFilter:
    def __init__(self, provider, index, *, mode, resource_key, read_resource=None):
        self.provider = provider  # provider(map_id, floor) -> typed reference
        self.index = (json.loads(Path(index).read_text('utf-8') if read_resource is None else read_resource(Path(index)))
                      if isinstance(index,(str,Path)) else index)
        if self.index.get('schema') not in ('s1-common-entrance-coordinate-index-v1', 'common-entrance-coordinate-index-v1'):
            raise ValueError('coordinate-index-schema')
        self.mode,self.resource_key=mode,resource_key
        self.entries=self.index['maps'][mode]
        self.supported_floors=frozenset(str(fl) for floors in self.entries.values() for fl in floors) or frozenset(('-1','-2','-3','-4'))
        raw_entry = self.index.get('entryFloors')
        self.entry_floors=frozenset(map(str, raw_entry)) if isinstance(raw_entry, (list, tuple)) and raw_entry else frozenset(('-1',))
        self._cache=OrderedDict()
        self._pool_pending=OrderedDict()

    def clear_cache(self):
        self._cache.clear()
        self._pool_pending.clear()

    def has_warm_pool(self, ids, floor):
        pool_key = (self.resource_key, tuple(sorted(set(ids))), str(floor))
        return pool_key in self._cache

    @staticmethod
    def _effective_image_to_entrance_xz(entry, ref=None):
        transform = np.asarray(entry['imageToEntranceXZ'], float)
        if not np.array_equal(transform[:2, :2], [[1, 0], [0, -1]]):
            raise ValueError('coordinate-index-axes')
        if ref is not None:
            geo = (getattr(ref, 'metadata', None) or {}).get('sourceGeometry', {})
            img_to_plane = geo.get('imageToMapPlaneXZ')
            plane_xz = entry.get('entranceSourcePlaneXZ')
            if (isinstance(img_to_plane, list) and len(img_to_plane) == 3
                    and isinstance(plane_xz, (list, tuple)) and len(plane_xz) == 2):
                try:
                    m_plane = np.asarray(img_to_plane, dtype=np.float64)
                    epx, epz = float(plane_xz[0]), float(plane_xz[1])
                    if (m_plane.shape == (3, 3) and np.isfinite(m_plane).all()
                            and np.isfinite(epx) and np.isfinite(epz)
                            and np.array_equal(m_plane[:2, :2], [[1, 0], [0, -1]])
                            and np.array_equal(m_plane[2], [0, 0, 1])):
                        rx = float(int(round(epx - float(m_plane[0, 2]))))
                        ry = float(int(round(float(m_plane[1, 2]) - epz)))
                        transform = np.array([[1.0, 0.0, -rx], [0.0, -1.0, ry], [0.0, 0.0, 1.0]], dtype=float)
                except (TypeError, ValueError):
                    pass
        return transform

    def _pool(self, ids, floor, cancelled):
        """Resume only immutable resource work; no frame/pose/evidence is cached.

        The runtime owns the single solver lane. Pending jobs are private and
        never returned until every resource product has completed and bound.
        """
        from fast_structure_alignment import prepare, PreparedStructure
        from single_map_structure import contour_graph
        pool_key = (self.resource_key, tuple(sorted(ids)), floor)
        if pool_key in self._cache:
            self._cache.move_to_end(pool_key)
            return None if cancelled() else self._cache[pool_key]
        if cancelled():
            return None
        job = self._pool_pending.get(pool_key)
        if job is None:
            # Keep only 1 active pool in RAM at a time to prevent 1GB+ multi-floor buildup.
            while len(self._pool_pending) + len(self._cache) >= 1:
                if self._pool_pending:
                    self._pool_pending.popitem(last=False)
                else:
                    self._cache.popitem(last=False)
            job = dict(items=[], masks=[], edges=[], fields=[], void_fields=[], keep=[], chain_index=0,
                       union_chains=[], union_rays=[], union_seen=set(), union_map=0,
                       union_node=0, vertex_map=0, vertex_seen={}, vertex_pts=[], vertex_rays=[],
                       near_chains=[], near_rays=[], near_seen=set(),
                       seg_p0=[], seg_p1=[], seg_r0=[], seg_r1=[], seg_seen=set())
            self._pool_pending[pool_key] = job
        self._pool_pending.move_to_end(pool_key)
        items = job['items']
        for mid in ids[len(items):]:
            if cancelled():
                return None
            entry = self.entries[mid][floor]
            ref = self.provider(mid, floor)
            if ref is None:
                raise ValueError('coordinate-reference-missing:' + mid)
            meta = ref.metadata
            geo = meta.get('sourceGeometry', {})
            if (meta.get('sourceVersion') != self.index['sourceVersion'] or
                geo.get('sourceCatalogSha256') != entry['sourceCatalogSha256'] or
                geo.get('rendererMetadataSha256') != entry['sourceRendererMetadataSha256'] or
                list(ref.clean_mask.shape) != entry['shapeHW']):
                raise ValueError('coordinate-reference-binding-mismatch:' + mid)
            transform = self._effective_image_to_entrance_xz(entry, ref)
            origin = np.array([transform[0, 2], -transform[1, 2]])
            if not np.array_equal(origin, np.rint(origin)):
                raise ValueError('noninteger-native-origin')
            items.append((mid, (np.asarray(ref.clean_mask) > 0).astype(np.uint8), origin.astype(int)))
        if cancelled():
            return None
        if 'origin' not in job:
            job['origin'] = np.min([item[2] for item in items], axis=0)
            hi = np.max([item[2] + np.array(item[1].shape[::-1]) for item in items], axis=0)
            job['shape'] = tuple((hi - job['origin'])[::-1])
        lo, shape = job['origin'], job['shape']
        masks, edges, fields, void_fields = job['masks'], job['edges'], job['fields'], job['void_fields']
        for mid, mask, origin in items[len(fields):]:
            if cancelled():
                return None
            # Commit a complete static layer together. Cancellation after its
            # kernels retains the work for the next current-frame request.
            canvas = np.zeros(shape, np.uint8)
            x, y = origin - lo
            h, w = mask.shape
            canvas[y:y+h, x:x+w] = mask
            edge = cv2.morphologyEx(canvas, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
            # Downsample distance transforms 2x (4x faster pool build + 4x less RAM)
            # while keeping distance values in 1x native pixels (<=1px native error << 7.5px/16px tol).
            sh, sw = max(1, (shape[0] + 1) // 2), max(1, (shape[1] + 1) // 2)
            edge_ds = (cv2.resize(edge, (sw, sh), interpolation=cv2.INTER_AREA) > 0).astype(np.uint8)
            canvas_ds = (cv2.resize(canvas, (sw, sh), interpolation=cv2.INTER_AREA) > 0).astype(np.uint8)
            field = np.minimum(np.rint(cv2.distanceTransform(1 - edge_ds, cv2.DIST_L2, 3) * 2.0), 255).astype(np.uint8)
            void_field = np.minimum(np.rint(cv2.distanceTransform(1 - canvas_ds, cv2.DIST_L2, 3) * 2.0), 255).astype(np.uint8)
            masks.append(canvas); edges.append(edge); fields.append(field); void_fields.append(void_field)
        if cancelled():
            return None
        if 'common' not in job:
            job['common'], job['shared'] = masks[0].copy(), edges[0].copy()
            job['union_mask'] = masks[0].copy()
            job['merge_index'] = 1
        while job['merge_index'] < len(masks):
            if cancelled():
                return None
            i = job['merge_index']
            np.minimum(job['common'], masks[i], out=job['common'])
            np.minimum(job['shared'], edges[i], out=job['shared'])
            np.maximum(job['union_mask'], masks[i], out=job['union_mask'])
            job['merge_index'] += 1
        common, shared = job['common'], job['shared']
        if cancelled():
            return None
        if 'prepared' not in job:
            job['prepared'] = prepare(common)
        if cancelled():
            return None
        if 'near' not in job:
            job['near'] = cv2.dilate(shared, np.ones((3, 3), np.uint8))
        prepared, near = job['prepared'], job['near']
        while job['chain_index'] < len(prepared.chains):
            if cancelled():
                return None
            i = job['chain_index']; chain = prepared.chains[i]; good = True
            for endpoint in (chain[0], chain[2]):
                xy = np.rint(chain[1] + np.linspace(0, 1, int(np.ceil(np.linalg.norm(endpoint-chain[1])))+1)[:, None] * (endpoint-chain[1])).astype(int)
                if not near[xy[:, 1], xy[:, 0]].all():
                    good = False; break
            if good:
                job['keep'].append(i)
            job['chain_index'] += 1
        if cancelled():
            return None
        if 'distance' not in job:
            job['distance'] = np.rint(np.minimum(cv2.distanceTransform(1-shared, cv2.DIST_L2, 3), 16383.75)*4).astype(np.uint16)
        if str(floor) in getattr(self, 'entry_floors', frozenset(('-1',))):
            while job['union_map'] < len(masks):
                if cancelled():
                    return None
                if 'union_nodes' not in job:
                    job['union_nodes'] = contour_graph(masks[job['union_map']])
                    job['union_node'] = 0
                nodes = job['union_nodes']
                while job['union_node'] < len(nodes):
                    if cancelled():
                        return None
                    node_index = job['union_node']; node = nodes[node_index]
                    indices = [node['previous'], node_index, node['next']]
                    if all(nodes[i]['valid'] for i in indices):
                        chain = np.asarray([nodes[i]['point'] for i in indices], float) + lo
                        chain_key = tuple(chain.ravel())
                        if chain_key not in job['union_seen']:
                            job['union_seen'].add(chain_key)
                            job['union_chains'].append(chain); job['union_rays'].append(node['rays'])
                    job['union_node'] += 1
                del job['union_nodes']
                job['union_map'] += 1
        if cancelled():
            return None
        if 'common_template' not in job:
            common_area = int(np.count_nonzero(common))
            shared_area = int(np.count_nonzero(shared))
            if common_area >= 50000 and shared_area >= 400:
                from fast_structure_alignment import sample_edges
                ys, xs = np.nonzero(common)
                cx0, cy0, cx1, cy1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
                step_i = max(1, len(xs) // 200)
                job['common_template'] = dict(
                    commonCrop=common[cy0:cy1, cx0:cx1].copy(),
                    sharedCrop=shared[cy0:cy1, cx0:cx1].copy(),
                    commonXY0=(cx0, cy0),
                    sharedPoints=sample_edges(shared > 0, 200),
                    commonInteriorPoints=np.column_stack([xs[::step_i], ys[::step_i]]).astype(float),
                )
            else:
                job['common_template'] = None
        if job['common_template'] is not None:
            cx0, cy0 = job['common_template']['commonXY0']
            ch0, cw0 = job['common_template']['commonCrop'].shape
            x_lo, y_lo = cx0 - 1100, cy0 - 1100
            x_hi, y_hi = cx0 + cw0 + 1100, cy0 + ch0 + 1100
            while job['vertex_map'] < len(masks):
                if cancelled():
                    return None
                nodes = contour_graph(masks[job['vertex_map']])
                for ni, node in enumerate(nodes):
                    if not node['valid']:
                        continue
                    pt = np.asarray(node['point'], float)
                    rays = np.asarray(node['rays'], float)
                    key = (int(round(pt[0])), int(round(pt[1])),
                           int(round(rays[0, 0] * 10)), int(round(rays[0, 1] * 10)),
                           int(round(rays[1, 0] * 10)), int(round(rays[1, 1] * 10)))
                    if key not in job['vertex_seen']:
                        job['vertex_seen'][key] = True
                        job['vertex_pts'].append(pt)
                        job['vertex_rays'].append(rays)
                    if x_lo <= pt[0] <= x_hi and y_lo <= pt[1] <= y_hi:
                        n1 = nodes[node['next']]
                        if n1['valid']:
                            p1 = np.asarray(n1['point'], float)
                            if float(np.linalg.norm(p1 - pt)) >= 25.0:
                                sk = (int(round(pt[0])), int(round(pt[1])),
                                      int(round(p1[0])), int(round(p1[1])))
                                if sk not in job['seg_seen']:
                                    job['seg_seen'].add(sk)
                                    job['seg_p0'].append(pt)
                                    job['seg_p1'].append(p1)
                                    job['seg_r0'].append(rays)
                                    job['seg_r1'].append(np.asarray(n1['rays'], float))
                        idxs = (node['previous'], ni, node['next'])
                        if all(nodes[i]['valid'] for i in idxs):
                            ch = np.asarray([nodes[i]['point'] for i in idxs], float)
                            ck = tuple(np.rint(ch).astype(int).ravel())
                            if ck not in job['near_seen']:
                                job['near_seen'].add(ck)
                                job['near_chains'].append(ch)
                                job['near_rays'].append(rays)
                job['vertex_map'] += 1
        if cancelled():
            return None
        if 'difference' not in job:
            job['difference'] = cv2.dilate((job['union_mask'] != common).astype(np.uint8), np.ones((31, 31), np.uint8))
        common_template = job['common_template']
        if common_template is not None:
            near_c = np.asarray(job['near_chains'], dtype=np.float32).reshape(-1, 3, 2)
            near_r = np.asarray(job['near_rays'], dtype=np.float32).reshape(-1, 2, 2)
            near_lens = np.linalg.norm(near_c[:, [0, 2]] - near_c[:, 1, None], axis=2) if len(near_c) else np.empty((0, 2), dtype=np.float32)
            sp0 = np.asarray(job['seg_p0'], dtype=np.float32).reshape(-1, 2)
            sp1 = np.asarray(job['seg_p1'], dtype=np.float32).reshape(-1, 2)
            sr0 = np.asarray(job['seg_r0'], dtype=np.float32).reshape(-1, 2, 2)
            sr1 = np.asarray(job['seg_r1'], dtype=np.float32).reshape(-1, 2, 2)
            slens = np.linalg.norm(sp1 - sp0, axis=1) if len(sp0) else np.empty((0,), dtype=np.float32)
            sdirs = ((sp1 - sp0) / np.maximum(slens[:, None], 1e-6)) if len(sp0) else np.empty((0, 2), dtype=np.float32)
            common_template = dict(
                common_template,
                unionVertices=np.asarray(job['vertex_pts'], dtype=np.float32).reshape(-1, 2),
                unionVertexRays=np.asarray(job['vertex_rays'], dtype=np.float32).reshape(-1, 2, 2),
                nearMineChains=near_c,
                nearMineRays=near_r,
                nearMineLengths=near_lens,
                nearMineRatios=(near_lens[:, 0] / np.maximum(near_lens[:, 1], 1e-6)) if len(near_c) else np.empty((0,), dtype=np.float32),
                segP0=sp0, segP1=sp1, segR0=sr0, segR1=sr1, segLens=slens, segDirs=sdirs,
            )
        data = dict(ids=tuple(ids), floor=floor, origin=lo, shape=shape,
                    prepared=PreparedStructure(job['distance'], prepared.chains[job['keep']], prepared.rays[job['keep']], prepared.pitch, prepared.shape),
                    fields=fields, voidFields=void_fields, unionChains=np.asarray(job['union_chains']).reshape(-1, 3, 2),
                    unionRays=np.asarray(job['union_rays']).reshape(-1, 2, 2), difference=job['difference'],
                    commonTemplate=common_template)
        # Completed static data is safe to retain even if the owning frame has
        # just expired. It must not authorize that obsolete frame's result.
        self._cache[pool_key] = data
        self._pool_pending.pop(pool_key, None)
        while len(self._cache) > 1:
            self._cache.popitem(last=False)
        return None if cancelled() else data

    @staticmethod
    def _domains_from_common(frame, ctx, prepared, cancelled):
        # The production propose() intentionally returns only its winner. Do
        # not use that API here: examine ALL finite chain-generated positions.
        from fast_structure_alignment import _chain_seeds
        from single_map_structure import observed_corner_chains
        if len(prepared.chains) < 6:
            return []
        query = observed_corner_chains(frame, ctx)
        if len(query) < 6:
            return []
        seeds = _chain_seeds(frame, ctx, prepared, cancelled)
        if not seeds:
            return []  # Includes exhausted proposal budget, never uniqueness.
        domains, seen = [], set()
        for scale, translation in seeds:
            if cancelled():
                return []
            src = prepared.chains
            centers = src[:, 1] * scale + translation
            lengths = np.linalg.norm((src[:, [0, 2]] - src[:, 1, None]) * scale, axis=2)
            pairs = []
            for qi, node in enumerate(query):
                near = np.sum((centers - node['points'][1]) ** 2, axis=1) <= 48 ** 2
                oriented = np.min(np.sum(prepared.rays * node['rays'], axis=2), axis=1) >= .95
                adjacent = np.max(np.abs(lengths - np.linalg.norm(node['points'][[0, 2]] - node['points'][1], axis=1)), axis=1) <= 3
                pairs.extend((qi, int(si)) for si in np.flatnonzero(near & oriented & adjacent))
            key = tuple(pairs)
            if key in seen:
                continue
            seen.add(key)
            domain = CommonCoordinateFilter._domain_from_pairs(src, query, pairs)
            if domain is not None:
                hyp, matrix, evidence = domain
                evidence = dict(evidence, proposalSearch='all-common-chain-seeds',
                                commonSeedCount=len(seeds), perCandidateFreeFit=False)
                domains.append((hyp, matrix, evidence))
        return domains

    @staticmethod
    def _domain_from_pairs(src, query, pairs):
        qc=Counter(q for q,s in pairs);sc=Counter(s for q,s in pairs);pairs=[(q,s) for q,s in pairs if qc[q]==1 and sc[s]==1]
        if len(pairs)<6:return None
        vertices={}
        for q,s in pairs:
            for a,b in zip(src[s],query[q]['points']):
                k=tuple(a);v=tuple(b)
                if k in vertices and vertices[k]!=v:return None
                vertices[k]=v
        source=np.asarray(list(vertices));observed=np.asarray(list(vertices.values()))
        if len(source)<6:return None
        # Fixed-axis isotropic model: any independently corresponding nonzero
        # segment constrains scale. Do not inherit a general-affine 2D SVD gate.
        error=3.;low=.03;high=6.
        for i in range(len(source)):
            for j in range(i):
                for axis in (0,1):
                    ds=source[i,axis]-source[j,axis];dq=observed[i,axis]-observed[j,axis]
                    if abs(ds)<1:
                        if abs(dq)>2*error:return None
                        continue
                    if ds<0:ds,dq=-ds,-dq
                    low=max(low,(dq-2*error)/ds);high=min(high,(dq+2*error)/ds)
        if not 0<low<=high or high/low>1.12:return None
        step=min(.00025,max(.00001,(high-low)/100));hyp=[]
        for s in np.arange(low,high+step*.5,step):
            offsets=observed-s*source;tl=offsets.max(0)-error;th=offsets.min(0)+error
            if np.any(tl>th):continue
            xs=np.linspace(tl[0],th[0],max(2,int(np.ceil((th[0]-tl[0])/.5))+1))
            ys=np.linspace(tl[1],th[1],max(2,int(np.ceil((th[1]-tl[1])/.5))+1))
            hyp.extend((s,x,y) for x in xs for y in ys)
            if len(hyp)>20000:return None
        if not hyp:return None
        hyp=np.asarray(hyp)
        residual=np.mean(np.sum((source[None,:,:]*hyp[:,None,0,None]+hyp[:,None,1:]-observed[None,:,:])**2,axis=2),axis=1)
        scale,tx,ty=hyp[int(np.argmin(residual))]
        matrix=np.array([[scale,0,tx],[0,scale,ty],[0,0,1]],float)
        return np.asarray(hyp),matrix,dict(basis='current-floor-common-chain-vertices',commonChains=len(pairs),commonVertices=len(source),scaleRange=[low,high],pointCoordinateErrorBoundPx=error)

    @staticmethod
    def _domain_from_vertices(src_pts, obs_pts, *, error=3.0):
        if len(src_pts) < 6:
            return None
        source = np.asarray(src_pts, float)
        observed = np.asarray(obs_pts, float)
        if len(source) > 8:
            c_s = np.median(source, axis=0)
            c_o = np.median(observed, axis=0)
            ds = source - c_s
            do = observed - c_o
            norms = np.hypot(ds[:, 0], ds[:, 1])
            valid = norms >= 40.0
            if int(valid.sum()) >= 4:
                s_est = float(np.median(np.hypot(do[valid, 0], do[valid, 1]) / norms[valid]))
                t_est = np.median(observed - s_est * source, axis=0)
                res = np.max(np.abs(observed - (s_est * source + t_est)), axis=1)
                inliers = res <= error
                if int(inliers.sum()) >= 6:
                    source, observed = source[inliers], observed[inliers]
        low, high = .03, 6.
        for i in range(len(source)):
            for j in range(i):
                for axis in (0, 1):
                    ds = source[i, axis] - source[j, axis]
                    dq = observed[i, axis] - observed[j, axis]
                    if abs(ds) < 1:
                        if abs(dq) > 2 * error:
                            return None
                        continue
                    if ds < 0:
                        ds, dq = -ds, -dq
                    low = max(low, (dq - 2 * error) / ds)
                    high = min(high, (dq + 2 * error) / ds)
        if not 0 < low <= high or high / low > 1.12:
            return None
        step = min(.0008, max(.00005, (high - low) / 16))
        hyp = []
        for s in np.arange(low, high + step * .5, step):
            offsets = observed - s * source
            tl = offsets.max(0) - error
            th = offsets.min(0) + error
            if np.any(tl > th):
                continue
            xs = np.linspace(tl[0], th[0], max(2, int(np.ceil((th[0] - tl[0]) / 1.0)) + 1))
            ys = np.linspace(tl[1], th[1], max(2, int(np.ceil((th[1] - tl[1]) / 1.0)) + 1))
            hyp.extend((s, x, y) for x in xs for y in ys)
            if len(hyp) > 20000:
                return None
        if not hyp:
            return None
        hyp = np.asarray(hyp)
        residual = np.mean(np.sum((source[None, :, :] * hyp[:, None, 0, None] + hyp[:, None, 1:] - observed[None, :, :]) ** 2, axis=2), axis=1)
        scale, tx, ty = hyp[int(np.argmin(residual))]
        matrix = np.array([[scale, 0., tx], [0., scale, ty], [0., 0., 1.]], float)
        evidence = dict(basis='current-floor-common-structure-vertices',
                        commonVertices=len(source), scaleRange=[low, high],
                        pointCoordinateErrorBoundPx=error, perCandidateFreeFit=False)
        return hyp, matrix, evidence

    @staticmethod
    def _domains_from_common_structure(frame, ctx, data, cancelled, *, scale_hint=None):
        """Locate the floor's invariant fixed structure (e.g. mine pit on B1/B2/B3)
        without map IDs or exit-gate glyphs, then verify via shared walls and
        unique pool-union corner vertices.
        """
        tmpl_info = data.get('commonTemplate')
        if tmpl_info is None or ctx is None:
            return []
        u_pts = tmpl_info['unionVertices']
        u_rays = tmpl_info['unionVertexRays']
        if len(u_pts) < 6:
            return []
        from single_map_structure import observed_corner_chains, current_part
        from structure_observation import observed_wall_fragment_edges
        all_nodes = current_part(frame, ctx, 'nodes') or []
        valid_nodes = [n for n in all_nodes if n.get('valid')]
        query = observed_corner_chains(frame, ctx)
        if len(query) < 4 and len(valid_nodes) < 8:
            return []
        obs_edge = observed_wall_fragment_edges(frame, ctx)
        obs_mask = (ctx['query'] > 0).astype(np.uint8)
        oh, ow = obs_mask.shape
        common_int_pts = tmpl_info['commonInteriorPoints']
        shared_pts = tmpl_info['sharedPoints']
        obs_edge_dist = cv2.distanceTransform((~obs_edge).astype(np.uint8), cv2.DIST_L2, 3)
        extent = np.array([[0., 0., 1.], [float(data['shape'][1]), float(data['shape'][0]), 1.]])

        def _is_narrow_domain(dom):
            _hyp, _matrix, ev = dom
            sr = ev.get('scaleRange') or []
            return bool(len(sr) == 2 and sr[0] > 0 and (sr[1] / sr[0]) <= 1.12)

        # Stage A0: Fast (~12ms) 2-corner straight-wall Hough matcher for partial fog
        # exploration (works even when 3-point chains collapse to 0 or 1 due to icons/fog).
        sp0 = tmpl_info.get('segP0')
        if sp0 is not None and len(sp0) and 8 <= len(valid_nodes) <= 90:
            sr0 = tmpl_info['segR0']
            sr1 = tmpl_info['segR1']
            slens = tmpl_info['segLens']
            sdirs = tmpl_info['segDirs']
            q_segs = []
            for n0 in all_nodes:
                if not n0.get('valid'):
                    continue
                n1 = all_nodes[n0['next']]
                if not n1.get('valid'):
                    continue
                p0 = np.asarray(n0['point'], float)
                p1 = np.asarray(n1['point'], float)
                seg_l = float(np.linalg.norm(p1 - p0))
                if seg_l >= 15.0:
                    q_segs.append((p0, seg_l, (p1 - p0) / seg_l, n0['rays'], n1['rays']))
            if len(q_segs) >= 3:
                buckets = {}
                sh_ok = isinstance(scale_hint, (int, float)) and 0.15 <= float(scale_hint) <= 1.5
                sh_val = float(scale_hint) if sh_ok else 0.0
                for qp0, q_len, qd, qr0, qr1 in q_segs:
                    if cancelled():
                        return []
                    ok = (((sdirs @ qd) >= 0.98)
                          & (np.min(np.sum(sr0 * qr0, axis=2), axis=1) >= 0.94)
                          & (np.min(np.sum(sr1 * qr1, axis=2), axis=1) >= 0.94))
                    for si in np.flatnonzero(ok):
                        s = q_len / float(slens[si])
                        if not (0.20 <= s <= 1.25):
                            continue
                        if sh_ok and not (sh_val * 0.90 <= s <= sh_val * 1.10):
                            continue
                        tr = qp0 - sp0[si] * s
                        bk = (int(round(s * 40)), int(round(tr[0] / 12.0)), int(round(tr[1] / 12.0)))
                        buckets.setdefault(bk, []).append((s, float(tr[0]), float(tr[1])))
                top_clusters = sorted(buckets.items(), key=lambda kv: len(kv[1]), reverse=True)[:10]
                obs_dil = cv2.dilate(obs_mask, np.ones((25, 25), np.uint8)) > 0
                hough_domains = []
                seen_hough = set()
                for _bk, votes in top_clusters:
                    if cancelled():
                        return []
                    if len(votes) < 2:
                        break
                    s = float(np.median([x[0] for x in votes]))
                    tx = float(np.median([x[1] for x in votes]))
                    ty = float(np.median([x[2] for x in votes]))
                    ci = np.rint(common_int_pts * s + np.array([tx, ty])).astype(int)
                    in_c = (ci[:, 0] >= 0) & (ci[:, 0] < ow) & (ci[:, 1] >= 0) & (ci[:, 1] < oh)
                    if int(in_c.sum()) < 15 or float(obs_mask[ci[in_c, 1], ci[in_c, 0]].mean()) < 0.12:
                        continue
                    # Verify the explored portion of the mine pit's 100%-shared walls actually matches obs_edge
                    proj = np.rint(shared_pts * s + np.array([tx, ty])).astype(int)
                    in_b = (proj[:, 0] >= 0) & (proj[:, 0] < ow) & (proj[:, 1] >= 0) & (proj[:, 1] < oh)
                    if int(in_b.sum()) < 10:
                        continue
                    exp_mask = obs_dil[proj[in_b, 1], proj[in_b, 0]]
                    exp_pts = proj[in_b][exp_mask]
                    if len(exp_pts) < 10:
                        continue
                    if float((obs_edge_dist[exp_pts[:, 1], exp_pts[:, 0]] <= 6.0).mean()) < 0.45:
                        continue
                    centers = u_pts * s + np.array([tx, ty])
                    src_l = []
                    obs_l = []
                    used_s = set()
                    for node in valid_nodes:
                        qpt = np.asarray(node['point'], float)
                        cand = np.flatnonzero(np.sum((centers - qpt) ** 2, axis=1) <= 10.0 ** 2)
                        if not len(cand):
                            continue
                        cand = cand[np.min(np.sum(u_rays[cand] * node['rays'], axis=2), axis=1) >= 0.94]
                        if len(cand) == 1 and int(cand[0]) not in used_s:
                            si = int(cand[0])
                            used_s.add(si)
                            src_l.append(u_pts[si])
                            obs_l.append(qpt)
                    min_corners = 6 if len(votes) >= 3 else 8
                    key = tuple(sorted(used_s))
                    if len(src_l) < min_corners or key in seen_hough:
                        continue
                    seen_hough.add(key)
                    dom = CommonCoordinateFilter._domain_from_vertices(src_l, obs_l, error=3.0)
                    if dom is not None and _is_narrow_domain(dom):
                        hough_domains.append(dom)
                    if len(hough_domains) >= 4:
                        break
                if hough_domains:
                    first_m = hough_domains[0][1]
                    if all(np.max(np.linalg.norm((extent @ (d[1] - first_m).T)[:, :2], axis=1)) <= 6.0 for d in hough_domains[1:]):
                        return hough_domains

        # Stage A: Fast (<15ms) near-mine-pit branch-chain seeder for partial exploration
        # (<=30 observed chains, e.g. player explored mine pit + 1-2 side branches in fog).
        near_c = tmpl_info.get('nearMineChains')
        near_r = tmpl_info.get('nearMineRays')
        near_lens = tmpl_info.get('nearMineLengths')
        near_ratios = tmpl_info.get('nearMineRatios')
        if near_c is not None and len(near_c) and len(query) <= 30:
            branch_domains = []
            seen_branch = set()
            q_lens = [np.linalg.norm(n['points'][[0, 2]] - n['points'][1], axis=1) for n in query]
            cand_seeds = []
            for qi, node in enumerate(query):
                if cancelled():
                    return []
                ql0, ql1 = float(q_lens[qi][0]), float(q_lens[qi][1])
                if ql0 < 12.0 or ql1 < 12.0:
                    continue
                q_ratio = ql0 / ql1
                ori = np.min(np.sum(near_r * node['rays'], axis=2), axis=1) >= 0.96
                rat = np.abs(near_ratios - q_ratio) <= 0.08 * q_ratio
                if isinstance(scale_hint, (int, float)) and 0.15 <= float(scale_hint) <= 1.5:
                    sh = float(scale_hint)
                    est_s = ql0 / np.maximum(near_lens[:, 0], 1e-6)
                    cand_idx = np.flatnonzero(ori & rat & (est_s >= sh * 0.90) & (est_s <= sh * 1.10))
                else:
                    cand_idx = np.flatnonzero(ori & rat)
                for si in cand_idx:
                    s0 = ql0 / float(near_lens[si, 0])
                    s1 = ql1 / float(near_lens[si, 1])
                    s = 0.5 * (s0 + s1)
                    if not (0.18 <= s <= 1.5) or abs(s0 - s1) / s > 0.08:
                        continue
                    tr = node['points'][1] - near_c[si, 1] * s
                    ci = np.rint(common_int_pts * s + tr).astype(int)
                    in_c = (ci[:, 0] >= 0) & (ci[:, 0] < ow) & (ci[:, 1] >= 0) & (ci[:, 1] < oh)
                    if int(in_c.sum()) < 15:
                        continue
                    ov = float(obs_mask[ci[in_c, 1], ci[in_c, 0]].mean())
                    if ov < 0.08:
                        continue
                    cand_seeds.append((ov, float(s), tr))
            cand_seeds.sort(key=lambda x: x[0], reverse=True)
            seen_seed_bucket = set()
            for ov, s, tr in cand_seeds:
                if cancelled():
                    return []
                bucket = (round(s, 2), int(round(tr[0] / 8.0)), int(round(tr[1] / 8.0)))
                if bucket in seen_seed_bucket:
                    continue
                seen_seed_bucket.add(bucket)
                # Match observed corner chains against near-mine-pit chains & union vertices
                centers = near_c[:, 1] * s + tr
                lengths = near_lens * s
                verts = {}
                matched_corners = 0
                for node in query:
                    qpt = node['points'][1]
                    ql = np.linalg.norm(node['points'][[0, 2]] - qpt, axis=1)
                    d2 = np.sum((centers - qpt) ** 2, axis=1)
                    c2 = np.flatnonzero(d2 <= 8.0 ** 2)
                    if not len(c2):
                        continue
                    ori2 = np.min(np.sum(near_r[c2] * node['rays'], axis=2), axis=1) >= 0.95
                    c2 = c2[ori2]
                    if not len(c2):
                        continue
                    adj2 = np.max(np.abs(lengths[c2] - ql), axis=1) <= 3.5
                    c2 = c2[adj2]
                    if len(c2) == 1:
                        si = int(c2[0])
                        matched_corners += 1
                        for a, b in zip(near_c[si], node['points']):
                            k = (int(round(a[0])), int(round(a[1])))
                            if k not in verts:
                                verts[k] = (a, b)
                if matched_corners < 4 or len(verts) < 6:
                    continue
                dkey = tuple(sorted(verts.keys()))
                if dkey in seen_branch:
                    continue
                seen_branch.add(dkey)
                src_l = [v[0] for v in verts.values()]
                obs_l = [v[1] for v in verts.values()]
                dom = CommonCoordinateFilter._domain_from_vertices(src_l, obs_l, error=3.0)
                if dom is not None and _is_narrow_domain(dom):
                    branch_domains.append(dom)
                if len(branch_domains) >= 4:
                    break
            if branch_domains:
                # Keep only consistent domains (avoid ambiguous 1-tile shift unless resolved)
                first_m = branch_domains[0][1]
                if all(np.max(np.linalg.norm((extent @ (d[1] - first_m).T)[:, :2], axis=1)) <= 6.0 for d in branch_domains[1:]):
                    return branch_domains

        # Stage B: Full-mine-pit multi-scale template fallback (uses full frame when ROI is smaller than template)
        if len(query) < 6:
            return []
        bx0, by0, bx1, by1 = ctx.get('observationBounds') or (0, 0, ow, oh)
        common_crop = tmpl_info['commonCrop']
        shared_crop = tmpl_info['sharedCrop']
        cx0, cy0 = tmpl_info['commonXY0']
        ch0, cw0 = common_crop.shape
        # Pad ROI moderately so partial mine pits at higher scale (e.g. 0.7x on 1440p) fit
        pad_x = max(24, int(cw0 * 0.25))
        pad_y = max(24, int(ch0 * 0.25))
        bx0 = max(0, int(bx0) - pad_x)
        by0 = max(0, int(by0) - pad_y)
        bx1 = min(ow, int(bx1) + pad_x)
        by1 = min(oh, int(by1) + pad_y)
        roi_w, roi_h = bx1 - bx0, by1 - by0
        if roi_w < 32 or roi_h < 32:
            return []
        common_f = common_crop.astype(np.float32)
        shared_dil = cv2.dilate(shared_crop.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(np.float32)
        obs_mask_roi = obs_mask[by0:by1, bx0:bx1]
        obs_edge_roi = obs_edge[by0:by1, bx0:bx1]
        obs_edge_dil = cv2.dilate(obs_edge_roi.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(np.float32)
        obs_mask_f = obs_mask_roi.astype(np.float32)

        def _make_feat(dscale):
            sw = max(8, int(round(roi_w / dscale)))
            sh = max(8, int(round(roi_h / dscale)))
            return (cv2.resize(obs_mask_f, (sw, sh), interpolation=cv2.INTER_AREA)
                    + 1.5 * cv2.resize(obs_edge_dil, (sw, sh), interpolation=cv2.INTER_AREA))

        def _eval_scale(s, feat, dscale, *, ox_base=bx0, oy_base=by0):
            tw = max(8, int(round(cw0 * s / dscale)))
            th = max(8, int(round(ch0 * s / dscale)))
            if tw >= feat.shape[1] - 2 or th >= feat.shape[0] - 2 or tw < 16 or th < 16:
                return None
            tmpl = (cv2.resize(common_f, (tw, th), interpolation=cv2.INTER_AREA)
                    + 1.5 * cv2.resize(shared_dil, (tw, th), interpolation=cv2.INTER_AREA))
            res = cv2.matchTemplate(feat, tmpl, cv2.TM_CCOEFF_NORMED)
            # Reject all-zero / near-empty padding patches where TM_CCOEFF_NORMED can return 1.0 (0/0).
            energy = cv2.matchTemplate((feat > 0.05).astype(np.float32), np.ones((th, tw), np.float32), cv2.TM_CCORR)
            res[energy < 0.15 * tw * th] = -1.0
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            tx = ox_base + max_loc[0] * dscale - cx0 * s
            ty = oy_base + max_loc[1] * dscale - cy0 * s
            return float(max_val), float(s), float(tx), float(ty)

        def _seeds_for_scales(scales, *, fine_mults=(0.96, 0.98, 1.0, 1.02, 1.04)):
            if cancelled():
                return []
            feat4 = _make_feat(4.0)
            scored = []
            for s in scales:
                if cancelled():
                    return []
                r = _eval_scale(s, feat4, 4.0)
                if r is not None and r[0] >= 0.45:
                    scored.append(r)
            if not scored:
                return []
            scored.sort(key=lambda x: x[0], reverse=True)
            feat2 = _make_feat(2.0)
            refined = []
            seen_s = []
            for _, s0, tx0, ty0 in scored:
                if any(abs(s0 - ps) / ps < 0.08 for ps in seen_s):
                    continue
                seen_s.append(s0)
                # Search only a local +-32px window around the coarse peak at 2x
                px0 = int(round((tx0 + cx0 * s0 - bx0) / 2.0)) - 20
                py0 = int(round((ty0 + cy0 * s0 - by0) / 2.0)) - 20
                px1 = int(round((tx0 + (cx0 + cw0) * s0 - bx0) / 2.0)) + 20
                py1 = int(round((ty0 + (cy0 + ch0) * s0 - by0) / 2.0)) + 20
                px0 = max(0, px0); py0 = max(0, py0)
                px1 = min(feat2.shape[1], px1); py1 = min(feat2.shape[0], py1)
                sub2 = feat2[py0:py1, px0:px1]
                for mult in fine_mults:
                    if cancelled():
                        return []
                    r = _eval_scale(s0 * mult, sub2, 2.0, ox_base=bx0 + px0 * 2.0, oy_base=by0 + py0 * 2.0)
                    if r is not None and r[0] >= 0.48:
                        refined.append(r)
                if len(seen_s) >= 2:
                    break
            refined.sort(key=lambda x: x[0], reverse=True)
            return [(s, np.array([tx, ty], float)) for _, s, tx, ty in refined[:2]]

        def _verify_seeds(seeds):
            domains = []
            seen_dom = set()
            for scale, tr in seeds:
                if cancelled():
                    return []
                ci = np.rint(common_int_pts * scale + tr).astype(int)
                in_c = (ci[:, 0] >= 0) & (ci[:, 0] < ow) & (ci[:, 1] >= 0) & (ci[:, 1] < oh)
                if int(in_c.sum()) < 40 or float(obs_mask[ci[in_c, 1], ci[in_c, 0]].mean()) < 0.70:
                    continue
                proj = np.rint(shared_pts * scale + tr).astype(int)
                in_b = (proj[:, 0] >= 0) & (proj[:, 0] < ow) & (proj[:, 1] >= 0) & (proj[:, 1] < oh)
                if int(in_b.sum()) < 40:
                    continue
                hit = obs_edge_dist[proj[in_b, 1], proj[in_b, 0]] <= 6.0
                if int(hit.sum()) < max(30, int(0.45 * int(in_b.sum()))):
                    continue
                centers = u_pts * scale + tr
                src_list = []
                obs_list = []
                used_s = set()
                for node in query:
                    qpt = node['points'][1]
                    d2 = np.sum((centers - qpt) ** 2, axis=1)
                    cand = np.flatnonzero(d2 <= 10.0 ** 2)
                    if not len(cand):
                        continue
                    ori = np.min(np.sum(u_rays[cand] * node['rays'], axis=2), axis=1) >= 0.95
                    cand = cand[ori]
                    if len(cand) == 1 and int(cand[0]) not in used_s:
                        si = int(cand[0])
                        used_s.add(si)
                        src_list.append(u_pts[si])
                        obs_list.append(qpt)
                key = tuple(sorted(used_s))
                if len(src_list) < 6 or key in seen_dom:
                    continue
                seen_dom.add(key)
                dom = CommonCoordinateFilter._domain_from_vertices(src_list, obs_list, error=3.0)
                if dom is not None and _is_narrow_domain(dom):
                    domains.append(dom)
            return domains

        if isinstance(scale_hint, (int, float)) and 0.15 <= float(scale_hint) <= 1.5:
            sh = float(scale_hint)
            hint_seeds = _seeds_for_scales([sh * m for m in (0.96, 1.0, 1.04)], fine_mults=(0.98, 1.0, 1.02))
            hint_domains = _verify_seeds(hint_seeds)
            if hint_domains:
                return hint_domains
        full_seeds = _seeds_for_scales(np.geomspace(0.20, 1.15, 28))
        return _verify_seeds(full_seeds)

    @staticmethod
    def _entrance_union_domain(frame, ctx, data, anchor, cancelled):
        """Gate first; retain scale intervals from ALL pool geometry, without IDs.
        Each source chain is in the same entrance-relative frame. The union is
        an over-approximation: different chains may come from different maps.
        It can weaken pruning, but cannot secretly select a winning layout.
        """
        from single_map_structure import observed_corner_chains
        source, rays = data['unionChains'], data['unionRays']
        if not len(source):
            return None
        center = np.asarray(anchor['center'], float)
        anchor_error = float(anchor.get('uncertaintyPx', 3.))
        if center.shape != (2,) or not np.isfinite(center).all() or not 0 <= anchor_error <= 20:
            return None
        # A complete observed chain supplies three independently located points.
        # The raster glyph supplies only center, never zoom.
        query = observed_corner_chains(frame, ctx)
        intervals, supporting_queries = [], set()
        tolerance = anchor_error + 3.
        for qi, node in enumerate(query):
            if cancelled():
                return None
            oriented = np.min(np.sum(rays * node['rays'], axis=2), axis=1) >= .95
            for chain in source[oriented]:
                observed = np.asarray(node['points']) - center
                lower, upper = .03, 6.
                for native, measured in zip(chain.ravel(), observed.ravel()):
                    if abs(native) < 1e-9:
                        if abs(measured) > tolerance:
                            upper = -1.; break
                        continue
                    a, b = (measured-tolerance)/native, (measured+tolerance)/native
                    lower, upper = max(lower, min(a,b)), min(upper, max(a,b))
                    if lower > upper:
                        break
                if 0 < lower <= upper:
                    intervals.append((lower, upper)); supporting_queries.add(qi)
        if not intervals:
            return None
        merged = []
        for lower, upper in sorted(intervals):
            if merged and lower <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], upper)
            else:
                merged.append([lower, upper])
        scales = []
        for lower, upper in merged:
            scales.extend(np.linspace(lower, upper, max(2, int(np.ceil((upper-lower)/.00025))+1)))
        offsets = np.linspace(-anchor_error, anchor_error, max(2, int(np.ceil(2*anchor_error)))+1)
        if len(scales)*len(offsets)**2 > 120000:
            return None  # Budget exhaustion is unknown, not uniqueness.
        hyp = np.array([(scale, center[0]+scale*data['origin'][0]+dx,
                         center[1]+scale*data['origin'][1]+dy)
                        for scale in scales for dx in offsets for dy in offsets])
        scale, tx, ty = hyp[len(hyp)//2]
        matrix = np.array([[scale,0.,tx],[0.,scale,ty],[0.,0.,1.]])
        evidence = dict(basis='entrance-plus-all-pool-chain-scale-union',
                        sourceUnionChains=len(source), observedSupportingChains=len(supporting_queries),
                        scaleRange=[merged[0][0],merged[-1][1]], scaleIntervalCount=len(merged),
                        scaleIntervals=merged[:32], pointCoordinateErrorBoundPx=3.,
                        anchorErrorPx=anchor_error, scaleFromGlyph=False,
                        perCandidateFreeFit=False)
        return hyp, matrix, evidence

    def reference_to_client(self, result, map_id, floor):
        """Native clean-mask pixel -> client pixel, for the SAME common pose.
        Returns a feasible representative even when poseAvailable is False.
        It is only a proposal: the SAME current observation and original
        residual validator must accept this exact matrix before display/lock.
        Never substitute an unconstrained per-map fit for this validation.
        Does not refine a candidate pose. A caller must still check frame/round
        ownership, floor, mode and resource key before using this matrix.
        """
        if (not result.get('coordinateVerified') or result.get('floor') != floor or
            result.get('mode') != self.mode or result.get('resourceKey') != self.resource_key or
            map_id not in result.get('evaluatedMapIds', ())):
            return None
        ref = self.provider(map_id, floor)
        entrance_xz = self._effective_image_to_entrance_xz(self.entries[map_id][floor], ref)
        xz_to_renderer = np.diag([1., -1., 1.])
        return np.asarray(result['matrixEntranceRendererToClient'], float) @ xz_to_renderer @ entrance_xz

    @staticmethod
    def _has_wall_contradiction(bad, spread, *, min_points=12, min_span=24, min_2d_span=12):
        """Accept either a 2D differing wall cluster or a continuous 1D straight wall."""
        if len(bad) < min_points or np.max(spread) < min_span:
            return False
        if np.min(spread) >= min_2d_span:
            return True
        pts = np.rint(bad).astype(int)
        x0, y0 = pts.min(axis=0)
        x1, y1 = pts.max(axis=0)
        local = np.zeros((int(y1 - y0) + 5, int(x1 - x0) + 5), dtype=np.uint8)
        local[pts[:, 1] - y0 + 2, pts[:, 0] - x0 + 2] = 1
        bridged = cv2.dilate(local, np.ones((7, 7), np.uint8))
        count, labels = cv2.connectedComponents(bridged, connectivity=8)
        cluster_min = max(8, min_points - 2)
        for cid in range(1, count):
            ys, xs = np.nonzero((labels == cid) & (local > 0))
            if len(xs) >= cluster_min and max(int(xs.max() - xs.min()), int(ys.max() - ys.min())) >= min_span:
                return True
        return False

    @staticmethod
    def _intersect_anchor(domain, anchor, origin):
        """Keep one shared feasible domain satisfying the independent gate."""
        hyp, matrix, evidence = domain
        center = np.asarray(anchor['center'], float)
        error = float(anchor.get('uncertaintyPx', 3.))
        if center.shape != (2,) or not np.isfinite(center).all() or not 0 <= error <= 20:
            return None
        entrance = hyp[:, 1:] - hyp[:, 0, None] * origin
        hyp = hyp[np.max(np.abs(entrance - center), axis=1) <= error + 1e-6]
        if not len(hyp):
            return None
        # Choose an actual feasible member, never an unverified averaged pose.
        nominal = np.array([matrix[0, 0], matrix[0, 2], matrix[1, 2]])
        distance = (hyp[:, 1:] - nominal[1:]) ** 2
        nearest = np.argmin(distance.sum(1) + 1e6 * (hyp[:, 0] - nominal[0]) ** 2)
        scale, tx, ty = hyp[nearest]
        matrix = np.array([[scale, 0., tx], [0., scale, ty], [0., 0., 1.]])
        evidence = dict(evidence, entranceAnchorApplied=True,
                        entranceCenterClient=center.tolist(), anchorErrorPx=error)
        return hyp, matrix, evidence

    def evaluate(self, frame, contexts, pool_ids, floor, *, anchor=None, scale_range=None,
                 scale_basis=None, scale_hint=None, cancelled=lambda:False):
        """Return contradiction IDs, never infer a new round or silently reset.
        contexts: production current_geometry dictionaries, already current-frame.
        anchor: optional {'center':[x,y], 'uncertaintyPx':3}; supplies no zoom.
        scale_range: explicit current-frame, candidate-independent map scale bound.
        scale_hint: optional round-acknowledged scale tried first with automatic
            fallback to the full domain if zooming causes all candidates to conflict.
        scale_basis must describe its evidence; glyph raster alone is rejected.
        """
        if (scale_range is None and scale_hint is not None and anchor is not None
                and isinstance(scale_hint, (int, float)) and 0.03 <= float(scale_hint) <= 6.0):
            s = float(scale_hint)
            hinted = self.evaluate(
                frame, contexts, pool_ids, floor, anchor=anchor,
                scale_range=(max(0.03, s * 0.96), min(6.0, s * 1.04)),
                scale_basis='round-acknowledged-scale-hint', scale_hint=None, cancelled=cancelled)
            if hinted.get('coordinateVerified') is True:
                return hinted
            if hinted.get('reason') == 'coordinate-work-obsolete':
                return hinted
            # If hinted scale conflicted (e.g. player zoomed) or failed to resolve,
            # fall through cleanly to the full un-hinted domain search.
        start=time.perf_counter();ids=tuple(sorted(set(pool_ids)))
        def result(reason,**kw):
            return dict(schemaVersion=1,mode=self.mode,resourceKey=self.resource_key,floor=floor,
                        evaluatedMapIds=list(ids),contradictedMapIds=[],unknownMapIds=list(ids),
                        coordinateVerified=False,identityAuthorized=False,reason=reason,
                        elapsedMs=(time.perf_counter()-start)*1000,**kw)
        supported_floors = getattr(self, 'supported_floors', frozenset(('-1', '-2', '-3', '-4')))
        if not ids or any(mid not in self.entries for mid in ids) or str(floor) not in supported_floors:return result('coordinate-scope-invalid')
        if cancelled():return result('coordinate-work-obsolete')
        try:data=self._pool(ids,floor,cancelled)
        except (KeyError,TypeError,ValueError,OSError) as e:return result('coordinate-resources-unavailable',detail=str(e))
        if data is None or cancelled():return result('coordinate-work-obsolete')
        from single_map_structure import current_part
        from structure_observation import (
            observed_wall_fragment_edges,
            explored_interior_mask,
            sample_interior_points,
            has_interior_contradiction,
        )
        from fast_structure_alignment import sample_edges
        solutions=[]
        for ctx in contexts:
            if cancelled():return result('coordinate-work-obsolete')
            if ctx is None:continue
            domain=None
            if anchor is not None and scale_range is not None and scale_basis not in (None,'glyph-raster','winner-map-fit'):
                center=np.asarray(anchor['center'],float);bounds=ctx.get('observationBounds')
                if bounds is None or not (bounds[0]-40<=center[0]<=bounds[2]+40 and bounds[1]-40<=center[1]<=bounds[3]+40):continue
                lower,upper=map(float,scale_range)
                if not 0<lower<=upper or upper/lower>1.12:continue
                error=float(anchor.get('uncertaintyPx',3));steps=np.arange(lower,upper+.000125,.00025)
                hyp=np.array([(s,center[0]+s*data['origin'][0]+dx,center[1]+s*data['origin'][1]+dy) for s in steps for dx in np.arange(-error,error+.01,1) for dy in np.arange(-error,error+.01,1)])
                if len(hyp)>20000:continue
                s=(lower+upper)/2;t=center+s*data['origin'];matrix=np.array([[s,0,t[0]],[0,s,t[1]],[0,0,1]])
                domain=(hyp,matrix,dict(basis='entrance-plus-'+scale_basis,scaleRange=[lower,upper],anchorErrorPx=error))
            if domain is None and anchor is not None and str(floor) in getattr(self, 'entry_floors', frozenset(('-1',))):
                domain = self._entrance_union_domain(frame,ctx,data,anchor,cancelled)
            domains = [domain] if domain is not None else self._domains_from_common(frame,ctx,data['prepared'],cancelled)
            if not domains and domain is None:
                domains = self._domains_from_common_structure(frame, ctx, data, cancelled, scale_hint=scale_hint)
            for domain in domains:
                if anchor is not None:
                    domain=self._intersect_anchor(domain,anchor,data['origin'])
                if domain is not None:solutions.append((ctx,*domain))
        if not solutions:return result('current-common-coordinate-unresolved')
        if len({id(solution[0]) for solution in solutions}) > 1:
            return result('current-observation-context-ambiguous')
        # Different scene islands proposing incompatible coordinates stay unknown.
        first=solutions[0];extent=np.array([[0,0,1],[data['shape'][1],data['shape'][0],1]])
        if anchor is None and any(np.max(np.linalg.norm((extent@(s[2]-first[2]).T)[:,:2],axis=1))>6 for s in solutions[1:]):return result('current-common-coordinate-ambiguous')
        ctx,_,matrix,evidence=first
        # Nearby validated domains still contribute their entire uncertainty.
        # Different coordinate basins were rejected above, never silently ranked.
        hyp=np.unique(np.concatenate([solution[1] for solution in solutions]),axis=0)
        if len(hyp)>120000:return result('current-common-coordinate-budget-exhausted')
        evidence=dict(evidence,validatedCommonDomains=len(solutions))
        edge=observed_wall_fragment_edges(frame,ctx).copy()
        if anchor is not None:
            x,y=map(lambda v:int(round(v)),anchor['center']);edge[max(0,y-20):y+21,max(0,x-20):x+21]=False
        diff_mask=data.get('difference')
        diff_client=None
        diff_points=np.empty((0,2),dtype=float)
        if diff_mask is not None and diff_mask.size:
            diff_client=cv2.warpAffine(diff_mask.astype(np.uint8),matrix[:2],(frame.shape[1],frame.shape[0]),flags=cv2.INTER_NEAREST)>0
            diff_edge=edge&diff_client
            if np.any(diff_edge):
                diff_points=sample_edges(diff_edge,250)
        global_points=sample_edges(edge,500)
        if len(diff_points):
            combined=np.vstack([diff_points,global_points])
            _,uniq=np.unique(np.rint(combined).astype(int),axis=0,return_index=True)
            points=combined[np.sort(uniq)]
        else:
            points=global_points
        interior_mask = explored_interior_mask(
            ctx.get('query'), ctx.get('observationBounds'), margin_px=12, anchor=anchor)
        interior_points = sample_interior_points(
            interior_mask, limit=200, priority_mask=diff_client, priority_limit=120)
        if len(points)<24 and len(interior_points)<20:return result('current-structure-insufficient')
        projected = extent[None,:,:2]*hyp[:,None,0,None] + hyp[:,None,1:]
        pose_available = bool(np.max(np.linalg.norm(projected-(extent@matrix.T)[:,:2],axis=2)) <= 6.)
        wall_tol = 7.5 if pose_available else 8.0
        wall_min_pts = 11 if pose_available else 12
        wall_min_span = 20 if pose_available else 24
        checks=[];contradicted=[];h,w=data['shape']
        void_fields = data.get('voidFields') or [None] * len(data['ids'])
        nom = np.array([matrix[0, 0], matrix[0, 2], matrix[1, 2]], dtype=float)
        for mid,field,void_field in zip(data['ids'],data['fields'],void_fields):
            fh, fw = field.shape[:2]
            ds_x = fw / float(w)
            ds_y = fh / float(h)
            bad = np.empty((0, 2), dtype=float)
            spread = np.zeros(2)
            wall_explicit = False
            if len(points) >= 12:
                # Exact short-circuit: evaluate nominal pose (member of hyp) first to prune inlier points.
                xy0 = np.rint((points - nom[1:]) / nom[0]).astype(int)
                ok0 = (xy0[:, 0] >= 0) & (xy0[:, 0] < w) & (xy0[:, 1] >= 0) & (xy0[:, 1] < h)
                fx0 = np.clip(np.rint(xy0[:, 0] * ds_x).astype(int), 0, fw - 1)
                fy0 = np.clip(np.rint(xy0[:, 1] * ds_y).astype(int), 0, fh - 1)
                d0 = field[fy0, fx0] * nom[0]
                d0[~ok0] = 10000
                active_pts = points[d0 > wall_tol]
                if len(active_pts) >= wall_min_pts:
                    for startidx in range(0,len(hyp),512):
                        if cancelled():return result('coordinate-work-obsolete')
                        batch=hyp[startidx:startidx+512];xy=np.rint((active_pts[None,:,:]-batch[:,None,1:])/batch[:,None,0,None]).astype(int)
                        ok=(xy[:,:,0]>=0)&(xy[:,:,0]<w)&(xy[:,:,1]>=0)&(xy[:,:,1]<h)
                        fx = np.clip(np.rint(xy[:,:,0] * ds_x).astype(int), 0, fw - 1)
                        fy = np.clip(np.rint(xy[:,:,1] * ds_y).astype(int), 0, fh - 1)
                        distances=field[fy, fx]*batch[:,None,0];distances[~ok]=10000
                        active_pts=active_pts[distances.min(0)>wall_tol]
                        if len(active_pts)<wall_min_pts:
                            break
                bad=active_pts
                spread=np.ptp(bad,axis=0) if len(bad) else np.zeros(2)
                wall_explicit=self._has_wall_contradiction(
                    bad, spread, min_points=wall_min_pts, min_span=wall_min_span,
                    min_2d_span=12)
            interior_bad = np.empty((0, 2), dtype=float)
            interior_explicit = False
            if not wall_explicit and void_field is not None and len(interior_points) >= 16:
                vh, vw = void_field.shape[:2]
                vds_x = vw / float(w)
                vds_y = vh / float(h)
                xy0 = np.rint((interior_points - nom[1:]) / nom[0]).astype(int)
                ok0 = (xy0[:, 0] >= 0) & (xy0[:, 0] < w) & (xy0[:, 1] >= 0) & (xy0[:, 1] < h)
                vfx0 = np.clip(np.rint(xy0[:, 0] * vds_x).astype(int), 0, vw - 1)
                vfy0 = np.clip(np.rint(xy0[:, 1] * vds_y).astype(int), 0, vh - 1)
                vd0 = void_field[vfy0, vfx0] * nom[0]
                vd0[~ok0] = 10000
                active_ip = interior_points[vd0 > 16.0]
                if len(active_ip) >= 16:
                    for startidx in range(0, len(hyp), 512):
                        if cancelled():return result('coordinate-work-obsolete')
                        batch=hyp[startidx:startidx+512];xy=np.rint((active_ip[None,:,:]-batch[:,None,1:])/batch[:,None,0,None]).astype(int)
                        ok=(xy[:,:,0]>=0)&(xy[:,:,0]<w)&(xy[:,:,1]>=0)&(xy[:,:,1]<h)
                        vfx = np.clip(np.rint(xy[:,:,0] * vds_x).astype(int), 0, vw - 1)
                        vfy = np.clip(np.rint(xy[:,:,1] * vds_y).astype(int), 0, vh - 1)
                        vdist=void_field[vfy, vfx]*batch[:,None,0];vdist[~ok]=10000
                        active_ip=active_ip[vdist.min(0)>16.0]
                        if len(active_ip)<16:
                            break
                interior_bad = active_ip
                interior_explicit = has_interior_contradiction(interior_bad, min_points=16, min_span_px=28)
            explicit = wall_explicit or interior_explicit
            if explicit:contradicted.append(mid)
            kind = ('wall+interior' if (wall_explicit and interior_explicit)
                    else 'wall' if wall_explicit else 'interior' if interior_explicit else 'none')
            checks.append(dict(
                mapId=mid, unavoidableMissCount=int(len(bad)), sampleCount=len(points),
                unavoidableSpanPx=spread.tolist(), interiorViolationCount=int(len(interior_bad)),
                interiorSampleCount=len(interior_points), contradictionKind=kind,
                explicitContradiction=explicit))
        if cancelled():return result('coordinate-work-obsolete')
        if len(contradicted)==len(ids):return result('coordinate-or-catalogue-conflict',candidateChecks=checks)
        shift=np.eye(3);shift[:2,2]=-data['origin'];common=matrix@shift
        return dict(schemaVersion=1,mode=self.mode,resourceKey=self.resource_key,floor=floor,evaluatedMapIds=list(ids),
                    contradictedMapIds=contradicted,unknownMapIds=[i for i in ids if i not in contradicted],coordinateVerified=True,poseAvailable=pose_available,
                    matrixEntranceRendererToClient=common.tolist(),selectedContextIndex=next(i for i,c in enumerate(contexts) if c is ctx),coordinateEvidence=dict(evidence,sharedHypothesisCount=len(hyp),perCandidateFreeFit=False),
                    candidateChecks=checks,identityAuthorized=False,reason='same-coordinate-positive-contradictions-only',elapsedMs=(time.perf_counter()-start)*1000)
