"""Qt consumer of the onboarding/import/save/control-trial protocol."""
from PySide6.QtCore import QObject, Property, Signal, Slot


class OnboardingService(QObject):
    changed = Signal()

    def __init__(self, *, settings, windows, coordinator, resources=None,
                 resource_resolver=None, custom_galleries=None,
                 startup_enabled=True, is_upgrade=False):
        super().__init__(coordinator)
        self.settings, self.windows, self.coordinator = settings, windows, coordinator
        self.resources = resources
        self.resource_resolver = resource_resolver
        self.custom_galleries = custom_galleries
        self._is_upgrade = bool(is_upgrade)
        self._active = (startup_enabled and not self._is_upgrade
                        and not settings.persistedValues.get("onboardingCompleted", False))
        self._has_structure = True
        self._has_route = True
        self._refresh_resource_presence()
        self._plan = self._build_plan()
        self._step, self._message, self._pending = 1, "", ""
        self._route_prompted = False
        self._saving_observed = False
        self._binding = self._control_binding()
        self._trial = dict(shown=False, hidden=False, shownSource="", hiddenSource="", mouseUsed=False)
        settings.saved.connect(self._saved)
        settings.changed.connect(self._settings_changed)
        windows.changed.connect(self.changed)
        coordinator.controlVisibilityChanged.connect(self._observe)
        coordinator.changed.connect(self._closing_changed)
        if resources is not None:
            resources.changed.connect(self.changed)
            for sig_name in ("resourcesChanged", "inventoryChanged", "availabilityChanged"):
                sig = getattr(resources, sig_name, None)
                if sig is not None:
                    sig.connect(self._resources_updated)
        if custom_galleries is not None and hasattr(custom_galleries, "changed"):
            custom_galleries.changed.connect(self._resources_updated)

    def _detect_structure(self):
        if self.resources is None and self.resource_resolver is None:
            return True
        if self.resources is not None:
            if getattr(self.resources, "_available_contexts", ()):
                return True
            for row in getattr(self.resources, "_rows", ()) or ():
                if row.get("status") == "damaged":
                    continue
                for comp in row.get("components") or ():
                    if isinstance(comp, dict) and comp.get("type") == "recognition-base":
                        return True
        if self.resource_resolver is not None:
            try:
                snap = self.resource_resolver.snapshot()
                for ctx in (getattr(snap, "contexts", None) or {}).values():
                    if isinstance(ctx, dict) or hasattr(ctx, "get"):
                        if ctx.get("recognitionBase") is not None:
                            return True
                    if getattr(ctx, "recognition_base", None) is not None:
                        return True
            except (OSError, ValueError, RuntimeError):
                pass
        return False

    def _detect_route(self):
        if self.resources is None and self.resource_resolver is None and self.custom_galleries is None:
            return True
        if self.resources is not None:
            for row in getattr(self.resources, "_rows", ()) or ():
                if row.get("status") == "damaged":
                    continue
                for comp in row.get("components") or ():
                    if isinstance(comp, dict) and comp.get("type") == "display":
                        return True
        if self.resource_resolver is not None:
            try:
                snap = self.resource_resolver.snapshot()
                if getattr(snap, "displays", ()):
                    return True
            except (OSError, ValueError, RuntimeError):
                pass
        if self.custom_galleries is not None:
            snap = getattr(self.custom_galleries, "snapshot", None) or {}
            for row in snap.get("galleries") or ():
                if isinstance(row, dict) and (not row.get("readonly") or row.get("source")):
                    if row.get("drawnCount", 0) > 0 or row.get("source"):
                        return True
        return False

    def _refresh_resource_presence(self):
        self._has_structure = self._detect_structure()
        self._has_route = self._detect_route()

    def _build_plan(self):
        # Put shortcut & controls trial first so background resource loading
        # completes while the user interacts, then only show missing resource steps.
        plan = ["hotkey", "controls"]
        if not self._has_structure:
            plan.append("structure")
        if not self._has_route:
            plan.append("route")
        return plan

    def _sync_plan_preserving_current(self):
        current_kind = self._step_kind()
        new_plan = self._build_plan()
        if current_kind in ("structure", "route") and current_kind not in new_plan:
            # Keep the step the user is currently viewing so it doesn't vanish mid-click.
            insert_at = len(new_plan) if current_kind == "route" else 2
            new_plan.insert(insert_at, current_kind)
        if new_plan != self._plan:
            self._plan = new_plan
            if current_kind in self._plan:
                self._step = self._plan.index(current_kind) + 1
            else:
                self._step = min(self._step, len(self._plan))

    def _step_kind(self):
        if 1 <= self._step <= len(self._plan):
            return self._plan[self._step - 1]
        return "hotkey"

    def _is_last_step(self):
        return self._step >= len(self._plan)

    active = Property(bool, lambda s: s._active, notify=changed)
    step = Property(int, lambda s: s._step, notify=changed)
    stepCount = Property(int, lambda s: len(s._plan), notify=changed)
    stepKind = Property(str, lambda s: s._step_kind(), notify=changed)
    isLastStep = Property(bool, lambda s: s._is_last_step(), notify=changed)
    hasStructurePackage = Property(bool, lambda s: s._has_structure, notify=changed)
    hasRoutePackage = Property(bool, lambda s: s._has_route, notify=changed)
    routePrompted = Property(bool, lambda s: s._route_prompted, notify=changed)
    canDismiss = Property(bool, lambda s: s._step_kind() != "structure" or s._has_structure, notify=changed)
    resourceBusy = Property(bool, lambda s: bool(getattr(s.resources, "busy", False)), notify=changed)
    canCancelImport = Property(bool, lambda s: bool(getattr(s.resources, "canCancel", False)), notify=changed)
    resourceMessage = Property(str, lambda s: str(getattr(s.resources, "message", "") or ""), notify=changed)
    message = Property(str, lambda s: s._message or s.settings.message if s._pending else s._message, notify=changed)

    def _control_binding(self):
        keys = self.settings.persistedValues.get("actionHotkeys") or []
        return keys[0] if keys else ""

    def _snapshot(self):
        visible = bool(self.windows.snapshot.get("controls", {}).get("visible"))
        available = not (self.coordinator.closing or self.settings.shortcutRecording or self.settings.busy)
        return dict(self._trial, panelVisible=visible, keyText=self._control_binding(),
                    canShow=available and not visible, canHide=available and visible,
                    keyboardReady=self._trial["shownSource"] == self._trial["hiddenSource"] == "keyboard",
                    canFinish=available and bool(self.settings.persistedValues.get("hotkey"))
                    and bool(self._control_binding()) and self._trial["shown"] and self._trial["hidden"])

    trial = Property("QVariantMap", _snapshot, notify=changed)

    def _resources_updated(self):
        prev_structure, prev_route = self._has_structure, self._has_route
        self._refresh_resource_presence()
        if not self._active:
            return
        self._sync_plan_preserving_current()
        kind = self._step_kind()
        if kind == "structure" and self._has_structure and not prev_structure:
            self._message = ""
        elif kind == "route" and self._has_route and not prev_route:
            self._message = ""
            self._route_prompted = False
        self.changed.emit()

    @Slot()
    def open(self):
        if self.coordinator.closing or self.coordinator._closed:
            return
        self._refresh_resource_presence()
        self._plan = self._build_plan()
        self._active, self._step, self._message = True, 1, ""
        self._route_prompted = False
        self.changed.emit()

    @Slot()
    def dismiss(self):
        if not self.coordinator.closing and not self._has_structure:
            if self._step_kind() != "structure":
                self._sync_plan_preserving_current()
                if "structure" in self._plan:
                    self._step = self._plan.index("structure") + 1
            self._message = "尚未检测到基础结构包，请先导入结构包再开始使用。"
            self.changed.emit()
            return
        self.settings.cancelShortcutCapture()
        self._active = False
        self.changed.emit()

    @Slot(str)
    def importStructurePackage(self, file_url):
        self.importPackages([file_url] if file_url else [])

    @Slot(str)
    def importRoutePackage(self, file_url):
        self.importPackages([file_url] if file_url else [])

    @Slot('QVariantList')
    def importPackages(self, urls):
        if self.resources is None or not urls or self.resources.busy:
            return
        self._message = ""
        self._route_prompted = False
        if len(urls) == 1:
            self.resources.importArchive(urls[0])
        else:
            self.resources.importArchives(urls)
        self.changed.emit()

    @Slot()
    def cancelImport(self):
        if self.canCancelImport:
            self.resources.cancel()

    @Slot()
    def openRoutePlaza(self):
        if self.coordinator.closing or self.coordinator._closed:
            return
        self.settings.cancelShortcutCapture()
        self._active = False
        self._message = ""
        self.changed.emit()
        if hasattr(self.coordinator, "pageRequested"):
            self.coordinator.pageRequested.emit("plaza")

    def _finish_onboarding(self):
        persisted = self.settings.persistedValues
        self._pending = "finish"
        if persisted.get("onboardingCompleted") is True:
            self._pending = ""
            self._active = False
        elif not (self.settings.setValue("onboardingCompleted", True)
                  and self.settings.saveFields(["onboardingCompleted"])):
            self._pending = ""
            self._message = self.settings.message

    @Slot()
    def skipRouteStep(self):
        if not self._active or self._step_kind() != "route" or self.coordinator.closing:
            return
        self._message = ""
        self._route_prompted = False
        if self._is_last_step():
            self._finish_onboarding()
        else:
            self._step += 1
        self.changed.emit()

    def _closing_changed(self):
        if self.coordinator.closing:
            self.settings.cancelShortcutCapture()
            self._active = False
            self.changed.emit()

    def _settings_changed(self):
        binding = self._control_binding()
        if binding != self._binding:
            self._binding = binding
            self._trial = dict(shown=False, hidden=False, shownSource="", hiddenSource="", mouseUsed=False)
        if self._pending and self.settings.busy:
            self._saving_observed = True
        elif self._pending and self._saving_observed:
            self._saving_observed = False
            self._message = self.settings.message
            fields = ["onboardingCompleted"] if self._pending == "finish" else ["hotkey", "actionHotkeys"]
            if any(self.settings.values.get(k) != self.settings.persistedValues.get(k) for k in fields):
                self._pending = ""
        self.changed.emit()

    def _observe(self, visible, source):
        if not self._active or self._step_kind() != "controls" or self.settings.shortcutRecording or not self._control_binding():
            return
        if visible:
            self._trial.update(shown=True, shownSource=source)
        elif self._trial["shown"]:
            self._trial.update(hidden=True, hiddenSource=source)
        self._trial["mouseUsed"] |= source == "mouse"
        self.changed.emit()

    @Slot(bool)
    def tryControls(self, visible):
        snapshot = self._snapshot()
        if snapshot["canShow" if visible else "canHide"]:
            self.coordinator.toggleControls()

    @Slot()
    def back(self):
        if not self.settings.busy and self._step > 1:
            self.settings.cancelShortcutCapture()
            self._step -= 1
            self._message = ""
            self.changed.emit()

    @Slot()
    def advance(self):
        if not self._active or self.settings.busy or self.coordinator.closing:
            return
        kind = self._step_kind()
        if kind == "structure":
            if getattr(self.resources, "busy", False):
                self._message = "正在导入结构包，请稍候…"
            elif not self._has_structure:
                self._message = "尚未检测到基础结构包，请先点击“导入结构包”导入后再继续。"
            elif self._is_last_step():
                self._finish_onboarding()
            else:
                self._step += 1
                self._message = ""
            self.changed.emit()
            return
        if kind == "route":
            if getattr(self.resources, "busy", False):
                self._message = "正在导入路线包，请稍候…"
            elif not self._has_route:
                self._route_prompted = True
                self._message = "尚未导入路线包，建议点击“前往路线广场”挑选路线，或导入本地路线包。"
            elif self._is_last_step():
                self._finish_onboarding()
            else:
                self._step += 1
                self._message = ""
                self._route_prompted = False
            self.changed.emit()
            return
        if self.settings.shortcutRecording:
            if kind == "hotkey" and not self.settings.shortcutCandidate:
                self._message = "请先确认地图键，再继续。"
                self.changed.emit()
                return
            self._pending = "next" if kind == "hotkey" else "bindings"
            if not self.settings.confirmShortcutCapture():
                self._pending = ""
                self._message = self.settings.message
            self.changed.emit()
            return
        fields = ["hotkey", "actionHotkeys"]
        values, persisted = self.settings.values, self.settings.persistedValues
        if not values.get("hotkey") or (kind == "controls" and not (values.get("actionHotkeys") or [""])[0]):
            self._message = "请先确认地图键与控件键，再继续。"
        elif any(values.get(k) != persisted.get(k) for k in fields):
            self._pending = "next" if kind == "hotkey" else "bindings"
            if not self.settings.saveFields(fields):
                self._pending = ""
                self._message = self.settings.message
        elif kind == "hotkey":
            self._step += 1
            self._message = ""
        elif not self._snapshot()["canFinish"]:
            self._message = "请用已确认的控件键显示一次，再隐藏一次；鼠标兜底会单独记录。"
        elif not self._is_last_step():
            self._step += 1
            self._message = ""
        else:
            self._finish_onboarding()
        self.changed.emit()

    def _saved(self):
        pending, self._pending = self._pending, ""
        if not self._active or self.coordinator.closing:
            return
        if pending == "next":
            self._step += 1
            self._message = ""
        elif pending == "bindings":
            self._message = "快捷键已保存，请用新的控件键重新显示、隐藏各一次。"
        elif pending == "finish" and self.settings.persistedValues.get("onboardingCompleted") is True:
            self.settings.cancelShortcutCapture()
            self._active = False
        self.changed.emit()
