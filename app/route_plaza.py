"""Route plaza: nightmare route galleries shared through the Android app's service.

Listing is public (``GET /v1/community/map-galleries`` with
``content_kind=nightmare-routes``); a download needs a signed-in account and
returns a short-lived link to a ZIP whose only member is ``map-gallery.json``
(package schema 3). Each map's ``routePlan`` stores targets as cells of the
Android editor's navigation grid on the same legacy template art this app's
custom map package uses, so a cell converts to native pixels with the
package's per-floor image matrix:

    image x = min(width - 1, (cell % cols) * 2 + 1),  cols = ceil(width / 2)

Only the ordered targets (room/via, colour, new-start) are kept; legs are
replanned on this app's road data, exactly like targets placed by hand.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import re
from urllib import error, request
from urllib.parse import urlencode, urljoin, urlsplit
import zipfile
import zlib

import numpy as np

from account_service import AccountError, AccountService, USER_AGENT, _OPENER, api_root, call, quoted
from custom_maps import DEFAULT_COLOR, MAX_POINTS, CustomMapLibrary, RouteError
from route_plaza_navigation import NAVIGATION_VERSION, TEMPLATES as NAVIGATION_TEMPLATES

from route_scopes import SCOPES, scope_for

CONTENT_KIND = "nightmare-routes"
PACKAGE_SCHEMA = 3
MANIFEST_NAME = "map-gallery.json"
GRID_STEP = 2  # Only the registered grids with this coordinate contract are accepted.
NAVIGATION_UPDATE_MESSAGE = "这张路线的底图版本与 PC 不匹配，请更新 PC 版/资源包"
FLOORS = {"minus-1": "B1", "-1": "B1", "1": "1", "2": "2"}
TEMPLATE = re.compile(r"^nightmare-layout-(0[1-9]|[12]\d)$")  # 28/29 are the 2.104.3085069 maps.
COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024
MAX_MANIFEST_BYTES = 6 * 1024 * 1024
DOWNLOAD_HOST_SUFFIX = ".aliyuncs.com"
TIMEOUT_SECONDS = 30
PUBLIC_COVER_PREFIX = "/v1/community/map-gallery-covers/"
MAX_COVER_BYTES = 256 * 1024


@dataclass(frozen=True)
class PlazaRoute:
    version_id: str
    work_id: str
    revision: int
    title: str
    description: str
    author: str
    map_count: int
    download_count: int
    updated_at: str
    scenario: str = "lady-of-misfortune"
    mode: str = "nightmare"
    like_count: int = 0
    comment_count: int = 0
    cover_url: str = ""

    @property
    def updated_date(self) -> str:
        return self.updated_at[:10]

    def work_revision_delta(self, local) -> int:
        """Zero also covers incomparable legacy records. Never mix package and work counters."""
        current = _count(local.get("workRevision"))
        if not current or not self.revision or local.get("workId") != self.work_id:
            return 0
        return self.revision - current

    @property
    def scope(self):
        return scope_for(self.scenario, self.mode)

    @property
    def key(self) -> str:
        scope = self.scope
        return self.version_id if scope.id == "legacy-nightmare" else f"{self.version_id}:{scope.id}"


def _text(value, limit) -> str:
    return str(value).strip()[:limit] if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def cover_path(version_id, mode):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", version_id) or mode not in ("hard", "nightmare"):
        return ""
    return f"{PUBLIC_COVER_PREFIX}{version_id}/{mode}.webp"


def _cover_url(value, path):
    if not path or not isinstance(value, str) or not value or len(value) > 2048:
        return ""
    expected = urljoin(api_root(), path)
    return expected if value in (path, expected) else ""


def fetch_public_cover(url):
    """Read one immutable public image without using the account or download API."""
    path = urlsplit(url).path
    if not path.startswith(PUBLIC_COVER_PREFIX) or _cover_url(url, path) != url:
        return None
    req = request.Request(url, headers={"Accept": "image/webp", "User-Agent": USER_AGENT})
    try:
        with _OPENER.open(req, timeout=4) as response:
            if response.headers.get_content_type() != "image/webp":
                return None
            data = response.read(MAX_COVER_BYTES + 1)
    except (error.URLError, OSError):
        return None
    return data if 0 < len(data) <= MAX_COVER_BYTES else None


def parse_summary(row, *, scope_id="legacy-nightmare") -> PlazaRoute | None:
    scope = SCOPES[scope_id]
    if not isinstance(row, dict) or row.get("content_kind") != CONTENT_KIND or row.get("status") != "approved":
        return None
    version_id, work_id = _text(row.get("id"), 64), _text(row.get("work_id"), 64)
    modes = row.get("modes") or ["nightmare"]
    if (not version_id or not work_id or not isinstance(modes, list) or scope.mode not in modes
            or row.get("scenario", "lady-of-misfortune") != scope.scenario):
        return None
    covers = row.get("cover_urls")
    cover = row.get("cover_url") if len(modes) == 1 else None
    if isinstance(covers, dict):
        cover = covers.get(scope.mode)
    return PlazaRoute(version_id=version_id, work_id=work_id, revision=_count(row.get("revision")),
                      title=_text(row.get("title"), 80) or "未命名路线", description=_text(row.get("description"), 500),
                      author=_text(row.get("owner_username"), 40) or "匿名",
                      map_count=_count(row.get(scope.mode + "_map_count")), download_count=_count(row.get("download_count")),
                      updated_at=_text(row.get("updated_at"), 40), scenario=scope.scenario, mode=scope.mode,
                      like_count=_count(row.get("like_count")), comment_count=_count(row.get("comment_count")),
                      cover_url=_cover_url(cover, cover_path(version_id, scope.mode)))


def list_routes(query: str = "", *, api=call, scope_id="legacy-nightmare", sort="latest") -> list[PlazaRoute]:
    if sort not in ("latest", "likes", "comments"):
        raise AccountError("路线排序无效")
    scopes = tuple(SCOPES.values()) if scope_id is None else (SCOPES[scope_id],)
    params = dict(content_kind=CONTENT_KIND, limit=100 if scope_id is None else 50, sort=sort)
    if query := str(query or "").strip()[:80]:
        params["query"] = query
    routes = []
    seen = set()
    first_error = None
    succeeded = 0
    # Query per scope (scenario + mode) so hard/nightmare modes each get their
    # full limit and an unsupported future season (e.g. season-s2) cannot fail S0/S1.
    for scope in scopes:
        query_params = dict(params, scenario=scope.scenario, mode=scope.mode)
        try:
            rows = api("GET", "/v1/community/map-galleries?" + urlencode(query_params))
        except AccountError as error:
            if scope_id is not None:
                raise
            if first_error is None:
                first_error = error
            continue
        if not isinstance(rows, list):
            if scope_id is not None:
                raise AccountError("路线广场返回的内容无法识别")
            if first_error is None:
                first_error = AccountError("路线广场返回的内容无法识别")
            continue
        succeeded += 1
        for row in rows:
            route = parse_summary(row, scope_id=scope.id)
            if route is not None:
                key = (route.scope.id, route.version_id)
                if key not in seen:
                    seen.add(key)
                    routes.append(route)
    if succeeded == 0 and first_error is not None:
        raise first_error
    if scope_id is None:
        metric = {"likes": "like_count", "comments": "comment_count"}.get(sort, "")
        routes.sort(key=lambda route: (getattr(route, metric, 0), _updated_time(route.updated_at)), reverse=True)
    return routes


def _updated_time(value: str) -> datetime:
    try:
        date = datetime.fromisoformat(value)
        return date if date.tzinfo else date.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


# Download -------------------------------------------------------------------
def _download_url_allowed(url: str) -> bool:
    """Object storage or the local test origin. The parsed host must be the dialed host.

    A suffix check alone accepts ``https://evil.example\\@bucket.aliyuncs.com``
    and ``https://evil.example%00.aliyuncs.com``. urllib then uses the raw
    authority, which is not that host. Uploads and downloads both use this gate.
    """
    if (not isinstance(url, str) or not url or "\\" in url
            or any(ord(character) <= 32 or ord(character) == 127 for character in url)):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.username is not None or parts.password is not None or parts.fragment:
        return False
    root = urlsplit(api_root())
    if root.scheme == "http":  # Local test server: only its own origin.
        try:
            root_port = root.port
        except ValueError:
            return False
        return parts.scheme == "http" and parts.hostname == root.hostname and port == root_port
    host = parts.hostname or ""
    return (parts.scheme == "https" and port in (None, 443)
            and re.fullmatch(r"[a-z0-9.-]{1,253}", host) is not None
            and host.endswith(DOWNLOAD_HOST_SUFFIX) and not host.startswith(".")
            and ".." not in host)


class _DownloadRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Validate each hop before urllib can issue its next request. Checking
        # response.geturl() alone is too late: the other host was already called.
        if not _download_url_allowed(newurl):
            fp.close()
            raise AccountError("下载地址被转到了其他站点")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_archive(url: str, expected_bytes: int, expected_sha256: str) -> bytes:
    """The signed object, checked against the server's package record. No token is sent."""
    if not _download_url_allowed(url):
        raise AccountError("下载地址不受信任")
    if not 0 < expected_bytes <= MAX_ARCHIVE_BYTES:
        raise AccountError("路线包大小超出上限")
    req = request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with request.build_opener(_DownloadRedirect).open(req, timeout=TIMEOUT_SECONDS) as response:
            if not _download_url_allowed(response.geturl()):
                raise AccountError("下载地址被转到了其他站点")
            data = response.read(expected_bytes + 1)
    except error.HTTPError as failure:
        raise AccountError("下载链接已失效，请重试" if failure.code in (403, 404) else
                           f"下载失败（{failure.code}）") from None
    except (error.URLError, TimeoutError, OSError):
        raise AccountError("网络连接失败，请检查网络后重试") from None
    if len(data) != expected_bytes or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise AccountError("路线包校验失败，请重试")
    return data


def _archive_manifest(archive: bytes, package: dict) -> dict:
    """Decode the same single, bounded manifest for files and granted downloads."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            members = bundle.infolist()
            if [member.filename for member in members] != [MANIFEST_NAME]:
                raise AccountError("路线包内容不符合格式")
            size = members[0].file_size
            if size > MAX_MANIFEST_BYTES or size != package.get("manifest_bytes", size):
                raise AccountError("路线包内容大小不符")
            raw = bundle.read(MANIFEST_NAME)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError):
        raise AccountError("路线包已损坏或格式不受支持，请重新下载") from None
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise AccountError("路线包内容无法识别") from None
    if not isinstance(manifest, dict):
        raise AccountError("路线包内容不符合格式")
    return manifest


def read_local_manifest(archive: bytes, scope) -> dict:
    """A local file has no download grant. Check the selected context independently."""
    manifest = _archive_manifest(archive, {})
    if (manifest.get("scenario", "lady-of-misfortune"), manifest.get("mode")) != (scope.scenario, scope.mode):
        raise AccountError("请先选择路线包对应的场景与难度")
    package = dict(package_id=manifest.get("packageId"), revision=manifest.get("revision"))
    return _verify_manifest(manifest, scope, package, manifest.get("workId"))


def read_manifest(archive: bytes, package: dict, version: dict) -> dict:
    manifest = _archive_manifest(archive, package)
    scope = scope_for(version.get("scenario", "lady-of-misfortune"), package.get("mode", "nightmare"))
    return _verify_manifest(manifest, scope, package, version.get("work_id"))


def _verify_manifest(manifest, scope, package, work_id):
    expected = dict(schemaVersion=scope.schema_version, contentKind=CONTENT_KIND, mode=scope.mode,
                    packageId=package.get("package_id"), revision=package.get("revision"), workId=work_id)
    if any(manifest.get(key) != value for key, value in expected.items()):
        raise AccountError("路线包与广场记录不一致")
    if scope.schema_version == 4 and (manifest.get("routeCatalogId"), manifest.get("scenario")) != (scope.id, scope.scenario):
        raise AccountError("路线包场景与下载授权不一致")
    if not isinstance(manifest.get("maps"), list) or not 1 <= len(manifest["maps"]) <= scope.max_maps:
        raise AccountError("路线包地图数量异常")
    # Local file exchange and older receipts can omit the counts. If granted,
    # compare them to the entire manifest, before filtering retired templates.
    for field, count in (("map_count", len(manifest["maps"])), ("image_count", manifest.get("imageCount", 0))):
        if field in package and (type(package[field]) is not int or type(count) is not int or package[field] != count):
            raise AccountError("路线包的地图或图片数量与下载授权不一致")
    return manifest


def download(account: AccountService, route: PlazaRoute) -> tuple[dict, dict]:
    """Returns (manifest, server version record)."""
    grant = account.authorized("POST", f"/v1/community/map-galleries/{quoted(route.version_id)}/packages/{route.mode}/download",
                               dict(confirmed=True))
    package = grant.get("package") if isinstance(grant, dict) else None
    if (not isinstance(package, dict) or grant.get("content_kind") != CONTENT_KIND
            or grant.get("version_id") != route.version_id or grant.get("work_id") != route.work_id
            or grant.get("scenario", "lady-of-misfortune") != route.scenario
            or package.get("mode", "nightmare") != route.mode):
        raise AccountError("下载授权与所选路线不一致")
    sha = package.get("sha256")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise AccountError("下载授权缺少校验信息")
    archive = fetch_archive(grant.get("download_url"), _count(package.get("object_bytes")), sha)
    return read_manifest(archive, package, grant), grant


# Conversion -----------------------------------------------------------------
class NavigationMismatch(AccountError):
    def __init__(self, reason):
        super().__init__(NAVIGATION_UPDATE_MESSAGE)
        self.reason = reason


def _check_navigation(library, map_id, plan):
    """Check identity before any cell is converted, including direct convert_plan callers."""
    template = plan.get("templateId")
    version = plan.get("navigationVersion", NAVIGATION_VERSION)
    if type(version) is not int or version != NAVIGATION_VERSION:
        raise NavigationMismatch("unsupportedNavigationVersion")
    if template != library.templates().get(map_id):
        raise NavigationMismatch("templateBindingMismatch")
    metadata = NAVIGATION_TEMPLATES.get(template)
    if metadata is None:
        raise NavigationMismatch("unknownTemplateGrid")
    signature = plan.get("navigationSignature")
    if (not isinstance(signature, str) or signature not in
            (metadata["navigationSignature"], *metadata["compatibleNavigationSignatures"])):
        raise NavigationMismatch("unknownNavigationSignature")
    # Dimensions alone cannot prove a grid's origin. Require a registered
    # signature even when a historical document omits navigationVersion.
    raw_points = plan.get("points") if isinstance(plan.get("points"), list) else []
    floors = {FLOORS.get(str(p.get("floor"))) for p in raw_points[:MAX_POINTS] if isinstance(p, dict)} - {None}
    for floor in floors:
        try:
            asset = library.floor(map_id, floor)
            size = getattr(asset, "template_size", None) or asset.image_size
            grid = metadata["floors"][floor]
            if (tuple(size) != (grid["width"], grid["height"]) or grid["step"] != GRID_STEP
                    or grid["cols"] != math.ceil(size[0] / GRID_STEP)
                    or grid["rows"] != math.ceil(size[1] / GRID_STEP)):
                raise NavigationMismatch("gridMismatch")
        except KeyError:
            raise NavigationMismatch("gridMismatch") from None
    return "navigationVersion" not in plan


def cell_to_image(cell: int, width: int, height: int) -> tuple[float, float]:
    cols = math.ceil(width / GRID_STEP)
    if not 0 <= cell < cols * math.ceil(height / GRID_STEP):
        raise RouteError("路线点超出地图范围")
    col, row = cell % cols, cell // cols
    return (min(width - 1.0, col * GRID_STEP + GRID_STEP / 2), min(height - 1.0, row * GRID_STEP + GRID_STEP / 2))


def convert_plan(library: CustomMapLibrary, map_id: str, plan: dict, *, report=None) -> tuple[list[dict], int]:
    """Android targets -> this app's points (native pixels). Returns (points, dropped)."""
    legacy = _check_navigation(library, map_id, plan)
    graph = library.graph(map_id)
    line_color = plan.get("lineColor") if isinstance(plan.get("lineColor"), str) and COLOR.match(plan["lineColor"]) else None
    points, dropped = [], 0
    raw_points = plan.get("points") if isinstance(plan.get("points"), list) else []
    for raw in raw_points[:MAX_POINTS]:
        floor = FLOORS.get(str(raw.get("floor"))) if isinstance(raw, dict) else None
        cell = raw.get("cell") if isinstance(raw, dict) else None
        if floor is None or not isinstance(cell, int) or isinstance(cell, bool):
            dropped += 1
            continue
        try:
            asset = library.floor(map_id, floor)
            # Cells live on the legacy template art, which may differ from the display art.
            size = getattr(asset, "template_size", None) or asset.image_size
            matrix = getattr(asset, "template_to_native", None)
            if not 0 <= cell < math.ceil(size[0] / GRID_STEP) * math.ceil(size[1] / GRID_STEP):
                if report is not None:
                    report["outOfRangePoints"] += 1
                dropped += 1
                continue
            x, y = cell_to_image(cell, *size)
        except (KeyError, RouteError):
            dropped += 1
            continue
        nx, ny, nw = (asset.to_native if matrix is None else matrix) @ np.array([x, y, 1.0])
        picked = graph.pick(floor, nx / nw, ny / nw)
        if picked is None:
            dropped += 1
            continue
        if raw.get("kind") == "via":  # A via point stays on its road tile, even inside a room.
            node = graph.floors[floor].nearest(nx / nw, ny / nw)
            px, py = graph.floors[floor].points[node]
            picked = dict(floor=floor, x=float(px), y=float(py), kind="via", room=None)
        color = raw.get("color") if isinstance(raw.get("color"), str) and COLOR.match(raw["color"]) else line_color
        picked["color"] = (color or DEFAULT_COLOR).upper()
        if raw.get("start") is True and points:
            picked["start"] = True
        if points and all(points[-1].get(key) == picked.get(key) for key in ("floor", "x", "y", "kind")):
            continue  # Two cells of one room collapse to the same target.
        points.append(picked)
    dropped += max(0, len(raw_points) - MAX_POINTS)
    if report is not None and legacy and points:
        report["legacyNavigationMaps"] += 1
    return points, dropped


def convert_manifest(library: CustomMapLibrary, manifest: dict) -> tuple[dict, dict]:
    """Galleries maps {map id: {points}} plus a report of what did not carry over."""
    if hasattr(library, "import_maps"):
        return library.import_maps(manifest)
    templates = {}
    for map_id, template in library.templates().items():
        if template in templates:
            raise AccountError(f"自定义地图资源缺口：模板 {template} 重复绑定到 {templates[template]} 和 {map_id}")
        templates[template] = map_id
    maps, report = {}, dict(maps=0, missingMaps=0, droppedPoints=0, versionMismatchMaps=0,
                           versionMismatches=[], outOfRangePoints=0, legacyNavigationMaps=0)
    for entry in manifest.get("maps") or ():
        plan = entry.get("routePlan") if isinstance(entry, dict) else None
        template = plan.get("templateId") if isinstance(plan, dict) else None
        map_id = templates.get(template) if isinstance(template, str) and TEMPLATE.match(template) else None
        if map_id is None:
            report["missingMaps"] += 1
            continue
        try:
            points, dropped = convert_plan(library, map_id, plan, report=report)
        except NavigationMismatch as error:
            report["versionMismatchMaps"] += 1
            report["versionMismatches"].append(dict(templateId=template, reason=error.reason))
            continue
        report["droppedPoints"] += dropped
        if points:
            maps[map_id] = dict(points=points)
            report["maps"] += 1
    return maps, report


def prepare_install(account: AccountService, library: CustomMapLibrary, route: PlazaRoute, *, cancelled=lambda: False):
    """Prepare on a worker; the caller retains ownership of the gallery writer."""
    def check_cancelled():
        if cancelled():
            raise AccountError("已取消下载，未导入路线")
    check_cancelled()
    if not library.available:
        raise AccountError(library.error or "自定义地图资源未安装")
    manifest, grant = download(account, route)
    check_cancelled()
    try:
        maps, report = convert_manifest(library, manifest)
    except RouteError:
        raise AccountError("路线包的地图或绘制数据不匹配，未导入") from None
    check_cancelled()
    if not maps:
        if report.get("versionMismatchMaps"):
            raise AccountError(report.get("bindingError") or NAVIGATION_UPDATE_MESSAGE + "；没有可导入的地图")
        if report.get("pointError"):
            raise AccountError(report["pointError"] + "；没有可导入的地图")
        raise AccountError("这套路线里没有本软件能显示的地图")
    source = dict(workId=route.work_id, versionId=route.version_id, revision=_count(manifest.get("revision")),
                  author=route.author, title=route.title)
    if route.revision:
        source["workRevision"] = route.revision
    name = _text(manifest.get("title"), 24) or route.title[:24]
    return name, maps, source, report


def check_update(store, source, report):
    """A partial download must never replace an installed work.

    Only reviewed retirements are expected to be missing. A first install can
    still include the compatible subset and report what was skipped.
    """
    incomplete = (report.get("versionMismatchMaps") or report.get("droppedPoints")
                  or report.get("missingMaps", 0) > report.get("retiredMaps", 0))
    if incomplete and source["workId"] in store.plaza_versions():
        raise AccountError("更新包有地图缺失、版本不符或无效路线点，已保留原版。请检查地图资源后重试")


def install(account: AccountService, library: CustomMapLibrary, store, route: PlazaRoute) -> tuple[str, dict]:
    """Download, convert and save as a read-only gallery. Returns (gallery id, report)."""
    name, maps, source, report = prepare_install(account, library, route)
    check_update(store, source, report)
    try:
        return store.install_plaza(name, maps, source), report
    except RouteError as error:
        raise AccountError(str(error)) from error
