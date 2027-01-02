"""Produce only Android-derived route graphs (no artwork) from a pinned commit.

Outputs remain in the private, inventoried resource root, not source control.
"""
import argparse
import gzip
import hashlib
import json
import pprint
import re
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'app'))
from route_plaza_registration import CLASSIC_S0, LEGACY_S0

PREFIX = 'mobile/app/src/main/assets/'
RESOURCE_PREFIX = 'assets/route-planner/'

def generate(android, commit, output, lock, model_commit=None):
    if any(not re.fullmatch("[0-9a-f]{40}", revision) for revision in (commit, model_commit or commit)):
        raise ValueError("Pin both Android revisions by full Git object ID")
    def read(relative, revision=commit):
        return subprocess.check_output(['git', '-C', str(android), 'show', f'{revision}:{PREFIX}{relative}'])
    def digest(raw):
        return hashlib.sha256(raw).hexdigest()
    classic_rows = {row['mapId']: row for row in json.loads(read('pcport/readable-artwork.json'))['classic']
                    if row['difficulty'] == 'hard'}
    records = {}
    for cat, prefix in [('classic-route-editor/catalog.json', ''), ('nightmare-route-editor/catalog.json', 'nightmare-route-editor/'),
                        ('season-route-editor/catalog.json', '')]:
        for template in json.loads(read(cat))['templates']:
            tid = template['id']
            if tid in CLASSIC_S0:
                source = CLASSIC_S0[tid][0]
                mid, scope = 'difficult-' + source, 'classic-hard'
                regs = {str(f['gameFloor']): (f['layerMaskSha256'], tuple(f['imageSize']), tuple(f['matrixImageToNative']))
                        for f in classic_rows[source]['floors']}
            elif tid in LEGACY_S0:
                mid, _, legacy = LEGACY_S0[tid]
                scope = 'legacy-nightmare'
                regs = {f: (mask, (size[1], size[0]), matrix) for f, (size, mask, matrix) in legacy.items()}
            elif cat.startswith('season-'):
                mid, scope = template['mapId'], 'season-s1-' + template['difficulty']
                regs = {}
            else:
                continue
            paths = {}
            for floor in template['floors']:
                path = prefix + floor['navigation']
                raw = read(path)
                if floor.get('navigationSha256'):
                    assert digest(raw) == floor['navigationSha256']
                nav = json.loads(raw)
                assert (nav['width'], nav['height']) == (floor['width'], floor['height'])
                paths[path] = nav
            data = dict(template=template, navigation=paths)
            encoded = gzip.compress(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                               separators=(',', ':')).encode(), compresslevel=9, mtime=0)
            # Normalize gzip OS byte (stable on all Python/platform combinations).
            encoded = encoded[:9] + b'\xff' + encoded[10:]
            relative = RESOURCE_PREFIX + scope + '/' + mid + '.json.gz'
            target = output / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded)
            records[(scope,mid)] = (relative, digest(encoded), regs)
    lock.write_text('"""Generated immutable Android route graph resource lock."""\n'
                    + f'SOURCE_COMMIT = {commit!r}\nGRAPH_MODEL_SHA256 = {digest(read("nightmare-route-model.js"))!r}\n'
                    + f'MODEL_COMMIT = {model_commit or commit!r}\n'
                    + f'MODEL_SHA256 = {digest(read("nightmare-route-model.js", model_commit or commit))!r}\nDRAFT_SHA256 = {digest(read("nightmare-route-draft.js"))!r}\n'
                    + 'PLANNER_RESOURCES = ' + pprint.pformat(records, width=120, sort_dicts=True) + '\n',
                    encoding='utf-8')
    print(f'{len(records)} graphs, {sum((output/v[0]).stat().st_size for v in records.values())} bytes')

if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('android', type=Path); p.add_argument('commit'); p.add_argument('output', type=Path)
    p.add_argument('lock', type=Path)
    p.add_argument('--model-commit', help='Reviewed JS model revision when retaining historical graphs')
    a = p.parse_args()
    generate(a.android, a.commit, a.output, a.lock, a.model_commit)
