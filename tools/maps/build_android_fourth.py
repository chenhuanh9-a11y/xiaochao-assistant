"""Generate locked, private S1 fourth-floor graphs from a reviewed Android commit.

The public registration includes only identities, dimensions and hashes. Route
coordinates, doors, cart targets and grid data stay in the private asset root.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import pprint
import re
import subprocess


def require(condition, key):
    if not condition:
        raise ValueError(f"Invalid fourth floor resource: {key}")


def stair_ports(guide, grid, mid):
    """Use the labelled cell on the room's own side, never snap through the wall."""
    def decode(field):
        values = grid[field]
        return [value for value, count in zip(values[::2], values[1::2]) for _ in range(count)]
    labels, edges = decode("labels"), decode("edges")
    result = []
    for a, b, kind in guide["edges"]:
        if a[0] == b[0] or "b4" not in (a[0], b[0]):
            continue
        lower, upper = (a, b) if a[0] == "b4" else (b, a)
        require(kind == "楼梯" and upper[0] == "b3", mid)
        _, room, x, y = lower
        options = []
        for row in range(int(y // 4)-1, int(y // 4)+2):
            for col in range(int(x // 4)-1, int(x // 4)+2):
                if not (0 <= row < grid["rows"] and 0 <= col < grid["cols"]):
                    continue
                cell = row * grid["cols"] + col
                distance = math.hypot(col*4+2-x, row*4+2-y)
                if distance <= 6 and labels[cell] == room+1 and edges[cell]:
                    options.append((distance, -cell))
        require(options, mid)
        result.append([lower[2:], upper[2:], -min(options)[1]])
    return result


def generate(android, commit, output, lock):
    require(re.fullmatch("[0-9a-f]{40}", commit), "pin the Android commit")

    def read(name):
        return subprocess.check_output(["git", "-C", str(android), "show",
                                        f"{commit}:mobile/app/src/main/assets/{name}"])

    positioned = json.loads(read("season-maps/s1/catalog.json"))["maps"]
    templates = json.loads(read("season-route-editor/catalog.json"))["templates"]
    catalog = {row["id"]: (row["difficulty"], row["name"]) for row in positioned}
    require(len(catalog) == len(positioned) == len(templates)
            and catalog == {row["mapId"]: (row["difficulty"], row["name"]) for row in templates},
            "positioned/editor map labels")
    require(all(re.fullmatch("[0-9]+", mid) and mode in ("hard", "nightmare")
                and re.fullmatch(r"(困难|噩梦) [0-9]{2}", label) for mid, (mode, label) in catalog.items()),
            "fixed labels")
    extended = {row["id"] for row in positioned if any(f["id"] == "b4" for f in row["floors"])}
    maps = json.loads(read("room-guides.json"))
    carts = json.loads(read("b4-minecarts.json"))
    grids = json.loads(read("season-b4-grid.json"))
    require(carts["schema"] == "s1-b4-minecarts-v1" and extended == grids.keys() == carts["maps"].keys(),
            "index")
    registrations = {}
    for mid, grid in sorted(grids.items()):
        require(re.fullmatch("[0-9]+", mid) and grid["source"]["registeredMapId"] == mid, mid)
        guide, cart = maps[mid], carts["maps"][mid]
        plane = guide["floors"]["b4"]
        size = grid["width"], grid["height"]
        require(size == (grid["cols"] * 4, grid["rows"] * 4) and grid["step"] == 4
                and 0 < grid["cols"] * grid["rows"] <= 1_000_000
                and all(size == (x["width"], x["height"]) for x in (plane, cart)), mid)
        require(cart["image"] == plane["image"] == f"season-maps/s1/{mid}/b4.png"
                and cart["imageToNative"] == plane["matrix"] == [1, 0, 0, 0, 1, 0]
                and hashlib.sha256(read(plane["image"])).hexdigest() == plane["sha"] == grid["sha"] == cart["imageSha256"]
                and guide["signature"] == grid["signature"]
                and re.fullmatch("[0-9a-f]{64}", cart["layerMaskSha256"])
                and re.fullmatch("[0-9a-f]{64}", grid["signature"]), mid)
        for field in ("edges", "labels"):
            runs = grid[field]
            require(len(runs) % 2 == 0 and all(type(v) is int and v >= 0 for v in runs)
                    and min(runs[1::2]) >= 1 and sum(runs[1::2]) == grid["cols"] * grid["rows"], mid)
        doors = [[a[1], b[1], a[2], a[3]] for a, b, _ in guide["edges"] if a[0] == b[0] == "b4"]
        require(doors and len(cart["items"]) <= 1, mid)
        marker = None
        if cart["items"]:
            row = cart["items"][0]
            tx, ty = row["target"]
            require(row["kind"] == "room" and row["label"] == "矿车" and row["sourceRoomConfigId"] == 20617
                    and all(type(n) is int and n % 60 == 30 and 0 <= n < extent
                            for n, extent in zip((tx, ty), size))
                    and plane["cells"].get(f"{tx // 60},{ty // 60}") == row["room"]
                    and any(row["room"] in (a, b) and math.hypot(x-row["x"], y-row["y"]) < 1
                            for a, b, x, y in doors), mid)
            marker = {key: row[key] for key in ("x", "y", "target", "room")}
        payload = json.dumps(dict(grid=grid, doors=doors, cart=marker, stairs=stair_ports(guide, grid, mid)),
                             sort_keys=True, separators=(",", ":")).encode()
        relative = f"assets/route-planner/fourth/{mid}.json"
        path = output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(payload)
        registrations[mid] = (size, grid["signature"], plane["sha"], cart["layerMaskSha256"], relative,
                              hashlib.sha256(payload).hexdigest())
    lock.write_text('"""Generated fourth-floor bindings. No artwork or routing data."""\n'
                    f'SOURCE_COMMIT = {commit!r}\n'
                    'SEASON_MAPS = ' + pprint.pformat(catalog, width=100, sort_dicts=True) + '\n'
                    'FOURTH = ' + pprint.pformat(registrations, width=110, sort_dicts=True) + '\n',
                    encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("android", type=Path)
    parser.add_argument("commit")
    parser.add_argument("output", type=Path)
    parser.add_argument("lock", type=Path)
    generate(**vars(parser.parse_args()))
