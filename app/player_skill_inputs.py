"""Worker-owned input edges and HUD evidence for player movement skills."""
from dataclasses import dataclass

if __package__:
    from . import player_hud_sensors as hud
else:
    import player_hud_sensors as hud


@dataclass(frozen=True)
class TrackingOptions:
    role: str = "generic"
    weapon_enabled: bool = False
    charge_button: str = "RMB"
    upgrade_level: int = 3
    dash_seconds: float = 0.
    treasure_route: bool = False
    faction: str = "survivor"
    enabled: bool = True

    @classmethod
    def from_settings(cls, values):
        return cls(
            role=values.get("playerRole", "generic"),
            weapon_enabled=values.get("playerWeaponEnabled", False),
            charge_button=values.get("playerChargeButton", "RMB"),
            upgrade_level=values.get("playerLoadLevel", 3),
            dash_seconds=values.get("playerDashSeconds", 0.),
            treasure_route=values.get("playerTreasureRoute", False),
            faction=values.get("playerTrackingFaction", "survivor"),
            enabled=values.get("playerTrackingEnabled", True),
        )


class SkillInputs:
    def __init__(self, options):
        self.options = options
        self.previous_keys = None
        self.last_icon = self.pending_cast = None
        self.charge_start = self.pending_release = None
        self.aroma = self.edge_red = None
        self.last_hud = float("-inf")
        self.last_aroma_change = float("-inf")

    @property
    def rois(self):
        if self.options.role in ("hero", "protagonist"):
            return (hud.SKILL_ICON_ROI,)
        if self.options.role == "sage":
            return hud.DAMAGE_EDGE_ROIS
        return ()

    def confirmation_due(self, now):
        return ((self.pending_cast is not None and now >= self.pending_cast[0] + .12)
                or (self.pending_release is not None and now >= self.pending_release + .10))

    def update(self, engine, token, now, keys, *, sampled, extras, aroma):
        # Prime on focus/context entry. Already held buttons are not new actions.
        old = self.previous_keys if self.previous_keys is not None else keys
        self.previous_keys = keys.copy()
        pressed, released = keys - old, old - keys
        role = self.options.role
        if role == "protagonist" and "F" in pressed:
            engine.trigger_skill(token, now, 2004)
        if role in ("hero", "protagonist"):
            if "E" in pressed and now - self.last_hud <= .16 and self.last_icon is not None:
                self.pending_cast = now, self.last_icon
            if sampled:
                icon = hud.skill_icon_sample(extras[0])
                if self.pending_cast is not None and now >= self.pending_cast[0] + .12:
                    start, before = self.pending_cast
                    if now - start <= .18 and hud.skill_entered_cooldown(before, icon):
                        engine.trigger_skill(token, now, 2042 if role == "hero" else 2001,
                                             duration=self.options.dash_seconds)
                    self.pending_cast = None
                self.last_icon = icon
        if sampled and role == "sage":
            red = hud.damage_edge_score(*extras)
            if (red is not None and self.edge_red is not None and now-self.last_hud <= .25
                    and self.edge_red <= 25 and red >= 45 and red-self.edge_red >= 30):
                engine.trigger_skill(token, now, 2023)
            self.edge_red = red
        if sampled:
            if aroma is not self.aroma and self.last_hud != float("-inf"):
                self.last_aroma_change = now
                self.charge_start = self.pending_release = None
            self.aroma = aroma
            self.last_hud = now
        if self.options.weapon_enabled:
            self._weapon(engine, token, now, keys, pressed, released, sampled)

    def _weapon(self, engine, token, now, keys, pressed, released, sampled):
        key = self.options.charge_button
        if key == "RMB" and "LMB" in keys:
            self.charge_start = self.pending_release = None
            return
        # For a shared left button require a known inactive aroma state before
        # and after release. A switch invalidates the entire held interval.
        if key == "LMB" and (self.aroma is not False or now-self.last_hud > .2):
            self.charge_start = self.pending_release = None
            return
        if key in pressed and now - self.last_aroma_change >= .15:
            self.charge_start = now
        if key in released and self.charge_start is not None:
            held = now - self.charge_start
            self.charge_start = None
            if held >= .15:
                if key == "LMB":
                    engine.await_weapon_confirmation(token, now, held)
                    self.pending_release = now
                else:
                    engine.trigger_skill(token, now, 1303, charge=held)
        if sampled and self.pending_release is not None and now >= self.pending_release + .1:
            engine.confirm_weapon(token, now)
            self.pending_release = None
