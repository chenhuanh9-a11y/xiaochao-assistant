"""Qt owner for imports and their coordinated resource activation.

Workers return values only. The UI thread owns operation state and the stable
package model. Shutdown stops admission and drains an accepted store operation.
"""
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import re
import threading
import traceback

from PySide6.QtCore import QObject, Property, QRunnable, QThreadPool, Qt, QUrl, Signal, Slot
from backend import ResourceRows


_ACTIVATION_CONTEXTS = {
    ('s0', 'nightmare'): dict(label='启用 S0 噩梦', objectSuffix='', notice='',
        activatedMessage='S0 噩梦基础结构与楼层控件已启用。'),
    ('s0', 'difficult'): dict(label='启用 S0 困难', objectSuffix='-s0-difficult',
        notice='可扫描结构候选，地图需手动确认。', activatedMessage='S0 困难基础结构与楼层控件已启用。'),
    ('s1', 'difficult'): dict(label='启用 S1 困难数据', objectSuffix='-s1-difficult',
        notice='自动楼层识别尚未验证，启用后仍不可用。', activatedMessage='S1 困难基础数据已启用。'),
    ('s1', 'nightmare'): dict(label='启用 S1 噩梦数据', objectSuffix='-s1-nightmare',
        notice='自动楼层识别尚未验证，启用后仍不可用。', activatedMessage='S1 噩梦基础数据已启用。'),
}


class PackageRows(ResourceRows):
    fields = ('modelData',)

    def reconcile(self, rows):
        super().reconcile([dict(key=row['key'], modelData=deepcopy(row)) for row in rows])


class _Signals(QObject):
    done = Signal(int, object, object)


@dataclass
class _ImportBatch:
    urls: list
    index: int = 0
    successes: int = 0
    failures: list = field(default_factory=list)
    cancelled: bool = False
    cancelled_item: str = ''
    resources_changed: bool = False
    activated_contexts: set = field(default_factory=set)


def _failure(error):
    from diagnostic_privacy import stack_text
    from client_resource_errors import safe_error_details

    code = getattr(error, 'code', None) or getattr(error, 'reason', None) or str(error)
    if not isinstance(code, str) or not re.fullmatch('[a-z0-9-]{1,120}', code):
        code = 'resource-operation-failed'
    trace = traceback.TracebackException.from_exception(error, lookup_lines=False)
    result = dict(code=code, errorType=type(error).__name__,
                  traceback=stack_text(''.join(trace.format(chain=True))))
    details = getattr(error, 'details', {})
    result['errorDetails'] = safe_error_details(details)
    if isinstance(details, dict) and details.get('stagingRetained') is True:
        result['stagingRetained'] = True
        path = details.get('stagingPath')
        if isinstance(path, str):
            result['stagingPath'] = path
    return result


def _context_metadata(season, mode):
    if (season, mode) in _ACTIVATION_CONTEXTS:
        return dict(_ACTIVATION_CONTEXTS[(season, mode)])
    from season_context import mode_label
    mode_name = mode_label(mode)
    return dict(
        label=f'启用 {season.upper()} {mode_name}',
        objectSuffix=f'-{season}-{mode}',
        notice='',
        activatedMessage=f'{season.upper()} {mode_name}基础结构与楼层控件已启用。',
    )


def _activation_refs(row, season, mode):
    from imported_resource_packages import ComponentRef
    from season_context import is_valid_context_key
    context = f'{season}:{mode}'
    if not is_valid_context_key(context) or row.get('status') == 'damaged':
        return None
    refs = []
    for role in ('recognition-base', 'controls-profile'):
        components = [item for item in row['components']
                      if item['type'] == role and context in item['contexts']]
        if len(components) != 1:
            return None
        refs.append(ComponentRef(row['packageId'], row['resourceVersion'],
                                 components[0]['componentId'], row['manifestSha256']))
    return tuple(refs)


def _friendly_context_label(context):
    from season_context import mode_label, season_label
    if not isinstance(context, str) or ':' not in context:
        return str(context)
    season, mode = context.split(':', 1)
    try:
        s_label = season_label(season)
    except (ValueError, KeyError):
        s_label = season.upper()
    return f'{s_label} · {mode_label(mode)}'


def _friendly_package_title(row):
    components = row.get('components') or ()
    types = {item.get('type') for item in components if isinstance(item, dict)}
    contexts = []
    for item in components:
        if not isinstance(item, dict):
            continue
        for ctx in item.get('contexts') or ():
            if ctx not in contexts:
                contexts.append(ctx)
    ctx_text = ' / '.join(_friendly_context_label(ctx) for ctx in contexts)
    if 'recognition-base' in types:
        if ctx_text:
            return f'{ctx_text}（基础结构包）'
        return f"{row.get('displayName') or row.get('title') or row.get('packageId')}（基础结构包）"
    if 'display' in types:
        name = (row.get('displayName') or '').strip()
        if not name:
            for item in components:
                if isinstance(item, dict) and item.get('type') == 'display':
                    name = (item.get('displayName') or item.get('author') or '').strip()
                    if name:
                        break
        if not name:
            name = str(row.get('title') or row.get('packageId') or '')
        if ctx_text:
            if '路线' in name:
                return f'{name}（{ctx_text}）'
            return f'{name} · {ctx_text}（作者路线包）'
        return name if '路线' in name else f'{name}（作者路线包）'
    return str(row.get('displayName') or row.get('title') or row.get('packageId') or '')


def _display_options(row):
    from season_context import is_valid_context_key, mode_label
    options = []
    for component in row['components']:
        contexts = component['contexts']
        if component['type'] != 'display' or len(contexts) != 1:
            continue
        if not is_valid_context_key(contexts[0]):
            continue
        season, mode = contexts[0].split(':', 1)
        name = f'{season.upper()} {mode_label(mode)}'
        options.append(dict(key=component['componentId'], label=f'启用 {name}作者显示',
                            context=contexts[0], available=row['status'] != 'damaged'))
    return options


class _Work(QRunnable):
    def __init__(self, token, function):
        super().__init__()
        self.token, self.function = token, function
        self.signals = _Signals()

    def run(self):
        try:
            self.signals.done.emit(self.token, self.function(), None)
        except Exception as error:
            self.signals.done.emit(self.token, None, _failure(error))


class ImportedResourceService(QObject):
    changed = Signal()
    inventoryChanged = Signal()
    resourcesChanged = Signal()
    baseActivated = Signal(object)
    errorReported = Signal(object)
    importCompleted = Signal(str, str)
    availabilityChanged = Signal()

    def __init__(self, resolver, parent=None, *, paths=None, engine_factories=None):
        super().__init__(parent)
        self.resolver = resolver
        self.paths = paths
        self._engine_factories = engine_factories
        from client_imported_activation import SemanticQualifications
        # Only the single resource worker accesses these pure results. They
        # retain neither live engines nor file health/enable permissions.
        self._semantic_qualifications = SemanticQualifications()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.model = PackageRows()
        self._activation_model = PackageRows()
        self._rows, self._jobs = [], {}
        self._display_models = {}
        self._token, self._busy, self._closed = 0, False, False
        self._kind, self._message, self._catalog_issue = '', '', ''
        self._cancel = threading.Event()
        self._lease_provider = None
        self._lease = ''
        self._startup_notice = ''
        self._available_contexts = ()
        self._inventory_loaded = False
        self._automatic_import = False
        self._import_inventory_pending = False
        self._import_report = None
        self._batch = None
        self._activation_plan, self._activation_choices = None, {}
        self._activation_plan_id = ''
        self._removal_plan, self._removal_plan_id = None, ''
        self._conflict_pending = None
        self._lease_blocked = False
        self._legacy_resource_directory = ''
        self._resource_directory_exists = False

    def _activation_options(self):
        from season_context import is_valid_context_key
        ordered = list(_ACTIVATION_CONTEXTS.keys())
        seen = set(ordered)
        extras = []
        for row in self._rows:
            for component in row.get('components', ()):
                for key in component.get('contexts', ()):
                    if is_valid_context_key(key):
                        pair = tuple(key.split(':', 1))
                        if pair not in seen:
                            seen.add(pair)
                            extras.append(pair)
        for key in self._available_contexts:
            if is_valid_context_key(key):
                pair = tuple(key.split(':', 1))
                if pair not in seen:
                    seen.add(pair)
                    extras.append(pair)
        extras.sort(key=lambda item: (int(item[0][1:]), item[1]))
        return [dict(context=f'{season}:{mode}', season=season, mode=mode, **_context_metadata(season, mode))
                for season, mode in (*ordered, *extras)]

    packageModel = Property(QObject, lambda s: s.model, constant=True)
    packageRows = Property('QVariantList', lambda s: deepcopy(s._rows), notify=inventoryChanged)
    activationOptions = Property('QVariantList', lambda s: s._activation_options(), notify=inventoryChanged)
    busy = Property(bool, lambda s: s._busy or s._batch is not None, notify=changed)
    availableContexts = Property('QVariantList', lambda s: list(s._available_contexts), notify=availabilityChanged)
    inventoryLoaded = Property(bool, lambda s: s._inventory_loaded, notify=changed)
    pendingKind = Property(str, lambda s: '', notify=changed)
    operationStage = Property(str, lambda s: 'cancelling' if s._busy and s._cancel.is_set() else s._kind, notify=changed)
    operationGeneration = Property(int, lambda s: s._token, notify=changed)
    def _status_message(self):
        batch = self._batch
        progress = (f'正在导入第 {batch.index} / {len(batch.urls)} 个资源包…'
                    if batch and batch.index and self._import_report is None else '')
        return '\n'.join(filter(None, (self._startup_notice, progress, self._message)))

    message = Property(str, _status_message, notify=changed)
    canCancel = Property(bool, lambda s: s._busy and s._kind != 'recover'
                         and s._import_report is None and not s._cancel.is_set(), notify=changed)
    pendingWrites = Property(bool, lambda s: s._busy and s._kind in {
        'save', 'activate', 'remove', 'recover', 'migrate', 'cleanup-legacy', 'cleanup-unused', 'overwrite-remove'}, notify=changed)
    recoveryRequired = Property(bool, lambda s: s._catalog_issue in {
        'resource-catalog-recovery-required', 'resource-removal-recovery-required'}, notify=changed)
    activationPlanModel = Property(QObject, lambda s: s._activation_model, constant=True)
    activationPlanId = Property(str, lambda s: s._activation_plan_id, notify=changed)
    activationPlanOpen = Property(bool, lambda s: s._activation_plan is not None, notify=changed)
    activationPlanTitle = Property(str, lambda s: s._plan_title(), notify=changed)
    activationPlanSummary = Property(str, lambda s: s._plan_summary(), notify=changed)
    canCommitActivationPlan = Property(bool, lambda s: s._plan_complete() and not s._busy, notify=changed)
    removalPlanOpen = Property(bool, lambda s: s._removal_plan is not None, notify=changed)
    removalPlanId = Property(str, lambda s: s._removal_plan_id, notify=changed)
    removalPlanSummary = Property(str, lambda s: s._removal_summary(), notify=changed)
    versionConflictOpen = Property(bool, lambda s: s._conflict_pending is not None, notify=changed)
    versionConflictSummary = Property(str, lambda s: s._version_conflict_summary(), notify=changed)
    leaseBlocked = Property(bool, lambda s: s._lease_blocked, notify=changed)
    unusedOldVersionCount = Property(int, lambda s: len(s._unused_old_rows()), notify=inventoryChanged)
    unusedOldVersionSummary = Property(str, lambda s: s._unused_old_summary(), notify=inventoryChanged)
    resourceDirectory = Property(str, lambda s: str(s.resolver.root), constant=True)
    legacyResourceDirectory = Property(str, lambda s: s._legacy_resource_directory, notify=changed)
    canMigrateLegacyResources = Property(bool, lambda s: bool(s._legacy_resource_directory)
        and not s._resource_directory_exists, notify=changed)
    canCleanupLegacyResources = Property(bool, lambda s: bool(s._legacy_resource_directory)
        and s._resource_directory_exists, notify=changed)

    def setLeaseProvider(self, provider):
        if self._busy or self._lease or self._activation_plan is not None or self._removal_plan is not None:
            raise RuntimeError('Cannot replace an active resource lease provider')
        self._lease_provider = provider

    @Slot(str, result=QObject)
    def displayModelForPackage(self, key):
        model = self._display_models.get(key)
        if model is None:
            model = PackageRows()
            model.setParent(self)
            row = next((row for row in self._rows if row['key'] == key), None)
            model.reconcile(_display_options(row) if row is not None else [])
            self._display_models[key] = model
        return model

    def setStartupCompatibilityReport(self, report):
        self._startup_notice = ('旧版资源操作记录已保留；新版资源保存在软件目录内。'
                                if report.get('legacyPending') else '')
        self.changed.emit()

    def _begin(self, kind, function):
        if (self._closed or self._busy or (self._activation_plan is not None and kind != 'activate')
                or (self._removal_plan is not None and kind != 'remove')):
            return False
        self._token += 1
        self._busy, self._kind = True, kind
        self._lease_blocked = False
        self._cancel = threading.Event()
        self._message = {'list': '正在读取已保存版本…', 'refresh': '正在校验已保存文件…',
                         'save': '正在校验并导入资源包…',
                         'activate': '正在校验并启用所选资源…',
                         'plan': '正在核对基础版本与已选作者的配套关系…',
                         'inspect-remove': '正在核对删除范围与受影响资源…',
                         'remove': '正在删除已确认的资源文件…',
                         'overwrite-remove': '正在移除旧的同版本资源包…',
                         'cleanup-unused': '正在清理未使用的旧版本资源包…',
                         'migrate': '正在复制并校验旧版资源，原目录暂时保留…',
                         'cleanup-legacy': '正在核对并清理已迁入的旧版资源副本…',
                         'recover': '正在处理未完成的资源切换…'}[kind]
        job = _Work(self._token, lambda: function(self._cancel.is_set))
        self._jobs[self._token] = job
        job.signals.done.connect(self._complete, Qt.QueuedConnection)
        self.changed.emit()
        self.pool.start(job)
        return True

    @Slot()
    def listPackages(self):
        self._scan(False)

    @Slot()
    def refresh(self):
        self._scan(True)

    def _scan(self, verify):
        if self._batch:
            return
        self._begin('refresh' if verify else 'list', lambda cancelled:
                    self._read_inventory(verify=verify, cancelled=cancelled))

    def _read_inventory(self, *, verify=False, cancelled=None, include_availability=True):
        from imported_resource_inventory import list_saved_versions
        from client_imported_admission import available_base_contexts
        inventory = list_saved_versions(self.resolver, verify=verify, cancelled=cancelled)
        available = ()
        if not inventory.catalog_issue:
            from imported_resource_catalog import ResourceCatalogError
            snapshot = self.resolver.snapshot()
            if snapshot.generation != inventory.generation:
                raise ResourceCatalogError('resource-inventory-superseded')
            if include_availability:
                available = available_base_contexts(snapshot, cancelled=cancelled, verify_bytes=verify)
        result = dict(inventory=inventory)
        try:
            legacy = self.paths.legacy_imported_resource_root if self.paths is not None else None
            if (legacy is not None and legacy != self.resolver.root
                    and (legacy/'packages').is_dir() and any((legacy/'packages').iterdir())):
                result['legacyResourceDirectory'] = str(legacy)
            else:
                result['legacyResourceDirectory'] = ''
        except (OSError, ValueError, AttributeError):
            # An old user profile must not prevent use of this installation.
            result['legacyResourceDirectory'] = ''
        result['resourceDirectoryExists'] = self.resolver.root.exists()
        if include_availability:
            result['availableContexts'] = available
        return result

    def _legacy_operation(self, cleanup):
        source = self._legacy_resource_directory
        if not source:
            return False
        def operation(cancelled):
            from imported_resource_migration import migrate_resources, cleanup_migrated_resources
            action = cleanup_migrated_resources if cleanup else migrate_resources
            return action(Path(source), self.resolver.root,
                supported_capabilities=self.resolver.supported_capabilities,
                project_registry_refs=self.resolver.project_registry_refs, cancelled=cancelled)
        return self._mutate(operation, 'cleanup-legacy' if cleanup else 'migrate')

    @Slot(result=bool)
    def migrateLegacyResources(self):
        return self._legacy_operation(False)

    @Slot(result=bool)
    def cleanupLegacyResources(self):
        return self._legacy_operation(True)

    @Slot(str, str, result=bool)
    def contextAvailable(self, season, mode):
        return f'{season}:{mode}' in self._available_contexts

    def _set_available_contexts(self, contexts):
        contexts = tuple(contexts)
        if contexts != self._available_contexts:
            self._available_contexts = contexts
            self.availabilityChanged.emit()

    @Slot(str)
    @Slot(str, str)
    def importArchive(self, file_url, season='s0'):
        return self._batch is None and self._import(file_url)

    @Slot('QVariantList', result=bool)
    def importArchives(self, urls):
        if (not urls or self._closed or self.busy or self.activationPlanOpen or self.removalPlanOpen):
            return False
        if len(urls) == 1:
            return self.importArchive(urls[0])
        def priority(url):
            from resource_package_types import BASE_SUFFIXES, ROUTE_SUFFIX
            suffix = Path(url.toLocalFile()).suffix.lower()
            if suffix in BASE_SUFFIXES:
                return 0
            return 2 if suffix == ROUTE_SUFFIX else 1
        self._batch = _ImportBatch(sorted(map(QUrl, urls), key=priority))
        self._next_archive()
        return True

    def _next_archive(self):
        batch = self._batch
        while not batch.cancelled and batch.index < len(batch.urls):
            url = batch.urls[batch.index]
            batch.index += 1
            if self._import(url):
                return
            batch.failures.append(f'{url.fileName()}：{self._message}')
        message = f'已导入 {batch.successes} 个资源包'
        if batch.failures:
            message += f'，失败 {len(batch.failures)} 个'
        if batch.cancelled:
            message += f'。已取消，剩余 {len(batch.urls) - batch.index} 个未处理'
        details = filter(None, [message + '。', *batch.failures, batch.cancelled_item])
        self._import_report = ('批量导入结果', '\n'.join(details))
        self._begin('list', lambda cancelled: self._read_inventory())

    @Slot(str, 'QVariantMap', int, result=bool)
    def importVerifiedArchive(self, file_url, expected, generation):
        if generation != self._token or self._batch is not None:
            return False
        return self._import(file_url, dict(expected))

    def _import(self, file_url, expected=None):
        url = QUrl(file_url)
        if not url.isLocalFile() or not url.toLocalFile():
            self._problem('resource-archive-local-file-required')
            return False
        path = Path(url.toLocalFile())
        defer_inventory = self._batch is not None
        def save(cancelled):
            from imported_resource_archive import save_archive
            from client_imported_admission import admit_import
            from imported_resource_catalog import ResourceCatalogError
            from imported_resource_removal import assert_removal_ready
            assert_removal_ready(self.resolver.root)
            sha = None
            if expected is not None:
                if (set(expected) != {'packageId', 'bytes', 'sha256'}
                        or not isinstance(expected['packageId'], str) or not expected['packageId']
                        or type(expected['bytes']) is not int or expected['bytes'] <= 0
                        or not isinstance(expected['sha256'], str)
                        or not re.fullmatch('[0-9a-f]{64}', expected['sha256'])):
                    raise ResourceCatalogError('resource-download-binding-invalid')
                sha = expected['sha256']
            admission = {}
            def validate_components(views):
                assert_removal_ready(self.resolver.root)
                from resource_package_types import infer_package_suffix, validate_package_filename
                components = [view.component for view in views]
                # ZIP remains an accepted transport name, but imports still
                # have one base/route role and one automatic activation path.
                infer_package_suffix(components)
                validate_package_filename(path, components)
                admission['contexts'] = admit_import(views, self.resolver, cancelled=cancelled)
                admission['displayRefs'] = tuple(view.component_ref for view in views
                                                 if view.component['type'] == 'display')
            try:
                summary = save_archive(path, self.resolver.root, expected_archive_sha256=sha, cancelled=cancelled,
                                       validate_components=validate_components,
                                       expected_package_id=expected['packageId'] if expected is not None else None,
                                       expected_archive_bytes=expected['bytes'] if expected is not None else None)
            except Exception as err:
                if getattr(err, 'code', str(err)) == 'resource-archive-version-conflict' and expected is None and not defer_inventory:
                    from imported_resource_archive import inspect_archive
                    from imported_resource_inventory import list_saved_versions
                    insp = inspect_archive(path, cancelled=cancelled)
                    inv = list_saved_versions(self.resolver, verify=False, cancelled=cancelled)
                    existing = next(
                        (r for r in inv.rows if r['packageId'] == insp.package_id
                         and r['resourceVersion'] == insp.resource_version
                         and r.get('canInspectRemoval')),
                        None,
                    )
                    if existing is not None:
                        return dict(
                            versionConflict=dict(
                                fileUrl=url.toString(),
                                packageId=existing['packageId'],
                                resourceVersion=existing['resourceVersion'],
                                manifestSha256=existing['manifestSha256'],
                                friendlyTitle=_friendly_package_title(existing),
                                selected=existing.get('status') == 'selected',
                            ),
                            inventory=inv,
                        )
                raise
            # A completed save is reported even if a cancellation arrives during
            # the following read. The immutable version may already be present.
            try:
                inventory = {} if defer_inventory else self._read_inventory(include_availability=False)
            except (OSError, ValueError, RuntimeError):
                inventory = dict(inventory=None)
            return dict(summary=summary, baseContexts=admission['contexts'],
                        displayRefs=admission['displayRefs'], pendingImportInventory=True, **inventory)
        return self._begin('save', save)

    @Slot(str, str, str, result=bool)
    def activatePackage(self, key, season, mode):
        if self._closed or self._busy or self._activation_plan is not None:
            return False
        row = next((row for row in self._rows if row['key'] == key), None)
        refs = _activation_refs(row, season, mode) if row is not None else None
        if refs is None:
            self._problem('resource-activation-unavailable')
            return False
        if self.paths is None or self._lease_provider is None:
            self._problem('resource-activation-unavailable')
            return False
        def prepare(cancelled):
            from client_imported_activation_plan import plan_context_activation
            plan = plan_context_activation(self.resolver, *refs, season=season, mode=mode,
                                           cancelled=cancelled)
            return self._plan_result(plan)
        return self._begin('plan', prepare)

    def _plan_result(self, plan):
        result = dict(activationPlan=plan)
        if plan.rows and self._batch is None:
            # A plan can remain interactive indefinitely. Finish the deferred
            # availability read before exposing it, not only after dismissal.
            try:
                result.update(self._read_inventory())
            except (OSError, ValueError, RuntimeError):
                result.update(inventory=None, availableContexts=())
        return result

    def _activate_imported_base(self, contexts):
        if self.paths is None or self._lease_provider is None:
            self._message = '资源版本已保存，但当前资源服务未配置启用入口。'
            self._problem('resource-activation-unavailable')
            self._message = '资源版本已保存，但未启用。' + self._message
            self._report_import('基础资源未启用', success=False)
            self.changed.emit()
            return
        self._automatic_import = 'base'
        def prepare(cancelled):
            from client_imported_activation_plan import plan_context_activations
            plan = plan_context_activations(self.resolver, contexts, cancelled=cancelled)
            return self._plan_result(plan)
        if not self._begin('plan', prepare):
            self._finish_automatic_import(False)

    def _finish_automatic_import(self, success):
        if self._automatic_import:
            name = '作者路线' if self._automatic_import == 'display' else '基础资源'
            self._automatic_import = False
            if not success:
                self._message = '新导入版本已保存，但未启用。' + self._message
            self._report_import(name + ('已启用' if success else '未启用'), success=success)
            self.changed.emit()

    def _report_import(self, title, *, success=True):
        if self._closed:
            return
        if self._batch:
            batch = self._batch
            if success:
                batch.successes += 1
            else:
                name = batch.urls[batch.index - 1].fileName()
                detail = f'{name}：{self._message}'
                if batch.cancelled:
                    batch.cancelled_item = detail
                else:
                    batch.failures.append(detail)
            self._next_archive()
            return
        if self._import_inventory_pending:
            # The normal activate worker owns the final full read. Early exits
            # (cancel, lease denial or an abandoned plan) need that read too.
            self._import_report = (title, self._message)
            if self._begin('list', lambda cancelled: self._read_inventory()):
                return
            self._import_report = None
        self.importCompleted.emit(title, self._message)

    def _activate_imported_displays(self, refs):
        self._automatic_import = 'display'
        def activate(cancelled):
            from client_imported_activation import activate_displays
            return activate_displays(self.resolver, self.paths, refs, cancelled=cancelled,
                qualifications=self._semantic_qualifications)
        if not self._activate(activate, 'display'):
            self._finish_automatic_import(False)

    def _plan_title(self):
        plan = self._activation_plan
        if plan is not None and hasattr(plan, 'contexts'):
            return '基础资源配套更新'
        return (f'{plan.season.upper()} ' + ('困难' if plan.mode == 'difficult' else '噩梦')
                + '资源配套更新') if plan is not None else ''

    def _plan_complete(self):
        plan = self._activation_plan
        return plan is not None and all(row.key in self._activation_choices for row in plan.rows)

    def _plan_summary(self):
        plan = self._activation_plan
        if plan is None:
            return ''
        contexts = getattr(plan, 'contexts', (plan,))
        lines = [f'{item.season.upper()} ' + ('困难' if item.mode == 'difficult' else '噩梦')
                 + f'：基础结构 {item.base_ref.resource_version} · 楼层控件 {item.controls_ref.resource_version}'
                 for item in contexts]
        for row in plan.rows:
            selected = self._activation_choices.get(row.key)
            choice = next((item for item in row.choices if item.key == selected), None)
            lines.append(f'{row.label}：{choice.label if choice is not None else "请选择处理方式"}')
        return '\n'.join(lines)

    def _show_activation_plan(self, plan):
        self._activation_plan = plan
        self._activation_plan_id = str(self._token)
        self._activation_choices = {}
        self._activation_model.reconcile([dict(key=row.key, label=row.label, scope=row.scope,
            choices=[dict(key=choice.key, label=choice.label) for choice in row.choices], choice='')
            for row in plan.rows])
        self._message = '请为受影响作者选择配套版本，或明确停用该组件；当前资源尚未改变。'
        self.changed.emit()

    def _clear_activation_plan(self):
        self._activation_plan, self._activation_plan_id = None, ''
        self._activation_choices = {}
        self._activation_model.reconcile([])

    @Slot(str, str, str, result=bool)
    def chooseActivationAuthor(self, plan_id, row_id, choice_id):
        if self._closed or self._busy or plan_id != self._activation_plan_id or self._activation_plan is None:
            return False
        row = next((row for row in self._activation_plan.rows if row.key == row_id), None)
        if row is None or not any(choice.key == choice_id for choice in row.choices):
            return False
        if self._activation_choices.get(row_id) != choice_id:
            self._activation_choices[row_id] = choice_id
            rows = [dict(item['modelData'], choice=self._activation_choices.get(item['key'], ''))
                    for item in self._activation_model.rows]
            self._activation_model.reconcile(rows)
            self.changed.emit()
        return True

    @Slot(str, result=bool)
    def commitActivationPlan(self, plan_id):
        if (self._closed or self._busy or plan_id != self._activation_plan_id
                or not self._plan_complete()):
            return False
        return self._submit_activation_plan(self._activation_plan, dict(self._activation_choices))

    def _submit_activation_plan(self, plan, choices):
        updates, removed = [], []
        for row in plan.rows:
            choice = next(item for item in row.choices if item.key == choices[row.key])
            (removed if choice.display_ref is None else updates).append(
                row.old_ref if choice.display_ref is None else choice.display_ref)
        updates, removed = tuple(updates), tuple(removed)
        cleanup_old = self._automatic_import == 'base'
        def activate(cancelled):
            if hasattr(plan, 'contexts'):
                from client_imported_activation import activate_contexts
                contexts = tuple((item.season, item.mode, item.base_ref, item.controls_ref) for item in plan.contexts)
                return activate_contexts(self.resolver, self.paths, contexts,
                    display_refs=updates, remove_display_refs=removed,
                    expected_catalog_stamp=plan.catalog_stamp, cancelled=cancelled,
                    qualifications=self._semantic_qualifications,
                    cleanup_superseded_bases=cleanup_old)
            from client_imported_activation import activate_context
            outcome = activate_context(self.resolver, self.paths, plan.base_ref, plan.controls_ref,
                season=plan.season, mode=plan.mode, display_refs=updates, remove_display_refs=removed,
                expected_catalog_stamp=plan.catalog_stamp, cancelled=cancelled,
                qualifications=self._semantic_qualifications,
                cleanup_superseded_bases=cleanup_old)
            return dict(outcome, context=f'{plan.season}:{plan.mode}')
        accepted = self._activate(activate, 'base')
        if accepted:
            self._clear_activation_plan()
            self.changed.emit()
        elif not self._activation_plan:
            self._finish_automatic_import(False)
        return accepted

    @Slot(str, result=bool)
    def cancelActivationPlan(self, plan_id):
        if self._activation_plan is None or plan_id != self._activation_plan_id:
            return False
        self._clear_activation_plan()
        if self._batch:
            self._batch.cancelled = True
        self._message = '已取消配套更新，当前资源选择未改变。'
        self._finish_automatic_import(False)
        self.changed.emit()
        return True

    @Slot()
    def dismissActivationPlan(self):
        if self._activation_plan is not None:
            self.cancelActivationPlan(self._activation_plan_id)
        elif self._busy and self._kind == 'plan':
            self.cancel()

    @Slot(str, str, result=bool)
    def activateDisplayComponent(self, key, component_id):
        from imported_resource_packages import ComponentRef
        if self._closed or self._busy or self._activation_plan is not None:
            return False
        row = next((row for row in self._rows if row['key'] == key), None)
        option = next((option for option in _display_options(row)
                       if option['key'] == component_id and option['available']), None) if row else None
        if option is None:
            self._problem('resource-activation-unavailable')
            return False
        ref = ComponentRef(row['packageId'], row['resourceVersion'], component_id, row['manifestSha256'])
        def activate(cancelled):
            from client_imported_activation import activate_display
            return activate_display(self.resolver, self.paths, ref, cancelled=cancelled,
                qualifications=self._semantic_qualifications)
        return self._activate(activate, 'display')

    def _activate(self, operation, role):
        return self._mutate(operation, 'activate', role)

    def _mutate(self, operation, kind, role=''):
        if self._closed or self._busy:
            return False
        if self.paths is None or self._lease_provider is None:
            self._problem('resource-activation-unavailable')
            return False
        self._lease = self._lease_provider.acquireResourceLease()
        if not self._lease:
            self._lease_blocked = True
            self._message = '请先结束本局，并等待后台任务完成，再修改资源。'
            self.changed.emit()
            return False

        defer_inventory = self._batch is not None and kind == 'activate'
        def activate(cancelled):
            outcome, failure, retry = None, None, False
            try:
                from imported_resource_removal import assert_removal_ready
                assert_removal_ready(self.resolver.root)
                outcome = operation(cancelled)
                if kind == 'activate' and outcome['status'] == 'already-active' and self._engine_factories is not None:
                    keys = outcome.get('contexts') or [outcome['context']]
                    retry = any(self._engine_factories.needs_display_revalidation(key.split(':')[1],
                        season=key.split(':')[0]) for key in keys)
            except Exception as error:
                failure = _failure(error)
            # Observe the actual final state after success, cancellation or a
            # failed rollback. A committed change remains success if this read
            # fails; a retained pending operation must expose recovery.
            try:
                inventory = {} if defer_inventory else self._read_inventory()
            except (OSError, ValueError, RuntimeError):
                inventory = dict(inventory=None, availableContexts=())
            return dict(activated=outcome, activationRole=role, retryPreparation=retry,
                        operationError=failure, **inventory)

        if self._begin(kind, activate):
            return True
        self._release_lease()
        return False

    def _version_conflict_summary(self):
        c = self._conflict_pending
        if c is None:
            return ''
        title = c.get('friendlyTitle') or c.get('packageId', '')
        ver = c.get('resourceVersion', '')
        extra = '\n当前正在使用该旧版本，覆盖后会自动切换到新导入的内容。' if c.get('selected') else ''
        return f"本地已存在同版本号的资源包：\n{title}（版本 {ver}）\n但新文件内容与本地旧包不同。是否删除旧包并直接导入新包？{extra}"

    @Slot()
    def dismissLeaseBlocked(self):
        if self._lease_blocked:
            self._lease_blocked = False
            self.changed.emit()

    @Slot(result=bool)
    def cancelVersionConflict(self):
        if self._conflict_pending is None:
            return False
        self._conflict_pending = None
        self._message = '已取消覆盖导入，保留原有资源包。'
        self.changed.emit()
        return True

    @Slot(result=bool)
    def confirmVersionConflictOverwrite(self):
        if self._closed or self._busy or self._conflict_pending is None:
            return False
        conflict = self._conflict_pending
        def remove_old(cancelled):
            from imported_resource_removal import inspect_saved_version_removal, remove_saved_version
            from client_imported_activation import selected_resource_validator
            plan = inspect_saved_version_removal(
                self.resolver, conflict['packageId'], conflict['resourceVersion'],
                conflict['manifestSha256'], cancelled=cancelled)
            validate = selected_resource_validator(self.resolver, self.paths, cancelled=cancelled,
                qualifications=self._semantic_qualifications)
            outcome = remove_saved_version(self.resolver, plan, cancelled=cancelled,
                validate_selection=validate)
            if outcome['status'] in {'version-removed', 'version-partially-removed'}:
                validate.committed()
            return dict(outcome=outcome, nextFileUrl=conflict['fileUrl'])
        if not self._mutate(remove_old, 'overwrite-remove'):
            return False
        self._conflict_pending = None
        self.changed.emit()
        return True

    def _unused_old_rows(self):
        return [r for r in self._rows if r.get('status') != 'selected' and r.get('canInspectRemoval')]

    def _unused_old_summary(self):
        rows = self._unused_old_rows()
        if not rows:
            return ''
        names = [f"· {r.get('friendlyTitle') or r.get('packageId')}（版本 {r.get('resourceVersion')}）" for r in rows[:8]]
        if len(rows) > 8:
            names.append(f"…等共 {len(rows)} 个未启用旧版本")
        return f"将清理以下 {len(rows)} 个未使用的旧版本资源包（当前正在使用的版本不会被删除）：\n" + '\n'.join(names)

    @Slot(result=bool)
    def cleanupUnusedVersions(self):
        if (self._closed or self._busy or self._activation_plan is not None
                or self._removal_plan is not None or self.recoveryRequired):
            return False
        targets = [dict(r) for r in self._unused_old_rows()]
        if not targets:
            self._message = '没有可清理的未使用旧版本。'
            self.changed.emit()
            return False
        def cleanup(cancelled):
            from imported_resource_removal import inspect_saved_version_removal, remove_saved_version
            from client_imported_activation import selected_resource_validator
            removed_count, freed_bytes = 0, 0
            for row in targets:
                if cancelled():
                    break
                plan = inspect_saved_version_removal(
                    self.resolver, row['packageId'], row['resourceVersion'],
                    row['manifestSha256'], cancelled=cancelled)
                if plan.get('affectedContexts') or plan.get('removedDisplays'):
                    continue
                validate = selected_resource_validator(self.resolver, self.paths, cancelled=cancelled,
                    qualifications=self._semantic_qualifications)
                outcome = remove_saved_version(self.resolver, plan, cancelled=cancelled,
                    validate_selection=validate)
                if outcome['status'] in {'version-removed', 'version-partially-removed'}:
                    validate.committed()
                    removed_count += 1
                    freed_bytes += int(plan.get('bytes', 0))
            return dict(removedCount=removed_count, freedBytes=freed_bytes)
        return self._mutate(cleanup, 'cleanup-unused')

    @Slot(str, result=bool)
    def requestRemoval(self, key):
        if self._closed or self._busy or self._activation_plan is not None or self._removal_plan is not None:
            return False
        row = next((row for row in self._rows if row['key'] == key), None)
        if row is None or not row.get('canInspectRemoval') or self.recoveryRequired:
            self._problem('resource-removal-unavailable')
            return False
        def inspect(cancelled):
            from imported_resource_removal import inspect_saved_version_removal
            return inspect_saved_version_removal(self.resolver, row['packageId'],
                row['resourceVersion'], row['manifestSha256'], cancelled=cancelled)
        return self._begin('inspect-remove', inspect)

    def _removal_summary(self):
        plan = self._removal_plan
        if plan is None:
            return ''
        lines = [f"{plan['packageId']} · 版本 {plan['resourceVersion']}",
                 f"将删除 {plan['fileCount']} 个文件，合计 {plan['bytes'] / 1048576:.2f} MiB。"]
        if plan['affectedContexts']:
            names = [key.split(':')[0].upper() + (' 困难' if key.endswith(':difficult') else ' 噩梦')
                     for key in plan['affectedContexts']]
            lines.append('将停用对应模式：' + '、'.join(names) + '；重新导入基础结构后可恢复使用。')
        if plan['removedDisplays']:
            lines.append(f"将停用 {len(plan['removedDisplays'])} 个作者显示组件。其他作者包文件会保留。")
        if plan['preserved']:
            lines.append(f"将保留 {len(plan['preserved'])} 个未知或已改动的项目，不会删除源资源包。")
        return '\n'.join(lines)

    @Slot(str, result=bool)
    def confirmRemoval(self, plan_id):
        if (self._closed or self._busy or self._removal_plan is None
                or plan_id != self._removal_plan_id):
            return False
        plan = self._removal_plan
        def remove(cancelled):
            from imported_resource_removal import remove_saved_version
            from client_imported_activation import selected_resource_validator
            validate = selected_resource_validator(self.resolver, self.paths, cancelled=cancelled,
                qualifications=self._semantic_qualifications)
            outcome = remove_saved_version(self.resolver, plan, cancelled=cancelled,
                validate_selection=validate)
            if outcome['status'] in {'version-removed', 'version-partially-removed'}:
                validate.committed()
            return outcome
        if not self._mutate(remove, 'remove'):
            return False
        self._clear_removal_plan()
        self.changed.emit()
        return True

    def _clear_removal_plan(self):
        self._removal_plan, self._removal_plan_id = None, ''

    @Slot(str, result=bool)
    def cancelRemoval(self, plan_id):
        if self._removal_plan is None or plan_id != self._removal_plan_id:
            return False
        self._clear_removal_plan()
        self._message = '已取消删除，资源文件和启用状态未改变。'
        self.changed.emit()
        return True

    @Slot()
    def requestRecovery(self):
        if (self._closed or self._busy or self._activation_plan is not None or self._removal_plan is not None
                or not self.recoveryRequired or self._lease_provider is None):
            return
        self._lease = self._lease_provider.acquireResourceLease()
        if not self._lease:
            self._message = '请先结束本局，并等待后台任务完成，再处理资源切换。'
            self.changed.emit()
            return
        def recover(cancelled):
            from resource_transaction import resource_write_lock
            from imported_resource_activation import recover_catalog_locked
            from imported_resource_removal import recover_saved_version_removal_locked, removal_recovery_required
            with resource_write_lock(self.resolver.root, wait=True):
                outcome = (recover_saved_version_removal_locked(self.resolver.root)
                           if removal_recovery_required(self.resolver.root)
                           else recover_catalog_locked(self.resolver.root))
            return dict(recovered=outcome, **self._read_inventory())
        if not self._begin('recover', recover):
            self._release_lease()

    def _release_lease(self):
        if self._lease:
            self._lease_provider.releaseResourceLease(self._lease)
            self._lease = ''

    def _apply_inventory(self, value):
        self._legacy_resource_directory = value.get('legacyResourceDirectory', self._legacy_resource_directory)
        self._resource_directory_exists = value.get('resourceDirectoryExists', self._resource_directory_exists)
        inventory = value['inventory']
        self._inventory_loaded = inventory is not None
        self._catalog_issue = inventory.catalog_issue or '' if inventory is not None else 'resource-inventory-unavailable'
        if value.get('pendingImportInventory'):
            self._import_inventory_pending = True
        if 'availableContexts' in value:
            self._set_available_contexts(value['availableContexts'])
            self._import_inventory_pending = False
        elif self._catalog_issue:
            self._set_available_contexts(())
        self._set_rows(inventory.rows if inventory is not None else [])

    @Slot(int, object, object)
    def _complete(self, token, value, error):
        self._jobs.pop(token, None)
        if token != self._token:
            return
        kind, self._kind, self._busy = self._kind, '', False
        self._release_lease()
        if self._closed:
            return
        if (kind in {'list', 'refresh'} and self._import_report is None and error is not None
                and error['code'] in {'resource-inventory-cancelled', 'import-cancelled'}):
            self._message = '检查已取消，保留上次已核对的资源状态。'
            self.changed.emit()
            return
        if kind == 'plan':
            plan = value['activationPlan'] if value is not None else None
            if value is not None and 'inventory' in value:
                self._apply_inventory(value)
            if self._cancel.is_set():
                self._message = '已取消配套核对，当前资源选择未改变。'
                self._finish_automatic_import(False)
                self.changed.emit()
            elif error:
                self._problem(error['code'], operation=kind, failure=error)
                self._finish_automatic_import(False)
            elif plan.rows:
                self._show_activation_plan(plan)
            else:
                self._submit_activation_plan(plan, {})
            return
        if kind == 'inspect-remove':
            if self._cancel.is_set():
                self._message = '已取消删除核对，资源文件未改变。'
            elif error:
                self._problem(error['code'], operation=kind, failure=error)
            else:
                self._removal_plan, self._removal_plan_id = value, str(token)
                self._message = '请核对删除范围；确认前不会改变资源。'
            self.changed.emit()
            return
        if value is not None:
            inventory = value.get('inventory')
            if 'inventory' in value:
                self._apply_inventory(value)
            error = error or value.get('operationError')
        if error:
            if kind in {'list', 'refresh'}:
                self._inventory_loaded = False
                self._set_rows([])
                self._set_available_contexts(())
            self._problem(error['code'], operation=kind, failure=error)
            if self._batch and kind == 'save':
                self._report_import('导入失败', success=False)
                return
        else:
            self._message = ('资源切换尚未完成，请处理后再使用。' if self.recoveryRequired else
                             '资源选择记录无法读取；已保存的版本仍予保留。' if self._catalog_issue else
                             '已读取保存版本。' if kind == 'list' else '文件完整性校验已完成。')
            conflict = value.get('versionConflict')
            if conflict is not None:
                self._conflict_pending = conflict
                self._message = '检测到本地已有同版本号的旧资源包，请确认是否覆盖替换。'
                self.changed.emit()
                return
            if kind == 'overwrite-remove':
                outcome = value['activated']
                next_url = outcome.get('nextFileUrl') if isinstance(outcome, dict) else None
                self.resourcesChanged.emit()
                if next_url:
                    self._import(next_url)
                    return
            if kind == 'cleanup-unused':
                outcome = value['activated'] or {}
                cnt = int(outcome.get('removedCount', 0))
                mb = float(outcome.get('freedBytes', 0)) / 1048576.0
                self._message = (f'已清理 {cnt} 个未使用的旧版本资源包，释放 {mb:.1f} MB 空间。'
                                 if cnt > 0 else '没有可清理的未使用旧版本。')
                if cnt > 0:
                    self.resourcesChanged.emit()
            summary = value.get('summary')
            if summary is not None:
                contexts = value.get('baseContexts', ())
                display_refs = value.get('displayRefs', ())
                if contexts or display_refs:
                    if self._cancel.is_set():
                        self._message = '资源版本已保存；已取消启用，当前资源选择未改变。'
                        self._report_import('启用已取消', success=False)
                        self.changed.emit()
                    elif contexts:
                        self._activate_imported_base(contexts)
                    else:
                        self._activate_imported_displays(display_refs)
                    return
                duplicate = summary.status == 'already-saved'
                self._message = ('该版本已经保存，启用状态未改变。' if duplicate else
                                 '资源版本已保存，尚未启用。')
                if inventory is None:
                    self._message += ' 列表暂时无法读取，请重新核对。'
                self._report_import('版本已保存')
            if kind == 'recover':
                self._message = '未完成的资源切换已处理，请重新核对可用资源。'
                self.resourcesChanged.emit()
            if kind == 'remove':
                outcome = value['activated']
                self._message = ('资源包已部分删除；未知或改动过的文件已保留。'
                                 if outcome['status'] == 'version-partially-removed'
                                 else '资源包已删除。')
                if inventory is None:
                    self._message += ' 列表暂时无法读取，请重新核对。'
                self.resourcesChanged.emit()
            if kind == 'activate':
                outcome = value['activated']
                duplicate = outcome['status'] == 'already-active'
                contexts = tuple(tuple(key.split(':')) for key in (outcome.get('contexts') or [outcome['context']]))
                context = contexts[0]
                display = value['activationRole'] == 'display'
                name = f'{context[0].upper()} ' + ('困难' if context[1] == 'difficult' else '噩梦')
                self._message = (f'{name}：此版本已经启用，资源选择未改变。' if duplicate
                                 else f'{name}作者显示组件已启用。' if display
                                 else _context_metadata(*context)['activatedMessage'])
                if len(contexts) > 1 and not display:
                    self._message = '基础结构与楼层控件已一并启用：' + '、'.join(
                        item[0].upper() + (' 困难' if item[1] == 'difficult' else ' 噩梦') for item in contexts)
                if value['retryPreparation']:
                    self._message = '此版本已重新校验，正在重新准备显示资源。'
                if display:
                    self._message += ' 配准由作者提供，尚未复核。'
                elif any(item[0] == 's1' for item in contexts):
                    self._message += ' 自动楼层识别尚未验证，暂不可用。'
                if not display and ('s0', 'difficult') in contexts:
                    self._message += ' ' + _ACTIVATION_CONTEXTS[('s0', 'difficult')]['notice']
                if inventory is None and self._batch is None:
                    self._message += ' 列表暂时无法读取，请重新核对。'
                elif inventory is not None and inventory.generation != outcome['generation']:
                    self._message = '资源选择随后发生了变化，请重新核对当前版本。'
                if not duplicate or value['retryPreparation']:
                    if self._batch:
                        self._batch.resources_changed = True
                    else:
                        self.resourcesChanged.emit()
                if not display and not duplicate:
                    keys = [f'{s}:{m}' for s, m in contexts]
                    if self._batch:
                        self._batch.activated_contexts.update(keys)
                    else:
                        self.baseActivated.emit(keys)
                self._finish_automatic_import(True)
        if error and kind == 'activate':
            self._finish_automatic_import(False)
        if kind in {'migrate', 'cleanup-legacy'}:
            if error and error.get('stagingRetained'):
                self._message += ' 有无法确认的迁移暂存文件已保留待核对：' + error.get('stagingPath', '')
            if not error:
                outcome = value['activated']
                if kind == 'migrate':
                    self._message = ('旧版资源已迁入软件目录。旧副本仍保留在原位置；'
                                     '确认不再供其他旧安装使用后，可清理旧副本以释放空间。')
                else:
                    removed = outcome.get('removedVersions', ())
                    count = len(removed) if isinstance(removed, (tuple, list)) else removed
                    self._message = f'已清理 {count} 个旧版资源副本；未知、改动或未迁入的文件保留。'
                    if outcome.get('cancelled'):
                        self._message += ' 清理已取消；已经完成的版本删除已保留，其余副本未清理。'
                    if outcome.get('recoveryRequired'):
                        self._message += ' 旧目录有未完成的删除操作，请先处理该目录的恢复记录。'
                if inventory is None:
                    self._message += ' 列表暂时无法读取，请重新核对。'
            if kind == 'migrate':
                # Also invalidate after a post-publication error: a committed
                # directory must not remain hidden behind an empty-root cache.
                self.resourcesChanged.emit()
        if error and not self._batch and kind in {'activate', 'remove', 'recover'} and self.recoveryRequired:
            self.resourcesChanged.emit()
        if kind == 'list' and self._import_report is not None:
            title, message = self._import_report
            self._import_report = None
            batch, self._batch = self._batch, None
            if batch:
                if batch.resources_changed or self.recoveryRequired:
                    self.resourcesChanged.emit()
                if batch.activated_contexts:
                    self.baseActivated.emit(sorted(batch.activated_contexts))
            self._import_inventory_pending = False
            self._message = message
            if error or self._catalog_issue:
                self._message += ' 列表暂时无法读取，请重新核对。'
            self.importCompleted.emit(title, self._message)
        self.changed.emit()

    def _set_rows(self, rows):
        decorated = []
        for row in rows:
            candidate_pairs = list(_ACTIVATION_CONTEXTS)
            for item in row.get('components') or ():
                if not isinstance(item, dict):
                    continue
                for ctx in item.get('contexts') or ():
                    if isinstance(ctx, str) and ':' in ctx:
                        pair = tuple(ctx.split(':', 1))
                        if pair not in candidate_pairs:
                            candidate_pairs.append(pair)
            contexts = [f'{season}:{mode}' for season, mode in candidate_pairs
                       if _activation_refs(row, season, mode) is not None]
            selected_labels = [_friendly_context_label(ctx) for ctx in row.get('selectedContexts') or ()]
            decorated.append(dict(
                row,
                friendlyTitle=_friendly_package_title(row),
                selectedContextLabels=selected_labels,
                canActivate=bool(contexts),
                activatableContexts=contexts,
            ))
        decorated.sort(key=lambda r: (0 if r.get('status') == 'selected' else 1,
                                      str(r.get('friendlyTitle') or ''),
                                      str(r.get('resourceVersion') or '')))
        rows = decorated
        current_keys = {row['key'] for row in rows}
        for key in tuple(self._display_models):
            if key not in current_keys:
                self._display_models.pop(key).deleteLater()
        for row in rows:
            if row['key'] in self._display_models:
                self._display_models[row['key']].reconcile(_display_options(row))
        if rows != self._rows:
            self._rows = deepcopy(rows)
            self.model.reconcile(rows)
            self.inventoryChanged.emit()

    def _problem(self, code, *, operation=None, failure=None):
        self._message = ('软件资源目录已有内容，无法整库迁入；请使用单包导入，已有资源已保留。' if code == 'resource-migration-target-exists' else
                         '迁移未完成，旧资源已保留。请核对源目录、目标空间和占用后重试。' if code.startswith('resource-migration-') else
                         '旧图包格式已停用，请获取新版资源包；已有文件已保留。' if code == 'legacy-format-unsupported' else
                         '请选择星图结构包（.xingtu-map / .xingtu-base）或作者路线包（.xingtu-route）。' if code == 'resource-package-extension-unsupported' else
                         '文件后缀与包内类型不一致，请核对结构包和作者路线包。' if code == 'resource-package-extension-mismatch' else
                         '此文件的资源类型不能作为结构包或作者路线包导入。' if code == 'resource-package-kind-unsupported' else
                         '请先导入并启用对应模式的基础结构包，再导入作者图。' if code == 'resource-display-base-context-not-active' else
                         '此结构包适用于旧整合算法，请导入适配原算法的新结构包；现有文件和作者包已保留。' if code == 'original-qt-base-required' else
                         '此路线包与当前启用的基础结构不匹配，请核对赛季、模式和配套结构。' if code == 'resource-display-base-version-mismatch' else
                         '基础结构包须包含同一模式的楼层控件，请获取完整基础包。' if code == 'resource-import-base-controls-pair-required' else
                         '作者显示依赖其他基础版本，请先核对配套资源；当前选择已保留。' if code == 'resource-dependency-not-selected' else
                         '审阅期间资源选择已改变，请重新核对配套版本；当前选择已保留。' if code == 'resource-catalog-superseded' else
                         '原作者版本的声明无法读取，暂不能确认替换范围；当前选择已保留。' if code == 'resource-previous-display-metadata-unavailable' else
                         '当前模式已有同名作者显示，暂不能同时启用；当前选择已保留。' if code == 'resource-display-profile-conflict' else
                         '此资源尚不能在当前版本启用，请获取对应的基础结构与楼层控件包。' if code == 'resource-activation-unavailable' else
                         '此版本暂无可核对的删除记录，请检查资源清单。' if code == 'resource-removal-unavailable' else
                         '资源删除尚未完成，请先处理未完成的操作。' if code == 'resource-removal-recovery-required' else
                         '操作已取消；若版本已经保存，可在列表中重新核对。' if code.endswith('-cancelled') else
                         '资源操作未完成，请检查资源包或重新核对本地版本。')
        if code in {'original-controls-bank-version-mismatch', 'original-controls-generator-version-mismatch'}:
            self._message = '楼层控件包与当前客户端版本不兼容，请使用配套版本的工具出包。'
        elif code.startswith('original-controls-'):
            self._message = '楼层控件校验未通过，请在帮助页查看具体错误码和资源校验详情。'
        if code in {'resource-archive-invalid-zip', 'resource-archive-directory-format'}:
            self._message = '资源包压缩文件已损坏或格式无效，请重新下载后再导入。'
        elif code == 'resource-archive-version-conflict':
            self._message = '本地已存在同版本号但内容不同的资源包，请先删除旧版本再重新导入。'
        elif code == 'resource-archive-storage-conflict':
            self._message = '目标资源目录正被占用，请关闭占用程序后重试。'
        elif code in {'resource-archive-not-regular-file', 'resource-archive-unavailable'}:
            self._message = '无法读取该文件，请确认文件未被移动、占用，且不是文件夹。'
        elif code == 'resource-archive-too-large':
            self._message = '文件体积超出上限，请确认选择的是星图资源包。'
        elif code in {'original-similarity-unavailable', 'original-declared-side-door-anchors-json-invalid'}:
            self._message = '结构包内部校验未通过，请重新获取最新版结构包。'
        elif code == 'resource-operation-failed':
            self._message = '导入未完成，请核对资源包是否完整，或在帮助页导出日志反馈。'
        if self._batch:
            self._message += f'（{code}）'
        self.errorReported.emit(dict(title='资源操作未完成', summary=self._message,
                                     raw=code, errorCode=code, action='resource:' + (operation or self._kind),
                                     errorDetails=(failure or {}).get('errorDetails', {}),
                                     exceptionType=(failure or {}).get('errorType', ''),
                                     traceback=(failure or {}).get('traceback', ''),
                                     phase='operation', kind='error'))
        self.changed.emit()

    @Slot()
    def cancel(self):
        if self.canCancel:
            if self._batch:
                self._batch.cancelled = True
            self._cancel.set()
            self.changed.emit()

    @Slot()
    def shutdown(self):
        self._closed = True
        self._batch = None
        self._import_report = None
        self._clear_activation_plan()
        self._clear_removal_plan()
        self._conflict_pending = None
        self._lease_blocked = False
        self.cancel()
