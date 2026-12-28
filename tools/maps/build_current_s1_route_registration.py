"""Generate static route identity/coordinate registration from a reviewed Android checkout."""
import argparse
import hashlib
import json
import math
import pprint
import re
import subprocess
from pathlib import Path

ASSETS = 'mobile/app/src/main/assets/'
HEX = re.compile(r'[0-9a-f]{64}')

def generate(android: Path, commit: str) -> str:
    def read(relative):
        return subprocess.check_output(['git', '-C', str(android), 'show', f'{commit}:{ASSETS}{relative}'])
    catalog = json.loads(read('season-route-editor/catalog.json'))
    result = {}
    for template in catalog['templates']:
        mid = template['mapId']
        assert template['id'] == f'season-s1-{mid}' and mid not in result
        pair = template['navigationSignature'], template['floorAssociationSignature']
        assert all(HEX.fullmatch(s) for s in pair)
        floors = {}
        for floor in template['floors']:
            raw = read(floor['navigation'])
            assert hashlib.sha256(raw).hexdigest() == floor['navigationSha256']
            nav = json.loads(raw)
            grid = nav['cols'], nav['step'], nav['width'], nav['height']
            assert nav['version'] == 1 and tuple(grid[2:]) == (floor['width'], floor['height'])
            assert grid[0] == math.ceil(grid[2] / grid[1]) and nav['rows'] == math.ceil(grid[3] / grid[1])
            registration = floor['displayRegistration']
            assert registration['source'] == 'season-s1' and registration['nativeMapId'] == f'readable-s1-{mid}'
            mask = registration['layerMaskSha256']
            matrix = tuple(registration['imageToNative'])
            assert HEX.fullmatch(mask) and len(matrix) == 6 and all(math.isfinite(n) for n in matrix)
            assert abs(matrix[0] * matrix[4] - matrix[1] * matrix[3]) > 1e-6
            floors[str(floor['gameFloor'])] = grid, mask, matrix
        result[mid] = (pair, floors)
    return ('"""Generated Android S1 registration; no raw map artwork/navigation data."""\n'
            f'SOURCE_COMMIT = {commit!r}\n'
            'S1_CURRENT = ' + pprint.pformat(result, width=120, sort_dicts=True) + '\n')

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('android', type=Path)
    parser.add_argument('commit')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.write_text(generate(args.android, args.commit), encoding='utf-8')
