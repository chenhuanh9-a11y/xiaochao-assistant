"""Offline HUD readers. Inputs are uint8 BGR crops in normalized client coordinates.

Crop with crop_roi or request the equivalent pixel rectangle from capture.
Canonical sampling grids are the 2560x1417 heading and 1334x750 status HUDs.
"""

import base64
import zlib

import cv2
import numpy as np


HEADING_ROI = (0.039, 0.110, 0.094, 0.208)
SPRINT_ICON_ROI = (82/1334, 682/750, 126/1334, 722/750)
# Bounds include the small animation offset of the glyph alongside the arc.
ENCUMBRANCE_ICON_ROI = (496/1024, 376/576, 540/1024, 426/576)
AROMA_ICON_ROI = (0.186, 0.015, 0.221, 0.075)
AROMA_DIGITS_ROI = (0.194, 0.055, 0.213, 0.075)
# One small acquisition covering the calibrated slot and its two neighbours.
AROMA_BAR_ROI = (194/1334, 11/750, 349/1334, 56/750)


def crop_roi(frame, bounds):
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = (round(n * size) for n, size in zip(bounds, (w, h, w, h)))
    return frame[y0:y1, x0:x1]


def _canonical(roi, size):
    if (not isinstance(roi, np.ndarray) or roi.dtype != np.uint8 or roi.ndim != 3
            or roi.shape[2] != 3 or min(roi.shape[:2]) < 12):
        return None
    return roi if roi.shape[:2] == size[::-1] else cv2.resize(roi, size)


def _bag_shape(width, height, outline):
    shape = np.zeros((height, width), np.uint8)
    cv2.fillPoly(shape, [np.array(outline, np.int32)], 1)
    return shape.astype(bool)


# Relative silhouette geometry only. The upright glyph has a narrow raised
# head on the right. The overloaded figure leans forward and is wider.
_UPRIGHT = _bag_shape(16, 22, [(7,3),(10,0),(14,0),(15,3),(13,9),(15,19),
                                (13,21),(9,21),(7,18),(5,21),(0,17),(2,11),(5,7),(8,8)])
_HEAVY = _bag_shape(16, 22, [(11,2),(13,0),(15,0),(15,5),(13,8),(15,17),
                              (11,20),(5,21),(1,17),(0,12),(2,8),(5,5),(9,5),(10,8)])
_LEANING = _bag_shape(25, 20, [(0,6),(5,4),(8,0),(14,0),(18,4),(20,2),(24,2),
                                (24,7),(18,10),(16,18),(13,19),(9,16),(4,15)])


def read_encumbrance_icon(roi):
    """Classify the coloured load glyph; a blank capture supplies no evidence."""
    tile = _canonical(roi, (44, 50))
    if tile is None or tile.max() <= 4 or np.all(tile == tile[0, 0]):
        return None, 0.
    hsv = cv2.cvtColor(tile, cv2.COLOR_BGR2HSV)
    warm = cv2.bitwise_or(cv2.inRange(hsv, (0, 40, 130), (36, 255, 255)),
                          cv2.inRange(hsv, (169, 40, 130), (179, 255, 255)))
    count, labels, stats, centers = cv2.connectedComponentsWithStats(warm)
    for i in range(1, count):
        x, y, w, h, area = stats[i]
        cx, cy = centers[i]
        if not (17 <= cx <= 33 and 16 <= cy <= 32 and 115 <= area <= 460):
            continue
        mask = labels[y:y+h, x:x+w] == i
        hue, sat, _ = np.median(hsv[y:y+h, x:x+w][mask], axis=0)
        # Red straddles the HSV wrap point, so count both tails together.
        hues = hsv[y:y+h, x:x+w, 0][mask]
        if np.mean((hues <= 6) | (hues >= 169)) >= .8 and sat >= 80:
            category, shape = "overloaded", _LEANING
        elif 10 <= hue <= 19 and sat >= 100:
            category, shape = "heavy", _HEAVY
        elif 19 <= hue <= 34 and 45 <= sat <= 125:
            category, shape = "medium", _UPRIGHT
        else:
            continue
        sh, sw = shape.shape
        if not (.72*sw <= w <= 1.3*sw and .72*sh <= h <= 1.3*sh):
            continue
        glyph = cv2.resize(mask.astype(np.uint8), (sw, sh), interpolation=cv2.INTER_NEAREST)
        score = np.count_nonzero(glyph & shape) / np.count_nonzero(glyph | shape)
        if score >= .74:
            return category, float(score)
    return "light", 1.


# Quantized local contrast of the running figure in hall_off/00_moving0_001.
# Its silhouette persists in both states; colour is sampled on its bright strokes.
_SPRINT_PACKED = np.frombuffer(bytes.fromhex(
    "777777765443222244567777777665444322225677777666555544221594466777667665554439cf"
    "ff545677777655457679afffb246667789abbdfffecfca0256776786769ecfcf9ed0035677678998"
    "7454be8ef80246666565542100ecbd000145667666643206fcb01cf924567766564437cdafffef93"
    "447776798bcc9cbfe10bf745778abb9526fc9401339ff8888754448afe62445559a4666556576cfb"
    "1347656656666564333dd224776566667776455aba44567677777877649efcd55566677777786665"
    "e634555666676666675655682334444455554556"
), np.uint8)
_RUNNER = np.column_stack((_SPRINT_PACKED >> 4, _SPRINT_PACKED & 15)).astype(np.float32).reshape(20, 22)
_STROKES = _RUNNER >= 12
_STROKE_MID = np.count_nonzero(_STROKES) // 2
# Reject scenery using the figure and its immediate outline only.
_OUTLINE = cv2.dilate(_STROKES.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
_RUNNER = _RUNNER[_OUTLINE]
_RUNNER -= _RUNNER.mean()
_RUNNER /= np.linalg.norm(_RUNNER)
_OUTLINE_PIXELS = np.flatnonzero(_OUTLINE)
_STROKE_PIXELS = np.flatnonzero(_STROKES)


def read_sprint_icon(roi):
    """Return the visible Shift-icon state and evidence score, independent of stamina."""
    if (not isinstance(roi, np.ndarray) or roi.dtype != np.uint8 or roi.ndim != 3
            or roi.shape[2] != 3 or min(roi.shape[:2]) < 16):
        return None, 0.0
    small = cv2.resize(roi, (22, 20), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
    detail = (gray - cv2.GaussianBlur(gray, (0, 0), 2)).take(_OUTLINE_PIXELS)
    detail -= detail.mean()
    norm = np.linalg.norm(detail)
    if norm < 20 or cv2.meanStdDev(cv2.Laplacian(gray, cv2.CV_32F))[1][0, 0] < 5:
        return None, 0.0
    match = float((detail @ _RUNNER) / norm)
    if match < 0.24:
        return None, 0.0
    # A few strokes can overlap bright scenery. Use their median colour.
    strokes = small.reshape(-1, 3).take(_STROKE_PIXELS, axis=0)
    strokes.partition(_STROKE_MID, axis=0)
    blue, green, red = map(int, strokes[_STROKE_MID])
    if red-blue >= 31 and green-blue >= 18:
        return True, min(1.0, match)
    if red-blue <= 27 and green-blue <= 14 and min(blue, green, red) >= 55:
        return False, min(1.0, match)
    return None, 0.0


_Y, _X = np.mgrid[-66:67, -66:67]
_ANNULUS = np.where((_X**2 + _Y**2 > 22**2) & (_X**2 + _Y**2 < 34**2))
_ANGLE = np.deg2rad(np.arange(360))[:, None]
_RADII = np.arange(32, 59)
_RY = np.rint(66 - np.cos(_ANGLE)*_RADII).astype(int)
_RX = np.rint(66 + np.sin(_ANGLE)*_RADII).astype(int)
_WINDOW = np.arange(-8, 9)[:, None]
_INSIDE = _WINDOW + [-29, -27, 27, 29]
_OUTSIDE = _WINDOW + [-43, -41, 41, 43]


_PLAYER_COLORS = {
    "gold": ((15, 101, 125), (41, 255, 255)),
    "blue": ((90, 100, 115), (129, 255, 255)),
}


def _disc_color(hsv):
    # Only sample the fixed local disc, never a remote player or its arrow.
    core = hsv[58:81, 59:82]
    for name, bounds in _PLAYER_COLORS.items():
        if cv2.countNonZero(cv2.inRange(core, *bounds)) > core.shape[0] * core.shape[1] * .35:
            return name
    return None


def map_player_point(frame, bounds):
    """Find the local disc near the map viewport focus, independent of layout extents."""
    h, w = frame.shape[:2]
    # The left HUD offsets the focus. Measured centres: 754/1334 and 1465/2560.
    focus = np.array([.569*w, .5*h])
    icon = _canonical(crop_roi(frame, HEADING_ROI), (141, 139))
    color = _disc_color(cv2.cvtColor(icon, cv2.COLOR_BGR2HSV)) if icon is not None else None
    # A running player can leave the opening focus. Only expand the search
    # when the local HUD identifies which teammate to follow.
    reach = (.075 if color else .018) * h
    margin = round(reach + .022*h)
    x0, y0, x1, y1 = map(int, bounds)
    x0, y0 = max(0, x0, round(focus[0])-margin), max(0, y0, round(focus[1])-margin)
    x1, y1 = min(w, x1, round(focus[0])+margin), min(h, y1, round(focus[1])+margin)
    if x0 >= x1 or y0 >= y1:
        return None
    hsv = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2HSV)
    candidates = []
    for name, limits in _PLAYER_COLORS.items():
        if color and name != color:
            continue
        mask = cv2.inRange(hsv, *limits)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, a, b = cv2.boundingRect(contour)
            if not (.007*h <= min(a, b) and max(a, b) <= min(.04*h, 1.6*min(a, b))):
                continue
            # Fill the slot digit, then exclude the attached pointer from the centre.
            disc = np.zeros((b+2, a+2), np.uint8)
            cv2.drawContours(disc, [contour], 0, 255, cv2.FILLED, offset=(1-x, 1-y))
            distance = cv2.distanceTransform(disc, cv2.DIST_L2, 5)
            radius = distance.max()
            if radius < .39*min(a, b) or cv2.countNonZero(mask[y:y+b, x:x+a]) < .4*a*b:
                continue
            yy, xx = np.nonzero(distance >= radius - .65)
            point = np.array([x0+x-1+xx.mean(), y0+y-1+yy.mean()], dtype=np.float32)
            if np.linalg.norm(point-focus) <= reach:
                candidates.append(point)
    return candidates[0] if len(candidates) == 1 else None


def _center_heading_icon(image):
    # The pointer is only a few pixels outside the disc. Even a small HUD
    # offset can make the annulus measure the disc edge instead of the pointer.
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    color = _disc_color(hsv) or "gold"
    mask = cv2.inRange(hsv, *_PLAYER_COLORS[color])
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for contour in contours:
        if not 500 <= cv2.contourArea(contour) <= 2200:
            continue
        disc = np.zeros(mask.shape, np.uint8)
        cv2.drawContours(disc, [contour], 0, 255, cv2.FILLED)
        distance = cv2.distanceTransform(disc, cv2.DIST_L2, 5)
        radius = float(distance.max())
        if not 13 <= radius <= 29:
            continue
        ys, xs = np.nonzero(distance >= radius - .8)
        dx, dy = 70 - xs.mean(), 69 - ys.mean()
        if abs(dx) <= 16 and abs(dy) <= 16:
            candidates.append((radius, dx, dy))
    if not candidates:
        return image, False, color
    _, dx, dy = max(candidates)
    if max(abs(dx), abs(dy)) < .25:
        return image, True, color
    shift = np.float32([[1, 0, dx], [0, 1, dy]])
    return cv2.warpAffine(image, shift, (image.shape[1], image.shape[0])), True, color


def _fan_heading(patch, centered):
    """Look for both bright-to-dark flanks across the fan's radial extent."""
    if not centered:
        return None, 0.0
    # The fan lifts all three channels. A coloured neighbouring HUD glyph
    # can have a very strong luminance edge without this white overlay.
    polar = patch[_RY[:, :20], _RX[:, :20]].astype(np.int16)
    # Measure each flank once. Changing the candidate width only shifts it.
    delta = np.roll(polar, -5, axis=0) - np.roll(polar, 5, axis=0)
    left = np.partition(delta.min(axis=2), 7, axis=1)[:, 7]
    right = np.partition(-delta.max(axis=2), 7, axis=1)[:, 7]
    best = np.zeros(360, np.float32)
    for half_width in (39, 42, 45, 48):
        flanks = np.minimum(np.roll(left, half_width), np.roll(right, -half_width))
        best = np.maximum(best, flanks)
    peak = int(best.argmax())
    offsets = (np.arange(360) - peak + 180) % 360 - 180
    strength = best[peak]
    if strength < 26 or best[np.abs(offsets) > 18].max() > .75 * strength:
        return None, 0.0
    weights = np.maximum(best - .5 * strength, 0) * (np.abs(offsets) <= 10)
    return float((peak + np.average(offsets, weights=weights)) % 360), float(min(.85, strength / 40))


def read_heading(roi):
    """Return clockwise degrees from map-up and a 0..1 evidence score."""
    im = _canonical(roi, (141, 139))
    if im is None:
        return None, 0.0
    im, centered, color = _center_heading_icon(im)
    patch = im[3:136, 4:137]
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    h, s, v = hsv[_ANNULUS].T
    lower, upper = _PLAYER_COLORS[color]
    pointer = (h >= lower[0]) & (h <= upper[0]) & (s >= lower[1]) & (v >= lower[2])
    if pointer.sum() < 15:
        return _fan_heading(patch, centered)
    ys, xs = _ANNULUS
    x, y = xs[pointer] - 66, ys[pointer] - 66
    concentration = np.hypot(x.sum(), y.sum()) / np.hypot(x, y).sum()
    if concentration < 0.75:
        return _fan_heading(patch, centered)
    bearing = np.degrees(np.arctan2(x.sum(), -y.sum())) % 360
    grey = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    fan, confidence = _fan_heading(patch, centered)
    sharp = cv2.Laplacian(grey, cv2.CV_16S)[_ANNULUS].std() >= 3
    if fan is not None:
        if not sharp:
            return fan, confidence
        delta = (fan - bearing + 180) % 360 - 180
        if abs(delta) <= 10:
            return float((bearing + .3 * delta) % 360), float(concentration * confidence)
    # A single bright edge can validate local contrast but must not rotate
    # the pointer towards the first maximum of a flat or asymmetric profile.
    angles = np.r_[np.arange(-51, -18), np.arange(19, 52)] + round(bearing)
    samples = grey[_RY[angles % 360], _RX[angles % 360]]
    profile = np.zeros(360, dtype=np.int16)
    profile[angles % 360] = np.partition(samples, 13, axis=1)[:, 13]
    scores = (profile[(_INSIDE + round(bearing)) % 360]
              - profile[(_OUTSIDE + round(bearing)) % 360]).mean(axis=1)
    strength = scores.max()
    if not sharp or strength < 5:
        # Bright scenery can erase both sides of the translucent fan. Accept
        # a pointer alone only if it tapers away from a verified disc.
        if centered and 90 <= len(x) <= 185 and concentration >= .97:
            theta = np.deg2rad(bearing)
            along = x*np.sin(theta) - y*np.cos(theta)
            across = x*np.cos(theta) + y*np.sin(theta)
            base = across[(along >= 23) & (along < 26)]
            tip = across[along >= 29]
            if len(base) >= 32 and len(tip) >= 6 and tip.std() < .8 * base.std():
                return float(bearing), float(.7 * concentration)
        return fan, confidence
    return float(bearing), float(concentration * min(1, strength/25))


# Phase-1 TRAIN glyphs, 4-bit contrast-normalized features. First two are
# wind and party icons (25x23), then the eleven observed 0..100 labels (15x25).
_PACKED = (
    b"c-lRce{2)y8OKSg{kes^KqaOs&b{Z59|gPIYbeo34{~<8X=>cYcG7=_OGun{>hK7yoiId}K<sn=nCS?`mre6ZtBz"
    b"RetTEO<+G!EpRISsfH~M2RX;`G|iqOVupX0=KoO|}19r*A2-22-4-1olE^DJl)Mc_E=U^up@MLaxj>In@cK`DrR6"
    b"Q+zlyS0HA`z9lvuD@{&cwg*`c<swudBUL{^4N+zhfh&^I^ke5N3h^Ufvrl-M8G?|V1sF%7qG&6%n%9r37f`CZLlF"
    b"8YS{$|!U^pFM;sq?!;gfm-CP|0-7Hy+zmP|V=`JWrl8^=GGLg2!7vv0ygF(dJE_m~sgct3r5+#14OX3I%mOMN$Zh"
    b"R>bckapCR|R*e=Mvcuq7wX%)gWn!Fyo$(c_n+ayGq>a9M}Dc?2+zEozTy5SHG@UZ}m2_I~&|%4r%}Jw$tv_ty{Ki"
    b"G4VN5Y-!+lLh8DKBV<!I@c39jD^PFcIf8dM)ObT6lIa9`M|c6R*F53{N<_*0Eg@FPD%Jl7e<g{MXlf$jIaP>RNOa"
    b"yh(BYBVuVMj3u?J4{flf#Ue*0~xQh;%MWOy^i7j~$KSTD<9>;t$$-B5L48HW<t32;6L)$amOl7v-!JkOxe+XHYk3"
    b"#BOl@hN~}7OH-L)!hIqOHg$KfDTZK1DFyr0R0C12@JD<H}Pc26gdXxMXBqb%?D<s<{bdTjuzO6SMj}fG4RaZKdHk"
    b"X3Ga}hxWQz1x@^9f8{Gbq4%ulUKCJ{-^1%G%RYF~1Pg3@OTmljGiy`G!sWM>65!x44L&|*ejaI+}h9?uRI`>ydla"
    b"9$$V;2L|z1&`L^o^;i79BkZ9Ehl+u|#CFr<7cFp`K9H@TdiJ)M{8Yi}vHDj{caz%-&x*>CWq3!Xx_;*65f8zz?zu"
    b"z^>megV!LuQ-*c$gT0!`NusA8EG4L{8jM(xT{o8QvzE%5V=(HCTdI)OJ@NU$$*AWBeDoYNwwDK0Y_Fze(v;`Z5p`"
    b"}ca;Pe_LZeMr6RFD~_Z8BTmy8Z=E|mzCc_DLD{z^+MEGFV71l~ASh$UhvZEj5wyPzD?R87-dI~B*?*_Sl+9Kg)Wx"
    b"2$yEb+6Ri$sh<u8?yIGqz9I&Q+kb^IPI&@lAV&PnLMRl_mpm|mFw)Dm*Gjn#w;d##QFMT{&J1oHyKiHPOTw(M|p7"
    b"Ka=<%h@J)G=j!ewqM*yi69<dcvby1yx8Dc~BZY`#rW!Ho{yS8{Sv;O{X2(oM1LTVlZ(%1!+Nli<o=6&AY8oPFm!S"
    b"v7nyve=;iU8HUb@pAbbVaVS^Hk2<VOh6aUCK*D>0y?jUSlV1^pzKWVElpED{F*$mADKRll?sH^GTm(%FhAcQKrsO"
    b"ucFv<Ci@v@U+8-|i5&voR&Y8)BOtb{SaJeva}5O!=P5L1hTWgKeBp5VE?nW^aKYyr8XM2THPQ(crw<QKyf`3<ZL@"
    b"oQzGnf>JU;H+^xe!1|BxM~7ANZLnD^T{Z2GRaS3s`RGUFIjg28v;e%<$w^K?OG^~^*A2Vr{M^u02qMnnGJ*~h<;6"
    b"O$NZ^;qH2A_vX3LQK=n0%Lbua;EPI^)xUT&Wy-+Q;P}BNuhy<V}(>Ik<ip&o?vF?%meMB%Zk3AOr<b0b3erf+;@G"
    b"H@?Dr}fbFj%J4N>R`ulHJU=#>1*;Y3G`Y(|Gn?c`6zvc2ARMsGCPN}0C@VUY4>m@=Z5;Wl6l0K5Wghj{t>mUG+eM"
    b"zard3Uch<w$ylI_SOu!j7B1Q#@e2rC`amLNgZjJgND912s+FWS0o|%}aET={sfyr9$_-G=Sgxf=KBTIA>_6mKn--"
    b";Mfc5PSbah9KZp!g1zc9Bu=s!{t`p>k8{W_uWu}w?3fvmjKI(-gW1f?P!a_Ah3UKLh7IoF)ZjaCdQt)(U^Mb1d8U"
    b"q-Jpz17jU5^-D-YQFE5ZYICv}(EHDuQnN*ziX?x3;v@Shx1din^m&st4(BN2{`*D}L*LKc1hn#qoH#+ZmsRZF$ZD"
    b"0V28N=&ZJ8AXO?n7!VseK;fKim{m)CAn{XbIxE#-ejGdnMs5^a*m+y$#85T5mF3ZFny0{I9f8}yd@_==K_uve@-O"
    b"z%%m1y!+pTPVLg>vSk!|5aGG;wA*C&97d&Be&dj~Hh`svSJ0Ch8^y&&grR_o9lQ*6!*5{05udb~J{bt@JBFXU&mk"
    b"PDKi&Po`_SLU3Gi#z#p>vS0<^8<F=agWnP@9nspI2ey$>pXyBz@L5>a*lq@q;wl3ci5v5HwqImfRlL9vJo6^(TNw"
    b"-@gn5e7>d6ve&Rz^#C3WWZ>`EtL4E!z~%EiKWz4DUm)-TW7DTTdN^mQ>4$UX0LW{>l{!1M|8M<%)?VvXQ8~bxO2s"
    b"<6OL6Bntfx(O>Ix|Aa`5*xcGuXb3!vVsu0V8TKLcXUnc2WZ_|-j4c?`#HeJqT7M%mykc?sIX6VdQ!RwBs$c^Fqv1"
    b"fym4YB)ThhR+(*?A0;zKy|t(`aTv7{}6sQBT{p(&b;$R=L(#t?bTHVH@=n4cp}EhJOuBgw>4E(aj(kh+d8fE2IJ;"
    b"lWuF1xwCXC>_o{t)4}_Ak+uW;dRfoNFDvx{BW68ze@<1Z{$c5ykR@hM<vRC5y`d*E{dmMfRI~8-UIt_K|J^xCmwp"
    b"W{q$Mm=0`Oq_^<R^pKnDPDoVj^M#eQ1V3_uGS$TBv<|C@~xU&bj{smI^sF"
)


def _templates():
    data = np.frombuffer(zlib.decompress(base64.b85decode(_PACKED)), np.uint8)
    unpacked = np.column_stack((data >> 4, data & 15)).ravel()
    icons = unpacked[:1152].reshape(2, 576)[:, :575]
    digits = unpacked[1152:].reshape(11, 376)[:, :375]
    def normalize(rows):
        rows = rows.astype(np.float32)
        rows -= rows.mean(axis=1, keepdims=True)
        return rows / np.linalg.norm(rows, axis=1, keepdims=True)
    return normalize(icons), normalize(digits)


_ICONS, _DIGITS = _templates()
# Smaller source glyphs have already lost high-frequency strokes at capture.
_SMALL_DIGITS = np.stack([cv2.GaussianBlur(t.reshape(15, 25), (5, 5), 0.75).ravel()
                          for t in _DIGITS])
_SMALL_DIGITS -= _SMALL_DIGITS.mean(axis=1, keepdims=True)
_SMALL_DIGITS /= np.linalg.norm(_SMALL_DIGITS, axis=1, keepdims=True)


def _scores(patch, templates):
    data = patch.flatten().astype(np.float32)
    data -= data.mean()
    norm = np.linalg.norm(data)
    if norm < 6*np.sqrt(data.size):
        return np.zeros(len(templates))
    return templates @ data / norm


def read_aroma(roi):
    """Read AROMA_ICON_ROI (includes digits) or the three-slot AROMA_BAR_ROI.

    Absence needs a recognized party glyph as evidence of a visible HUD.
    Active with unreadable digits is distinct from active with zero stacks.
    """
    if not isinstance(roi, np.ndarray) or roi.ndim != 3:
        return None, None, 0.0
    single_slot = roi.shape[1] < 2 * roi.shape[0]
    im = _canonical(roi, (47 if single_slot else 155, 45))
    if im is None:
        return None, None, 0.0
    grey = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
    centers = (23,) if single_slot else (23, 77, 131)
    scores = np.array([_scores(grey[4:29, x-11:x+12], _ICONS) for x in centers])
    i = int(scores[:, 0].argmax())
    icon = float(scores[i, 0])
    party = float(scores[:, 1].max())
    if icon < 0.77:
        if icon < 0.55 and party > 0.78:
            return False, 0, min(1.0, party)
        return None, None, 0.0
    x = centers[i]
    digit_scores = _scores(grey[30:45, x-12:x+13], _SMALL_DIGITS if roi.shape[0] < 45 else _DIGITS)
    order = np.argsort(digit_scores)
    best = int(order[-1])
    score = float(digit_scores[best])
    if score < 0.86 or score - digit_scores[order[-2]] < 0.001:
        return True, None, 0.0
    return True, best * 10, min(1.0, icon, score)


# Interior and immediate surround of the E disc in base_0.jpg (exclude key label).
SKILL_ICON_ROI = (.872, .869, .930, .963)
DAMAGE_EDGE_ROIS = ((.004, .46, .018, .50), (.982, .46, .996, .50))


def skill_icon_sample(roi):
    """Keep a small HSV tile, including surrounding pixels as a lighting control."""
    if roi is None or roi.size == 0 or roi.ndim != 3 or roi.max() <= 4:
        return None
    tile = cv2.resize(roi, (32, 32), interpolation=cv2.INTER_AREA)
    return cv2.cvtColor(tile, cv2.COLOR_BGR2HSV)[:, :, 1:].astype(np.int16)


def skill_entered_cooldown(before, after):
    if before is None or after is None:
        return False
    yy, xx = np.ogrid[-16:16, -16:16]
    radius = xx*xx + yy*yy
    raw_delta = before - after
    surround_v = raw_delta[:, :, 1][radius > 230]
    # Reject whole-scene fades and require a coherent change inside the disc.
    delta = raw_delta - np.median(raw_delta[radius > 230], axis=0)
    sat, value = delta[radius < 110].T
    ready = before[:, :, 1][radius < 110]
    if not (np.percentile(ready, 85) > 48 and np.ptp(ready) > 20):
        return False
    # Single-charge cooldown overlay: interior disc darkens or desaturates.
    if np.mean((value > 22) | ((sat > 32) & (value > 5))) >= .32:
        return True
    # Multi-charge skill (e.g. 2/3 -> 1/3): icon stays bright, but the
    # lower-right charge counter or outer progress arc changes sharply while
    # the surrounding HUD background remains stable.
    if np.median(np.abs(surround_v)) >= 12:
        return False
    badge = (radius < 165) & (xx >= -2) & (yy >= 1)
    ring = (radius >= 100) & (radius <= 200)
    badge_v = np.abs(delta[:, :, 1][badge])
    ring_v = np.abs(delta[:, :, 1][ring])
    return bool(np.mean(badge_v > 26) >= .10 or np.mean(ring_v > 28) >= .18)


def damage_edge_score(left, right):
    """Bilateral red excess. Black/unavailable frames cannot establish a baseline."""
    scores = []
    for patch in (left, right):
        if patch is None or patch.size == 0 or patch.max() <= 4:
            return None
        b, g, r = cv2.split(patch.astype(np.int16))
        scores.append(float(np.median(r - np.maximum(g, b))))
    return min(scores)
